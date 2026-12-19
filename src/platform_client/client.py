"""Connects this bot to a family in the dodi app.

:class:`PlatformClient` is what the rest of the program uses. It is safe to call
from any thread. Methods that ask the platform block, so the control loop calls
them through an executor; saving and memory updates run in the background.

The family's key never leaves this package, and the logs only say what happened,
never what was said or to whom.
"""

import logging
import queue
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Callable, NamedTuple, Optional

import httpx

from .api import AiRefusedError, Api, LiveChannel, UnpairedError, new_http
from .conversations import Conversations
from .encryption import DeviceKeys, Vault, from_base64url
from .family import Context, Family, Kid
from .memory import MemoryUpdater
from .pairing import PairingError, open_family_key, redeem, wait_for_app
from .prompts import is_birthday, render
from .storage import Storage

logger = logging.getLogger("DODI.platform")

_VOICE_URL = "wss://api.x.ai/v1/realtime"
_VOICE_PROVIDER = "xai"
_DEFAULT_VOICE = "ara"
# How long switching off may wait for the last turns. They are on disk anyway.
_STOP_SECONDS = 4.0


class PlatformError(Exception):
    """``code``: ``not_paired``, ``already_paired``, ``unknown_kid`` or ``offline``."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class State(NamedTuple):
    """Holds no keys, and nothing about a child but the first name."""

    status: str = "unpaired"  # or "pairing", "paired"
    error: Optional[str] = None  # why the last attempt to pair failed (PairingError.code)
    kids: tuple[Kid, ...] = ()
    active_kid_id: Optional[str] = None


class Voice(NamedTuple):
    url: str
    token: str
    model: str
    voice: str


class Conversation(NamedTuple):
    """What is needed to start talking."""

    instructions: str
    greeting: str  # said on the child's behalf, so DODI speaks first
    voice: Optional[Voice]
    refusal: Optional[str]  # why there is no voice (AiRefusedError.reason)


class _Worker:
    """Runs jobs one after the other on a background thread."""

    def __init__(self, name: str):
        self._jobs: queue.SimpleQueue = queue.SimpleQueue()
        threading.Thread(target=self._run, name=name, daemon=True).start()

    def submit(self, what: str, job: Callable[[], None]) -> None:
        self._jobs.put((what, job))

    def wait(self, seconds: float) -> None:
        """Until everything submitted so far is done, or the time is up."""
        done = threading.Event()
        self._jobs.put(("", done.set))
        done.wait(seconds)

    def _run(self) -> None:
        while True:
            what, job = self._jobs.get()
            try:
                job()
            except UnpairedError:
                pass
            except Exception as error:  # the next time tries again
                logger.warning("%s failed: %s", what, type(error).__name__)


class _Link:
    """One pairing at work. A new pairing gets a new one, so late answers can't mix."""

    def __init__(self, http: httpx.Client, pairing: dict, storage: Storage, on_unpaired: Callable[["_Link"], None]):
        keys = DeviceKeys(from_base64url(pairing["seed"]))
        vault = Vault(open_family_key(pairing, keys))
        self.api = Api(http, pairing["device_id"], keys, on_unpaired=lambda: on_unpaired(self))
        self.family = Family(self.api, vault)
        self.conversations = Conversations(self.family, storage)
        self.memory = MemoryUpdater(self.family, http)
        self.channel: Optional[LiveChannel] = None


class PlatformClient:
    def __init__(
        self,
        storage: Optional[Storage] = None,
        http: Optional[httpx.Client] = None,
        poll_seconds: float = 2.0,
        retry_seconds: float = 5.0,
    ):
        self._storage = storage or Storage()
        self._http = http or new_http()
        self._poll_seconds = poll_seconds
        self._retry_seconds = retry_seconds
        # Guards the state and the link. Never held while waiting for the network.
        self._lock = threading.RLock()
        self._state = State()
        self._link: Optional[_Link] = None
        self._stopping = threading.Event()
        self._talking_to: Optional[str] = None
        self._greeted: Optional[tuple[str, date]] = None
        # The SD card is slow and the control loop plays sound, so even writing is done elsewhere.
        self._turns = _Worker("platform-turns")
        self._saves = _Worker("platform-saves")
        self._memories = _Worker("platform-memory")

    # ------------------------------------------------------------- lifecycle

    def start(self) -> None:
        """Go on where the last run stopped."""
        pairing, pending = self._storage.get("pairing"), self._storage.get("pending")
        if pairing:
            try:
                self._connect(pairing)
            except Exception as error:
                # Damaged, not removed: keep it and say so instead of erasing.
                logger.error("the stored pairing can't be used: %s", type(error).__name__)
        elif pending:
            self._set(status="pairing", error=None)
            self._wait_for_app(pending)

    def stop(self) -> None:
        self._stopping.set()
        link = self._link
        if link is not None:
            link.channel.stop()
            self._turns.wait(_STOP_SECONDS)
            self._saves.wait(_STOP_SECONDS)
            with self._lock:
                self._link = None

    @property
    def state(self) -> State:
        return self._state

    @property
    def is_paired(self) -> bool:
        return self._state.status == "paired"

    def _set(self, **changes) -> None:
        with self._lock:
            self._state = self._state._replace(**changes)

    def _connect(self, pairing: dict) -> None:
        link = _Link(self._http, pairing, self._storage, on_unpaired=self._forget)
        link.channel = LiveChannel(link.api, lambda event: self._on_event(link, event), self._retry_seconds)
        with self._lock:
            self._link = link
            kid_id = self._storage.get("active_kid_id") or pairing["kid_id"]
            self._state = State(status="paired", active_kid_id=kid_id)
        link.channel.start()

    def _forget(self, link: _Link) -> None:
        """A parent removed this bot: nothing of the family stays here."""
        with self._lock:
            if self._link is not link:  # a late answer to an old pairing
                return
            link.channel.stop()
            self._link = self._talking_to = self._greeted = None
            self._storage.erase()
            self._state = State()
        logger.info("unpaired: everything about the family was erased")

    # --------------------------------------------------------------- changes

    def _on_event(self, link: _Link, event: str) -> None:
        if event == "unpaired":
            link.api.confirm_paired()  # only the platform's own answer counts
            return
        link.family.is_live = event != "lost"
        link.family.mark_changed()
        if event == "lost":
            return
        self._refresh_kids(link)
        if event == "ready":
            # Back online, at the latest every hour: catch up on what is left.
            for kid in self._state.kids:
                self._save_later(link, kid.id)
                self._update_memory_later(link, kid.id, is_repeat=False)

    def _refresh_kids(self, link: _Link) -> None:
        kids = tuple(link.family.load_kids())
        with self._lock:
            if self._link is not link:
                return
            wanted = self._storage.get("active_kid_id")
            is_allowed = any(kid.id == wanted for kid in kids)
            self._set(kids=kids, active_kid_id=wanted if is_allowed else (kids[0].id if kids else None))

    def _save_later(self, link: _Link, kid_id: str) -> None:
        self._saves.submit("saving a conversation", lambda: link.conversations.save(kid_id))

    def _update_memory_later(self, link: _Link, kid_id: str, is_repeat: bool = True) -> None:
        def update() -> None:
            if self._link is link:
                link.memory.update(kid_id, is_repeat)

        self._memories.submit("updating the memory", update)

    # --------------------------------------------------------------- pairing

    def pair(self, code: str) -> None:
        """Redeem a typed code; what happens next is told through :attr:`state`."""
        with self._lock:
            if self._state.status != "unpaired":
                raise PlatformError("already_paired")
            self._set(status="pairing", error=None)
        try:
            pending = redeem(self._http, code, name=socket.gethostname()[:80] or "dodi-orb")
            self._storage.update(pending=pending)
        except Exception as error:
            self._pairing_failed(error)
            return
        self._wait_for_app(pending)

    def _wait_for_app(self, pending: dict) -> None:
        def wait() -> None:
            try:
                pairing = wait_for_app(self._http, pending, self._stopping, self._poll_seconds)
                if pairing is None:
                    return
                self._storage.update(pairing=pairing, pending=None, active_kid_id=pairing["kid_id"])
                self._connect(pairing)
                logger.info("paired")
            except Exception as error:
                self._pairing_failed(error)

        threading.Thread(target=wait, name="platform-pairing", daemon=True).start()

    def _pairing_failed(self, error: Exception) -> None:
        code = error.code if isinstance(error, PairingError) else "failed"
        logger.info("pairing ended: %s", code if code != "failed" else type(error).__name__)
        try:
            self._storage.update(pending=None)
        finally:
            self._set(status="unpaired", error=code)

    def unpair(self) -> None:
        """Disconnect from the family and forget it."""
        link = self._needed_link()
        try:
            response = link.api.request("DELETE", "/api/authorized-clients/self")
        except UnpairedError:
            return
        except httpx.HTTPError:
            raise PlatformError("offline") from None
        if not response.is_success:
            # Parents would still see it in their app, as a device that has the key.
            raise PlatformError("offline")
        self._forget(link)

    def _needed_link(self) -> _Link:
        link = self._link
        if link is None:
            raise PlatformError("not_paired")
        return link

    def select_kid(self, kid_id: str) -> None:
        with self._lock:
            self._needed_link()
            if all(kid.id != kid_id for kid in self._state.kids):
                raise PlatformError("unknown_kid")
            self._storage.update(active_kid_id=kid_id)
            self._set(active_kid_id=kid_id)

    # --------------------------------------------------------- conversations

    def start_conversation(self) -> Conversation:
        link, kid_id = self._needed_link(), self._state.active_kid_id
        if kid_id is None:
            raise PlatformError("unknown_kid")
        try:
            # Side by side: a child is waiting.
            with ThreadPoolExecutor(2) as pool:
                access = pool.submit(self._voice_access, link)
                context = pool.submit(link.family.load_context, kid_id).result()
                token, refusal = access.result()
        except UnpairedError:
            raise PlatformError("not_paired") from None
        except Exception as error:
            logger.error("starting a conversation failed: %s", type(error).__name__)
            raise PlatformError("offline") from None

        model = context.voice_model
        voice = None
        if token is not None and model is not None and model["provider"] == _VOICE_PROVIDER:
            voice = Voice(_VOICE_URL, token, model["model"], model.get("voice") or _DEFAULT_VOICE)
        link.conversations.begin(kid_id, context.persona_id)
        greeting = self._greeting(context)
        with self._lock:
            if self._link is not link:  # removed while we were asking
                raise PlatformError("not_paired")
            self._talking_to = kid_id
        return Conversation(
            instructions=render(context.prompts["voice"], context.prompts["languages"], context.values),
            greeting=greeting,
            voice=voice,
            refusal=None if voice else (refusal or "not_available"),
        )

    @staticmethod
    def _voice_access(link: _Link) -> tuple[Optional[str], Optional[str]]:
        """A token, or why there is none."""
        try:
            answer = link.api.voice_token()
        except AiRefusedError as error:
            return None, error.reason
        return (answer["token"], None) if answer["provider"] == _VOICE_PROVIDER else (None, None)

    def _greeting(self, context: Context) -> str:
        greetings, now = context.prompts["greetings"], (context.kid_id, date.today())
        is_first, self._greeted = self._greeted != now, now
        if not is_first:
            return greetings["short"]
        return greetings["birthday" if is_birthday(context.values.child_birthdate) else "long"]

    def record_turn(self, role: str, text: str, began: str) -> None:
        """Keep a finished turn (``kid`` or ``dodi``, ISO time it began) and save it soon."""
        link, kid_id = self._link, self._talking_to
        if link is None or kid_id is None:
            return

        def keep() -> None:
            with self._lock:  # so that nothing is written after the family was erased
                is_kept = self._link is link and link.conversations.record(kid_id, role, text, began)
            if is_kept:
                self._save_later(link, kid_id)

        self._turns.submit("keeping a turn", keep)

    def end_conversation(self) -> None:
        """Save what is left, then bring the memory up to date."""
        with self._lock:
            link, kid_id, self._talking_to = self._link, self._talking_to, None
        if link is not None and kid_id is not None:
            self._turns.submit("updating the memory", lambda: self._update_memory_later(link, kid_id))

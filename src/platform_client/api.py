"""Calls to the dodi platform and dodi AI, and the live channel for changes.

Only one thing makes this bot forget its family: an answer with the code
``DEVICE_UNPAIRED``. Every other failure is a failure and nothing more.
"""

import logging
import os
import threading
import time
from typing import Any, Callable, Optional

import httpx

from .encryption import DeviceKeys

logger = logging.getLogger("DODI.platform")

# httpx logs every address it calls, and ours contain children's ids.
logging.getLogger("httpx").setLevel(logging.WARNING)

_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
# Bearers last 15 minutes; get a new one a minute early.
_TOKEN_SECONDS = 14 * 60
# The platform sends a sign of life every 30 seconds.
_SILENCE_SECONDS = 90.0
_FIRST_RETRY_SECONDS = 5.0
_MAX_RETRY_SECONDS = 5 * 60.0


class UnpairedError(Exception):
    """A parent removed this bot."""


class AiRefusedError(Exception):
    """No dodi AI right now; ``reason`` says why."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _url(name: str, default: str) -> str:
    return os.environ.get(name, default).rstrip("/")


def platform_url() -> str:
    return _url("DODI_API_URL", "") or "https://platform.dodi.app"


def ai_url() -> Optional[str]:
    """Set but empty: a self-hosted dodi without dodi AI."""
    return _url("DODI_AI_URL", "https://ai.dodi.app") or None


def new_http() -> httpx.Client:
    return httpx.Client(timeout=_TIMEOUT)


def answer_code(response: httpx.Response) -> Optional[str]:
    """The ``code`` of a refusal."""
    try:
        return response.json().get("code")
    except (ValueError, AttributeError):
        return None


class Api:
    """The signed-in line to the platform. Safe to use from any thread."""

    def __init__(
        self,
        http: httpx.Client,
        device_id: str,
        keys: DeviceKeys,
        on_unpaired: Callable[[], None],
    ):
        self._http = http
        self._base = platform_url()
        self._ai = ai_url()
        self._device_id = device_id
        self._keys = keys
        self._on_unpaired = on_unpaired
        self._lock = threading.Lock()
        self._token: Optional[str] = None
        self._token_time = 0.0

    # -------------------------------------------------------------- sign in

    def _check_paired(self, response: httpx.Response) -> None:
        if response.status_code != 401:
            return
        response.read()
        if answer_code(response) == "DEVICE_UNPAIRED":
            self._on_unpaired()
            raise UnpairedError()

    def _sign_in(self) -> str:
        def ask(path: str, body: dict) -> dict:
            response = self._http.post(f"{self._base}/api/authorized-clients/{path}", json=body)
            self._check_paired(response)
            return response.raise_for_status().json()

        nonce = ask("challenge", {"deviceId": self._device_id})["nonce"]
        signature = self._keys.sign(nonce.encode("utf-8"))
        return ask("token", {"deviceId": self._device_id, "nonce": nonce, "signature": signature})["token"]

    def token(self, refused: Optional[str] = None) -> str:
        """A valid bearer. ``refused`` is one the platform no longer accepts."""
        with self._lock:
            is_old = time.monotonic() - self._token_time >= _TOKEN_SECONDS
            if self._token is None or self._token == refused or is_old:
                self._token = None
                self._token = self._sign_in()
                self._token_time = time.monotonic()
            return self._token

    def confirm_paired(self) -> None:
        """Sign in again: the sure way to learn whether a parent removed this bot."""
        with self._lock:
            self._token = None
        self.token()

    # ------------------------------------------------------------- requests

    def _send(self, method: str, path: str, stream: bool = False, **options: Any) -> httpx.Response:
        token = self.token()
        for attempt in (1, 2):
            request = self._http.build_request(
                method, f"{self._base}{path}", headers={"authorization": f"Bearer {token}"}, **options
            )
            response = self._http.send(request, stream=stream)
            self._check_paired(response)
            if response.status_code == 401 and attempt == 1:  # it ran out early
                response.close()
                token = self.token(refused=token)
                continue
            break
        return response

    def request(self, method: str, path: str, body: Any = None, params: Optional[dict] = None) -> httpx.Response:
        """Any answer, refusals included. Raises httpx errors and :class:`UnpairedError`."""
        return self._send(method, path, json=body, params=params)

    def get(self, path: str, params: Optional[dict] = None) -> Any:
        """The answer's content; raises on a refusal."""
        return self.request("GET", path, params=params).raise_for_status().json()

    # -------------------------------------------------------------- dodi AI

    def voice_token(self) -> dict:
        """``provider`` and ``token``: opens one conversation within five minutes."""
        return self._ask_ai("voice-token", ("provider", "token"))

    def thinking_key(self) -> dict:
        """``provider`` and ``apiKey``: valid for about ten minutes."""
        return self._ask_ai("thinking-key", ("provider", "apiKey"))

    def _ask_ai(self, name: str, needed: tuple[str, ...]) -> dict:
        if self._ai is None:
            raise AiRefusedError("not_available")
        try:
            headers = {"authorization": f"Bearer {self.token()}", "X-Dodi-Ai-Api-Version": "3"}
            response = self._http.post(f"{self._ai}/api/device/{name}", headers=headers)
        except httpx.HTTPError:
            raise AiRefusedError("offline") from None
        refusal = {402: "insufficient_balance", 403: "key_locked"}.get(response.status_code)
        if refusal:
            raise AiRefusedError(refusal)
        try:
            answer = response.raise_for_status().json()
            if all(isinstance(answer[key], str) and answer[key] for key in needed):
                return answer
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            pass
        raise AiRefusedError("failed")

    # --------------------------------------------------------- live channel

    def events(self):
        """Names of the platform's events as they arrive; ends with the connection."""
        timeout = httpx.Timeout(20.0, read=_SILENCE_SECONDS)
        response = self._send("GET", "/api/authorized-clients/self/events", stream=True, timeout=timeout)
        try:
            response.raise_for_status()
            for line in response.iter_lines():
                # Every line is handed on, so that the listener can stop in between.
                yield line[6:].strip() if line.startswith("event:") else None
        finally:
            response.close()


class LiveChannel:
    """Hears about changes at once, on its own thread.

    ``on_event`` gets ``ready``, ``context_changed``, ``call``, ``unpaired`` and ``lost``.
    While the channel is down, every attempt to reconnect is also the check-in.
    """

    def __init__(self, api: Api, on_event: Callable[[str], None], retry_seconds: float = _FIRST_RETRY_SECONDS):
        self._api = api
        self._on_event = on_event
        self._first_retry = retry_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="platform-events", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """No more events. The thread ends with the next line it reads."""
        self._stop.set()

    def _run(self) -> None:
        retry = self._first_retry
        while not self._stop.is_set():
            is_ready = False
            try:
                for name in self._api.events():
                    if self._stop.is_set():
                        return
                    if name in ("ready", "context_changed", "call", "unpaired"):
                        is_ready = is_ready or name == "ready"
                        self._on_event(name)
                        retry = self._first_retry  # only once it could be handled
            except Exception as error:
                # No network, the platform restarted, or it went quiet: all the same here.
                logger.debug("live channel ended: %s", type(error).__name__)
            if self._stop.is_set():
                return
            if is_ready:
                self._on_event("lost")
            self._stop.wait(retry)
            retry = min(retry * 2, _MAX_RETRY_SECONDS)

"""Calls to and from the family's other devices: the platform's half.

A call runs from one device to another. The platform only says who rings and
who answered; the audio goes through the rtc server, encrypted by the two ends
with a key the platform never sees. The caller makes that key, seals it under
the family's key and hands the sealed value to the platform with the call.

The formats are those of ``core/protocol/src/calls.ts`` in the dodi-app
repository (docs/device-protocol.md, "Calls").
"""

import os
from typing import NamedTuple, Optional

import httpx

from .api import Api, answer_code
from .encryption import FAMILY_KEY_ID, Vault, from_base64url, to_base64url

# How long a call rings before it counts as missed.
RING_TIMEOUT_SECONDS = 45
# The longest a call runs before the platform ends it.
MAX_CALL_SECONDS = 60 * 60

CALL_KEY_BYTES = 32
LIVE_STATUSES = ("ringing", "answered")
# A parent calling from the dodi app, as opposed to another dodi device.
APP_KINDS = ("browser", "app")


class CallRefused(Exception):
    """``code``: ``not_enabled``, ``busy``, ``not_reachable``, ``not_ringing``, ``offline`` or ``failed``."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Target(NamedTuple):
    """A device that can be called."""

    id: str
    kind: str
    name: Optional[str]  # what the device called itself
    kid_ids: tuple[str, ...]  # whose it is


class Call(NamedTuple):
    id: str
    status: str  # ringing, answered, declined, missed, cancelled, ended
    caller_client_id: str
    caller_kind: str  # orb, browser, app
    callee_client_ids: tuple[str, ...]
    sealed_call_key: Optional[str]  # only while the call is live

    @property
    def is_live(self) -> bool:
        return self.status in LIVE_STATUSES

    @property
    def is_from_app(self) -> bool:
        return self.caller_kind in APP_KINDS


class Join(NamedTuple):
    """Everything needed to take part: the call, the way into its room, the key."""

    call: Call
    url: str
    token: str
    key: str  # what the rtc library gets as the shared key. Never logged.


def create_call_key() -> str:
    """32 random bytes as base64url: sealed like this, and given to the rtc library like this."""
    return to_base64url(os.urandom(CALL_KEY_BYTES))


def seal_call_key(vault: Vault, key: str) -> str:
    return vault.seal_for_family(key)


def open_call_key(vault: Vault, sealed: Optional[str]) -> str:
    """The key of a call; raises if it is not one the family sealed."""
    if not sealed or sealed.split(":")[2:3] != [FAMILY_KEY_ID]:
        raise ValueError("Not a call key of this family")
    key = vault.open(sealed)
    if key is None or len(from_base64url(key)) != CALL_KEY_BYTES:
        raise ValueError("Unexpected call key")
    return key


def _call(value: dict) -> Call:
    return Call(
        id=value["id"],
        status=value["status"],
        caller_client_id=value["caller_client_id"],
        caller_kind=value["caller_kind"],
        callee_client_ids=tuple(value["callee_client_ids"]),
        sealed_call_key=value.get("sealed_call_key"),
    )


class Calls:
    """The call routes of the platform. Safe to use from any thread; every method may block."""

    def __init__(self, api: Api, vault: Vault):
        self._api = api
        self._vault = vault
        self._own_id: Optional[str] = None
        self._placed: set[str] = set()  # calls this device started

    # ------------------------------------------------------------- requests

    def _ask(self, method: str, path: str, body: Optional[dict] = None) -> httpx.Response:
        try:
            response = self._api.request(method, path, body)
        except httpx.HTTPError:
            raise CallRefused("offline") from None
        if response.status_code == 409:
            raise CallRefused((answer_code(response) or "failed").lower())
        if not response.is_success:
            raise CallRefused("failed")
        return response

    def own_id(self) -> Optional[str]:
        """This device's id on the platform, as calls name it. ``None`` if it can't be told."""
        if self._own_id is None:
            try:
                self._own_id = self._ask("GET", "/api/authorized-clients/self").json().get("id")
            except (CallRefused, ValueError, AttributeError):
                return None
        return self._own_id

    def is_caller(self, call: Call) -> bool:
        return call.id in self._placed or call.caller_client_id == self.own_id()

    # ---------------------------------------------------------------- calls

    def set_availability(self, can_take_calls: bool) -> None:
        self._ask("PUT", "/api/calls/availability", {"can_take_calls": can_take_calls})

    def targets(self) -> tuple[bool, list[Target]]:
        """Whether calls are switched on at all, and whom this device can call."""
        answer = self._ask("GET", "/api/calls/targets").json()
        return bool(answer["is_enabled"]), [
            Target(t["id"], t["kind"], t.get("name"), tuple(t.get("kid_ids") or ())) for t in answer["targets"]
        ]

    def start(self, callee_client_id: str) -> Join:
        """Ring another device. The key is made and sealed here."""
        key = create_call_key()
        body = {"callee_client_id": callee_client_id, "sealed_call_key": seal_call_key(self._vault, key)}
        answer = self._ask("POST", "/api/calls", body).json()
        call = _call(answer["call"])
        self._placed.add(call.id)
        return Join(call, answer["rtc"]["url"], answer["rtc"]["token"], key)

    def current(self) -> Optional[Call]:
        """The call this device rings for, placed or is in; ``None`` without one."""
        response = self._ask("GET", "/api/calls/current")
        if response.status_code == 204 or not response.content:
            return None
        call = _call(response.json())
        return call if call.is_live else None

    def accept(self, call_id: str) -> Join:
        answer = self._ask("POST", f"/api/calls/{call_id}/accept").json()
        call = _call(answer["call"])
        key = open_call_key(self._vault, call.sealed_call_key)
        return Join(call, answer["rtc"]["url"], answer["rtc"]["token"], key)

    def decline(self, call_id: str, reason: str = "declined") -> None:
        """``reason``: ``declined``, or ``unavailable`` when this device could not ring."""
        self._ask("POST", f"/api/calls/{call_id}/decline", {"reason": reason})

    def end(self, call_id: str) -> None:
        """Hang up, or stop ringing the other side."""
        self._ask("POST", f"/api/calls/{call_id}/end")
        self._placed.discard(call_id)

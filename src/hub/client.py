"""Client for dodi-hub's local socket (one JSON object per line).

The hub is a separate service (``dodi-hub.service``, code in the dodi-app
repository under ``clients/hub``). It holds the family's key, does the pairing
and everything encrypted; this program keeps the microphone, the speaker and the
screen. Without the hub DODI works as before, with an API key from ``.env``.

A background thread keeps the connection and the latest state. Every method is
safe to call from any thread; :meth:`request` blocks, so the control loop calls
it through an executor.
"""

import json
import logging
import os
import socket
import threading
from typing import Any, Optional

logger = logging.getLogger("DODI.hub")

DEFAULT_SOCKET = "/run/dodi-hub/dodi-hub.sock"
_RETRY_SECONDS = 3.0

_NO_STATE = {"status": "unavailable", "error": None, "kids": [], "activeKidId": None}


class HubError(Exception):
    """The hub said no (``code``), or can't be reached (``"unavailable"``)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _Pending:
    def __init__(self):
        self.done = threading.Event()
        self.result: Any = None
        self.error: Optional[str] = None


class HubClient:
    def __init__(self, socket_path: Optional[str] = None, retry_seconds: float = _RETRY_SECONDS):
        self._path = socket_path or os.environ.get("DODI_HUB_SOCKET") or DEFAULT_SOCKET
        self._retry = retry_seconds
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._pending: dict[int, _Pending] = {}
        self._next_id = 0
        self._state: dict = dict(_NO_STATE)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------- lifecycle

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="hub", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._drop()
        if self._thread is not None:
            self._thread.join(timeout=2)

    # ----------------------------------------------------------------- state

    def snapshot(self) -> dict:
        """``status`` is ``unavailable`` | ``unpaired`` | ``pairing`` | ``paired``."""
        with self._lock:
            return dict(self._state)

    @property
    def is_paired(self) -> bool:
        return self.snapshot()["status"] == "paired"

    @property
    def is_available(self) -> bool:
        return self.snapshot()["status"] != "unavailable"

    # -------------------------------------------------------------- requests

    def request(self, method: str, params: Optional[dict] = None, timeout: float = 25.0) -> Any:
        """Ask and wait for the answer; raises :class:`HubError`."""
        pending = _Pending()
        self._write(method, params, pending)
        if not pending.done.wait(timeout):
            raise HubError("unavailable")
        if pending.error is not None:
            raise HubError(pending.error)
        return pending.result

    def send(self, method: str, params: Optional[dict] = None) -> None:
        """Tell without waiting. Losing it is logged, never raised."""
        try:
            self._write(method, params, _Pending())
        except HubError:
            logger.warning("%s did not reach the hub", method)

    def _write(self, method: str, params: Optional[dict], pending: _Pending) -> None:
        with self._lock:
            if self._sock is None:
                raise HubError("unavailable")
            self._next_id += 1
            request_id = self._next_id
            self._pending[request_id] = pending
            line = json.dumps({"id": request_id, "method": method, "params": params or {}}) + "\n"
            try:
                self._sock.sendall(line.encode("utf-8"))
            except OSError:
                self._pending.pop(request_id, None)
                raise HubError("unavailable") from None

    # ------------------------------------------------------------ connection

    def _run(self) -> None:
        was_reachable = True
        while not self._stop.is_set():
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(self._path)
            except OSError:
                sock.close()
                if was_reachable:
                    logger.info("dodi-hub is not running; trying again quietly")
                was_reachable = False
            else:
                was_reachable = True
                with self._lock:
                    self._sock = sock
                try:
                    for line in sock.makefile("r", encoding="utf-8"):
                        self._receive(line)
                except (OSError, ValueError):
                    pass
                self._drop()
            self._stop.wait(self._retry)

    def _receive(self, line: str) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            return
        if message.get("event") == "state":
            with self._lock:
                self._state = {**_NO_STATE, **message["state"]}
            return
        with self._lock:
            pending = self._pending.pop(message.get("id"), None)
        if pending is not None:
            pending.result, pending.error = message.get("result"), message.get("error")
            pending.done.set()

    def _drop(self) -> None:
        """The connection is gone: nobody may keep waiting for an answer."""
        with self._lock:
            sock, self._sock = self._sock, None
            waiting, self._pending = self._pending, {}
            self._state = dict(_NO_STATE)
        for pending in waiting.values():
            pending.error = "unavailable"
            pending.done.set()
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

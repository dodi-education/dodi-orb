"""One call at a time, from ringing to hanging up.

:class:`CallManager` is driven by the control loop (``await tick()`` every
pass). The screen never calls the platform itself: it asks through the
``request_*`` methods, which are safe from any thread, and reads :attr:`view`.

Rules that are not negotiable:

* A call is never accepted by the device. The room, and with it the microphone,
  only opens after somebody tapped Accept (or, on the calling side, after the
  other side did).
* While the device is blocked (night mode, a ringing alarm) or its "Calls"
  switch is off, an incoming call is answered with "unavailable", and a running
  call ends when the block starts.

The audio lives behind :class:`CallRoom`, so everything here runs in tests
without a sound card or an rtc server.
"""

import asyncio
import logging
import queue
import time
from enum import Enum
from typing import Awaitable, Callable, NamedTuple, Optional, Protocol

from platform_client.calls import MAX_CALL_SECONDS, RING_TIMEOUT_SECONDS, Call, CallRefused, Join

logger = logging.getLogger("DODI.calls")

# The platform counts the ring from its own clock; give it a moment before giving up here.
_RING_GRACE_SECONDS = 3.0
# While a call is live, look at the platform now and then even without an event.
_RESYNC_SECONDS = 10.0
# How long the reason a call ended stays on the screen.
_NOTICE_SECONDS = 6.0


class CallState(Enum):
    IDLE = "idle"
    OUTGOING = "outgoing"  # this device rings another one
    INCOMING = "incoming"  # this device rings
    CONNECTING = "connecting"  # accepted, the room is opening
    CONNECTED = "connected"


class CallView(NamedTuple):
    """What the screen shows. Replaced as a whole, so any thread may read it."""

    state: CallState = CallState.IDLE
    peer: str = ""  # whose device the other end is; empty when that can't be told
    is_from_app: bool = False  # a parent calls from the dodi app
    since: float = 0.0  # when this state began (the manager's clock)
    notice: Optional[str] = None  # why the last call ended or could not start


class CallRoom(Protocol):
    """The audio of one call. Opening it switches the microphone on."""

    async def connect(self, url: str, token: str, key: str) -> None: ...

    async def close(self) -> None: ...

    @property
    def is_connected(self) -> bool: ...

    @property
    def has_peer_left(self) -> bool: ...


class Ringtone(Protocol):
    def start(self) -> None: ...

    def stop(self) -> None: ...


async def _in_executor(job: Callable):
    return await asyncio.get_running_loop().run_in_executor(None, job)


async def _nothing() -> None:
    return None


class CallManager:
    def __init__(
        self,
        platform,
        open_room: Callable[[], CallRoom],
        ringtone: Ringtone,
        *,
        is_enabled: Callable[[], bool],
        is_blocked: Callable[[], bool],
        before_call: Callable[[], Awaitable[None]] = _nothing,
        on_incoming: Callable[[], None] = lambda: None,
        clock: Callable[[], float] = time.monotonic,
        ring_timeout_seconds: float = RING_TIMEOUT_SECONDS,
        max_call_seconds: float = MAX_CALL_SECONDS,
        run_blocking: Callable[[Callable], Awaitable] = _in_executor,
    ):
        self._platform = platform
        self._open_room = open_room
        self._ringtone = ringtone
        self._is_enabled = is_enabled
        self._is_blocked = is_blocked
        self._before_call = before_call
        self._on_incoming = on_incoming
        self._clock = clock
        self._ring_timeout = ring_timeout_seconds
        self._max_call = max_call_seconds
        self._run = run_blocking
        self._requests: queue.SimpleQueue = queue.SimpleQueue()
        self._view = CallView()
        self._call: Optional[Call] = None
        self._join: Optional[Join] = None
        self._room: Optional[CallRoom] = None
        self._last_sync = 0.0
        self._notice_since = 0.0

    # ------------------------------------------------------------ the screen

    @property
    def view(self) -> CallView:
        return self._view

    @property
    def is_active(self) -> bool:
        """A call rings or runs: the device belongs to it."""
        return self._view.state is not CallState.IDLE

    def request_call(self, target_id: str, peer: str = "") -> None:
        self._requests.put(("call", target_id, peer))

    def request_accept(self) -> None:
        self._requests.put(("accept",))

    def request_decline(self) -> None:
        self._requests.put(("decline",))

    def request_hang_up(self) -> None:
        """Cancel a call that still rings on the other side, or end a running one."""
        self._requests.put(("hang_up",))

    def _show(self, state: CallState, **changes) -> None:
        self._view = self._view._replace(state=state, since=self._clock(), **changes)

    # -------------------------------------------------------------- the loop

    async def tick(self) -> None:
        """One step: what the screen asked for, what the platform says, what time says."""
        while True:
            try:
                request = self._requests.get_nowait()
            except queue.Empty:
                break
            await self._handle(request)

        event = self._platform.call_event
        is_due = self.is_active and self._clock() - self._last_sync >= _RESYNC_SECONDS
        if event.is_set() or is_due:
            event.clear()
            await self._sync()

        await self._check()

    async def stop(self) -> None:
        """Leave whatever call there is (the program ends)."""
        if self._view.state is CallState.INCOMING:
            await self._decline("unavailable")
        elif self.is_active:
            await self._hang_up(None)

    async def _handle(self, request: tuple) -> None:
        what, state = request[0], self._view.state
        if what == "call" and state is CallState.IDLE:
            await self._place(request[1], request[2])
        elif what == "accept" and state is CallState.INCOMING:
            await self._accept()
        elif what == "decline" and state is CallState.INCOMING:
            await self._decline("declined")
        elif what == "hang_up" and state in (CallState.OUTGOING, CallState.CONNECTING, CallState.CONNECTED):
            await self._hang_up(None)

    # ---------------------------------------------------------- the platform

    async def _ask(self, job: Callable):
        """A platform call off the loop. ``None`` when it was refused; the code is logged."""
        try:
            return await self._run(job), None
        except CallRefused as refusal:
            return None, refusal.code
        except Exception as error:  # a broken answer must not stop the device
            logger.warning("a call request failed: %s", type(error).__name__)
            return None, "failed"

    async def _sync(self) -> None:
        self._last_sync = self._clock()
        try:
            call = await self._run(self._platform.current_call)
        except CallRefused:
            return  # offline or unpaired: the timeouts below still end what rings
        except Exception as error:
            logger.warning("reading the call failed: %s", type(error).__name__)
            return

        mine, state = self._call, self._view.state
        if call is None:
            if mine is not None:
                # It ended on the other side or on the platform.
                is_waiting = state in (CallState.OUTGOING, CallState.CONNECTING)
                await self._finish("not_reachable" if is_waiting and self._join else None)
            return
        if mine is not None and call.id == mine.id:
            if state is CallState.OUTGOING and call.status == "answered" and self._join is not None:
                await self._connect(self._join)
            return
        if mine is not None:
            return  # busy with another call; the platform does not ring us for a second one

        # A call this device knows nothing about.
        is_caller, _ = await self._ask(lambda: self._platform.is_caller(call))
        if is_caller or call.status != "ringing":
            # Left over from before a restart. Its key is gone, so it can only be ended.
            await self._ask(lambda: self._platform.end_call(call.id))
            return
        if not self._is_enabled() or self._is_blocked():
            await self._ask(lambda: self._platform.decline_call(call.id, "unavailable"))
            return
        await self._ring(call)

    async def _peer_of(self, call: Call) -> str:
        """Whose device calls: the names of its kids, or what it calls itself."""
        if call.is_from_app:
            return ""
        answer, _ = await self._ask(self._platform.call_targets)
        for target in (answer[1] if answer else []):
            if target.id == call.caller_client_id:
                names = self._platform.kid_names(target.kid_ids)
                return " & ".join(names) or (target.name or "")
        return ""

    # ------------------------------------------------------------ transitions

    async def _ring(self, call: Call) -> None:
        peer = await self._peer_of(call)
        await self._before_call()
        self._call, self._join = call, None
        self._show(CallState.INCOMING, peer=peer, is_from_app=call.is_from_app, notice=None)
        await self._run(self._ringtone.start)  # decoding the file takes a moment the first time
        self._on_incoming()
        logger.info("a call rings")

    async def _place(self, target_id: str, peer: str) -> None:
        if not self._is_enabled() or self._is_blocked():
            self._notice("not_enabled" if not self._is_enabled() else "not_reachable")
            return
        await self._before_call()
        self._show(CallState.OUTGOING, peer=peer, is_from_app=False, notice=None)
        join, refusal = await self._ask(lambda: self._platform.start_call(target_id))
        if join is None:
            await self._finish(refusal)
            return
        self._call, self._join = join.call, join
        self._show(CallState.OUTGOING)  # the ring starts now, not when the screen changed
        logger.info("calling another device")

    async def _accept(self) -> None:
        call = self._call
        self._ringtone.stop()
        self._show(CallState.CONNECTING)
        join, refusal = await self._ask(lambda: self._platform.accept_call(call.id))
        if join is None:
            if refusal != "not_ringing":
                # Accepted, but the key is not one the family sealed, or the answer
                # got lost: never talk into that call, and don't leave it open.
                await self._ask(lambda: self._platform.end_call(call.id))
            # not_ringing: the caller gave up in the same moment.
            await self._finish(None if refusal == "not_ringing" else "failed")
            return
        await self._connect(join)

    async def _connect(self, join: Join) -> None:
        self._show(CallState.CONNECTING)
        room = self._open_room()
        try:
            await room.connect(join.url, join.token, join.key)
        except Exception as error:
            logger.error("the call's room did not open: %s", type(error).__name__)
            await self._close(room)
            await self._ask(lambda: self._platform.end_call(join.call.id))
            await self._finish("failed")
            return
        self._room = room
        self._show(CallState.CONNECTED)
        logger.info("in a call")

    async def _decline(self, reason: str) -> None:
        call = self._call
        if call is not None:
            await self._ask(lambda: self._platform.decline_call(call.id, reason))
        await self._finish(None)

    async def _hang_up(self, notice: Optional[str]) -> None:
        call = self._call
        if call is not None:
            await self._ask(lambda: self._platform.end_call(call.id))
        await self._finish(notice)

    @staticmethod
    async def _close(room: Optional[CallRoom]) -> None:
        if room is None:
            return
        try:
            await room.close()
        except Exception as error:
            logger.warning("closing the call's room failed: %s", type(error).__name__)

    def _notice(self, notice: Optional[str]) -> None:
        self._notice_since = self._clock()
        self._show(CallState.IDLE, notice=notice)

    async def _finish(self, notice: Optional[str]) -> None:
        """Back to idle: no ring, no room, microphone off."""
        self._ringtone.stop()
        room, self._room = self._room, None
        await self._close(room)
        if self._call is not None:
            logger.info("the call is over")
        self._call = self._join = None
        self._notice(notice)

    # ------------------------------------------------------------------ time

    async def _check(self) -> None:
        view, now = self._view, self._clock()
        state, waited = view.state, now - view.since
        if state is CallState.IDLE:
            if view.notice is not None and now - self._notice_since >= _NOTICE_SECONDS:
                self._view = view._replace(notice=None)
            return
        if self._is_blocked():
            # Night mode or an alarm began: they win.
            if state is CallState.INCOMING:
                await self._decline("unavailable")
            else:
                await self._hang_up(None)
            return
        if state is CallState.INCOMING:
            if waited >= self._ring_timeout + _RING_GRACE_SECONDS:
                await self._finish(None)  # missed; the platform has marked it by now
        elif state is CallState.OUTGOING:
            if self._call is not None and waited >= self._ring_timeout:
                await self._hang_up("not_reachable")
        elif state is CallState.CONNECTED:
            room = self._room
            if room is None or not room.is_connected or room.has_peer_left:
                await self._hang_up(None)
            elif waited >= self._max_call:
                await self._hang_up(None)

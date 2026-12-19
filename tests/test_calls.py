"""Calls with the family's other devices: the platform's half and the call's state.

The platform is the fake one, the room and the ring are fakes, the clock is set
by hand. What is real: the platform client, the sealing of the call key, and
the :class:`CallManager` that decides what happens when.
"""

import asyncio

import pytest

from calls import CallManager, CallState
from fake_platform import FakePlatform, wait_for
from platform_client import CallRefused, PlatformClient
from platform_client import encryption as enc
from platform_client.calls import create_call_key, open_call_key, seal_call_key
from platform_client.storage import Storage


class Room:
    """A room that opens no microphone."""

    def __init__(self, phone):
        self.phone, self.opened, self.is_connected, self.has_peer_left = phone, None, False, False
        self.is_closed = False

    async def connect(self, url, token, key):
        if self.phone.room_fails:
            raise RuntimeError("no way in")
        self.opened, self.is_connected = (url, token, key), True

    async def close(self):
        self.is_connected, self.is_closed = False, True


class Ring:
    def __init__(self):
        self.is_ringing, self.rang = False, 0

    def start(self):
        self.is_ringing, self.rang = True, self.rang + 1

    def stop(self):
        self.is_ringing = False


class Phone:
    """A paired device with its call manager; time passes when a test says so."""

    def __init__(self, platform, directory):
        self.platform, self.now = platform, 1000.0
        self.client = PlatformClient(Storage(directory), platform.http(), poll_seconds=0.01, retry_seconds=0.02)
        self.client.start()
        self.rooms, self.ring = [], Ring()
        self.is_enabled, self.is_blocked, self.room_fails = True, False, False
        self.went_deaf = self.took_screen = 0
        self.manager = CallManager(
            self.client,
            self._open_room,
            self.ring,
            is_enabled=lambda: self.is_enabled,
            is_blocked=lambda: self.is_blocked,
            before_call=self._enter_deaf,
            on_incoming=self._take_screen,
            clock=lambda: self.now,
            run_blocking=self._inline,
        )

    def _open_room(self):
        self.rooms.append(Room(self))
        return self.rooms[-1]

    async def _enter_deaf(self):
        self.went_deaf += 1

    def _take_screen(self):
        self.took_screen += 1

    @staticmethod
    async def _inline(job):
        return job()

    def pair(self):
        self.client.set_takes_calls(True)
        self.client.pair(self.platform.create_code())
        assert self.platform.answer_device() == "connected"
        wait_for(lambda: self.client.state.kids)
        wait_for(lambda: self.platform.can_take_calls is True)
        self.tick()  # the first look after connecting: no call
        return self

    def tick(self, seconds=0.0):
        self.now += seconds
        asyncio.run(self.manager.tick())
        return self.manager.view

    def heard(self):
        """The platform's ``call`` event arrived; act on it."""
        wait_for(self.client.call_event.is_set)
        return self.tick()

    @property
    def state(self):
        return self.manager.view.state

    @property
    def room(self):
        return self.rooms[-1] if self.rooms else None


@pytest.fixture
def platform():
    return FakePlatform()


@pytest.fixture
def phone(platform, tmp_path):
    made = Phone(platform, tmp_path / "data")
    yield made
    made.client.stop()
    platform.hang_up()


# ------------------------------------------------------- the platform's half


def test_the_call_key_is_sealed_for_the_family_and_nobody_else():
    vault, other = enc.Vault(b"\1" * 32), enc.Vault(b"\2" * 32)
    key = create_call_key()
    sealed = seal_call_key(vault, key)
    assert sealed.startswith("enc:v1:k1:") and key not in sealed
    assert len(enc.from_base64url(key)) == 32
    assert open_call_key(vault, sealed) == key
    with pytest.raises(Exception):
        open_call_key(other, sealed)
    for not_a_key in (None, "plain", vault.seal_for_family("too short"), sealed.replace(":k1:", ":kid-abcdefgh:")):
        with pytest.raises(Exception):
            open_call_key(vault, not_a_key)


def test_tells_the_platform_whether_it_takes_calls_and_again_after_reconnecting(phone, platform):
    phone.pair()
    assert platform.can_take_calls is True
    phone.client.set_takes_calls(False)
    wait_for(lambda: platform.can_take_calls is False)
    platform.can_take_calls = None  # the platform forgot, e.g. a new deployment
    platform.hang_up()
    wait_for(lambda: platform.can_take_calls is False)


def test_says_nothing_about_calls_until_the_switch_is_known(platform, tmp_path):
    silent = Phone(platform, tmp_path / "silent")
    silent.client.pair(platform.create_code())
    platform.answer_device()
    wait_for(lambda: silent.client.state.kids)
    assert platform.count("PUT /api/calls/availability") == 0
    silent.client.stop()


def test_a_call_event_only_looks_at_the_call(phone, platform):
    phone.pair()
    before = platform.count("GET /api/kids"), platform.count("GET /api/authorized-clients/self/context")
    assert not phone.client.call_event.is_set()
    platform.announce("call")
    wait_for(phone.client.call_event.is_set)
    assert (platform.count("GET /api/kids"), platform.count("GET /api/authorized-clients/self/context")) == before


def test_lists_whom_it_can_call(phone, platform):
    client = phone.pair().client
    is_enabled, targets = client.call_targets()
    assert is_enabled and [(t.id, t.kind, t.name, t.kid_ids) for t in targets] == [
        (platform.other_id, "orb", "dodi-living-room", (platform.ben,))
    ]
    assert client.kid_names([platform.ben, platform.mia]) == ["Mia"]  # Ben is not this device's
    platform.calls_enabled = False
    assert client.call_targets()[0] is False
    platform.is_online = False
    with pytest.raises(CallRefused, match="offline"):
        client.call_targets()


def test_without_a_family_there_are_no_calls(platform, tmp_path):
    client = PlatformClient(Storage(tmp_path / "none"), platform.http())
    with pytest.raises(CallRefused, match="not_paired"):
        client.current_call()


# ------------------------------------------------------------------ calling


def test_calls_another_device_and_talks_once_it_accepted(phone, platform):
    phone.pair()
    phone.manager.request_call(platform.other_id, "Ben")
    view = phone.tick()
    assert (view.state, view.peer, phone.went_deaf) == (CallState.OUTGOING, "Ben", 1)
    assert phone.room is None  # nothing opens while it rings on the other side
    sealed = platform.call["sealed_call_key"]
    key = platform.vault.open(sealed)  # the other device opens it with the family's key
    assert sealed.startswith("enc:v1:k1:") and len(enc.from_base64url(key)) == 32

    platform.change_call("answered")
    assert phone.heard().state is CallState.CONNECTED
    assert phone.room.opened == ("wss://rtc.test", "room-token", key)

    phone.manager.request_hang_up()
    assert phone.tick().state is CallState.IDLE
    assert platform.call["status"] == "ended" and phone.room.is_closed


def test_a_declined_call_is_just_not_reachable(phone, platform):
    phone.pair()
    phone.manager.request_call(platform.other_id)
    phone.tick()
    platform.change_call("declined")
    view = phone.heard()
    assert (view.state, view.notice, phone.room) == (CallState.IDLE, "not_reachable", None)
    assert phone.tick(seconds=10).notice is None  # the reason does not stay forever


def test_cancelling_stops_the_ring_on_the_other_side(phone, platform):
    phone.pair()
    phone.manager.request_call(platform.other_id)
    phone.tick()
    phone.manager.request_hang_up()
    assert phone.tick().state is CallState.IDLE
    assert platform.call["status"] == "cancelled"


def test_gives_up_when_nobody_answers(phone, platform):
    phone.pair()
    phone.manager.request_call(platform.other_id)
    phone.tick()
    assert phone.tick(seconds=44).state is CallState.OUTGOING
    view = phone.tick(seconds=2)
    assert (view.state, view.notice) == (CallState.IDLE, "not_reachable")
    assert platform.call["status"] == "cancelled"


@pytest.mark.parametrize("why", ["not_enabled", "not_reachable", "busy", "offline"])
def test_says_why_a_call_could_not_start(phone, platform, why):
    phone.pair()
    if why == "not_enabled":
        platform.calls_enabled = False
    elif why == "not_reachable":
        platform.other_takes_calls = False
    elif why == "busy":
        platform.ring(announce=False)
    else:
        platform.is_online = False
    phone.manager.request_call(platform.other_id)
    view = phone.tick()
    assert (view.state, view.notice, phone.room) == (CallState.IDLE, why, None)
    platform.is_online = True


def test_a_call_that_ended_unnoticed_is_found_out(phone, platform):
    phone.pair()
    phone.manager.request_call(platform.other_id)
    phone.tick()
    platform.change_call("answered")
    phone.heard()
    platform.call["status"] = "ended"  # and no event arrives
    assert phone.tick(seconds=5).state is CallState.CONNECTED
    assert phone.tick(seconds=6).state is CallState.IDLE
    assert phone.room.is_closed


def test_hangs_up_when_the_other_side_is_gone(phone, platform):
    phone.pair()
    phone.manager.request_call(platform.other_id)
    phone.tick()
    platform.change_call("answered")
    phone.heard()
    phone.room.has_peer_left = True
    assert phone.tick().state is CallState.IDLE
    assert platform.call["status"] == "ended"


def test_a_room_that_does_not_open_ends_the_call(phone, platform):
    phone.pair()
    phone.room_fails = True
    phone.manager.request_call(platform.other_id)
    phone.tick()
    platform.change_call("answered")
    view = phone.heard()
    assert (view.state, view.notice) == (CallState.IDLE, "failed")
    assert platform.call["status"] == "ended"


def test_no_call_lasts_longer_than_an_hour(phone, platform):
    phone.pair()
    phone.manager.request_call(platform.other_id)
    phone.tick()
    platform.change_call("answered")
    phone.heard()
    assert phone.tick(seconds=3599).state is CallState.CONNECTED
    assert phone.tick(seconds=2).state is CallState.IDLE


# ------------------------------------------------------------- being called


def test_rings_and_never_answers_by_itself(phone, platform):
    phone.pair()
    platform.ring()
    view = phone.heard()
    assert (view.state, view.is_from_app) == (CallState.INCOMING, False)
    assert phone.ring.is_ringing and (phone.went_deaf, phone.took_screen) == (1, 1)
    for _ in range(20):
        phone.tick(seconds=1)
    assert phone.state is CallState.INCOMING and phone.room is None  # the microphone stays off
    assert platform.call["status"] == "ringing"

    phone.manager.request_accept()
    assert phone.tick().state is CallState.CONNECTED
    assert not phone.ring.is_ringing
    assert phone.room.opened == ("wss://rtc.test", "room-token", platform.call_key)

    platform.change_call("ended")  # the caller hangs up
    assert phone.heard().state is CallState.IDLE
    assert phone.room.is_closed


def test_names_the_kids_of_the_calling_device(phone, platform):
    phone.pair()
    platform.other_kids = [platform.mia]  # a kid this device knows
    platform.ring()
    assert phone.heard().peer == "Mia"


def test_a_device_whose_kids_it_does_not_know_is_named_as_it_calls_itself(phone, platform):
    phone.pair()
    platform.ring()
    assert phone.heard().peer == "dodi-living-room"


def test_a_parent_calling_from_the_app_is_told_apart(phone, platform):
    phone.pair()
    platform.ring(from_app=True)
    view = phone.heard()
    assert (view.state, view.is_from_app, view.peer) == (CallState.INCOMING, True, "")


def test_declining_tells_the_caller(phone, platform):
    phone.pair()
    call = platform.ring()
    phone.heard()
    phone.manager.request_decline()
    assert phone.tick().state is CallState.IDLE
    assert platform.declined == [(call["id"], "declined")] and not phone.ring.is_ringing
    assert phone.room is None


def test_stops_ringing_when_the_caller_gives_up(phone, platform):
    phone.pair()
    platform.ring()
    phone.heard()
    platform.change_call("cancelled")
    view = phone.heard()
    assert (view.state, view.notice, phone.ring.is_ringing) == (CallState.IDLE, None, False)


def test_stops_ringing_by_itself_after_the_ring_time(phone, platform):
    phone.pair()
    platform.ring()
    phone.heard()
    platform.is_online = False  # nothing reaches us any more: only the clock is left
    assert phone.tick(seconds=47).state is CallState.INCOMING
    assert phone.tick(seconds=2).state is CallState.IDLE
    assert not phone.ring.is_ringing and phone.room is None
    platform.is_online = True


def test_a_missed_call_stops_ringing_at_the_next_look(phone, platform):
    phone.pair()
    platform.ring()
    phone.heard()
    platform.call["status"] = "missed"  # the platform's own clock; no event is sent for it here
    assert phone.tick(seconds=11).state is CallState.IDLE
    assert not phone.ring.is_ringing


def test_accepting_a_call_the_caller_just_ended_opens_nothing(phone, platform):
    phone.pair()
    platform.ring()
    phone.heard()
    platform.call["status"] = "cancelled"
    phone.manager.request_accept()
    assert phone.tick().state is CallState.IDLE
    assert phone.room is None


def test_never_talks_into_a_call_whose_key_is_not_the_familys(phone, platform):
    phone.pair()
    platform.ring(key=b"\3" * 32)  # sealed by somebody who is not the family
    phone.heard()
    phone.manager.request_accept()
    view = phone.tick()
    assert (view.state, view.notice, phone.room) == (CallState.IDLE, "failed", None)
    assert platform.call["status"] == "ended"


@pytest.mark.parametrize("why", ["night mode or an alarm", "the switch is off"])
def test_is_unavailable_while_it_must_not_ring(phone, platform, why):
    phone.pair()
    if why == "the switch is off":
        phone.is_enabled = False
    else:
        phone.is_blocked = True
    call = platform.ring()
    assert phone.heard().state is CallState.IDLE
    assert platform.declined == [(call["id"], "unavailable")]
    assert (phone.ring.rang, phone.went_deaf, phone.room) == (0, 0, None)


def test_night_mode_or_an_alarm_ends_a_ring_and_a_call(phone, platform):
    phone.pair()
    call = platform.ring()
    phone.heard()
    phone.is_blocked = True
    assert phone.tick().state is CallState.IDLE
    assert platform.declined == [(call["id"], "unavailable")] and not phone.ring.is_ringing

    phone.is_blocked = False
    platform.ring()
    phone.heard()
    phone.manager.request_accept()
    phone.tick()
    phone.is_blocked = True
    assert phone.tick().state is CallState.IDLE
    assert platform.call["status"] == "ended" and phone.room.is_closed


def test_cannot_call_out_while_blocked_or_switched_off(phone, platform):
    phone.pair()
    phone.is_blocked = True
    phone.manager.request_call(platform.other_id)
    assert phone.tick().state is CallState.IDLE
    phone.is_blocked, phone.is_enabled = False, False
    phone.manager.request_call(platform.other_id)
    assert (phone.tick().notice, platform.call) == ("not_enabled", None)


def test_a_call_that_began_while_the_channel_was_down_rings_after_reconnecting(phone, platform):
    phone.pair()
    platform.ring(announce=False)
    assert phone.tick().state is CallState.IDLE  # nothing told us
    platform.hang_up()  # the channel drops; reconnecting starts with `ready`
    assert phone.heard().state is CallState.INCOMING


def test_a_call_left_over_from_before_a_restart_is_ended(phone, platform):
    phone.pair()
    platform._new_call(platform.client_id, "orb", platform.other_id, None)  # we placed it, then lost power
    platform.announce("call")
    assert phone.heard().state is CallState.IDLE
    assert platform.call["status"] == "cancelled"

    platform.ring(announce=False)
    platform.call["status"] = "answered"  # answered here before the restart: its room is gone
    platform.announce("call")
    assert phone.heard().state is CallState.IDLE
    assert platform.call["status"] == "ended" and phone.room is None


def test_requests_that_do_not_fit_the_moment_are_ignored(phone, platform):
    phone.pair()
    for ask in (phone.manager.request_accept, phone.manager.request_decline, phone.manager.request_hang_up):
        ask()
    assert phone.tick().state is CallState.IDLE
    assert platform.count("POST /api/calls/<id>/accept") == 0
    platform.ring()
    phone.heard()
    phone.manager.request_call(platform.other_id)  # no second call while one rings
    assert phone.tick().state is CallState.INCOMING


def test_switching_off_leaves_the_call(phone, platform):
    phone.pair()
    call = platform.ring()
    phone.heard()
    asyncio.run(phone.manager.stop())
    assert platform.declined == [(call["id"], "unavailable")] and not phone.ring.is_ringing

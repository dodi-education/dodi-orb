"""The call on the screen: the calls page, the overlay of a call, the "Calls" switch."""

import time

import pygame
import pytest

from calls import CallState, CallView
from display import call_overlay, calls_screen
from display.call_overlay import CallOverlay, caller_line, clock_text, peer_line
from display.calls_screen import CallsScreen, notice_text
from display.system_settings_screen import SystemSettingsScreen
from platform_client import CallRefused, Kid, State, Target

PAIRED = State("paired", kids=(Kid("1", "Mia"),), active_kid_id="1")


class Manager:
    """What the screens see of the call manager: its view, and what they asked for."""

    def __init__(self):
        self.view, self.asked = CallView(), []

    @property
    def is_active(self):
        return self.view.state is not CallState.IDLE

    def request_call(self, target_id, peer=""):
        self.asked.append(("call", target_id, peer))

    def request_accept(self):
        self.asked.append("accept")

    def request_decline(self):
        self.asked.append("decline")

    def request_hang_up(self):
        self.asked.append("hang_up")


class Platform:
    def __init__(self):
        self.state, self.is_enabled, self.fails = PAIRED, True, None
        self.targets = [Target("a", "orb", "dodi-kitchen", ("1",)), Target("b", "orb", "dodi-attic", ("9",))]

    @property
    def is_paired(self):
        return self.state.status == "paired"

    def call_targets(self):
        if self.fails:
            raise CallRefused(self.fails)
        return self.is_enabled, self.targets

    def kid_names(self, kid_ids):
        return [kid.name for kid in self.state.kids if kid.id in kid_ids]


class Avatar:
    def __init__(self):
        self.platform, self.calls = Platform(), Manager()
        self._settings = {"audio": {"volume": 30}}  # as on a device set up before calls existed
        self.applied = []

    def theme_name(self):
        return "day"

    def _system_apply(self, key, value):
        self.applied.append((key, value))


@pytest.fixture
def surface():
    pygame.init()
    return pygame.Surface((800, 800))


def tap(screen, rect, up=True):
    screen.handle_event(pygame.event.Event(pygame.MOUSEBUTTONDOWN, pos=rect.center, button=1))
    if up:
        screen.handle_event(pygame.event.Event(pygame.MOUSEBUTTONUP, pos=rect.center, button=1))


def loaded(page, surface):
    for _ in range(200):
        if page._loaded_at is not None and not page._busy:
            break
        time.sleep(0.005)
    page.draw(surface)


# ----------------------------------------------------------------- the overlay


def test_says_who_is_calling():
    ringing = CallView(CallState.INCOMING)
    assert caller_line(ringing._replace(peer="Mia & Ben")) == "Mia & Ben is calling"
    assert caller_line(ringing._replace(is_from_app=True)) == "A parent is calling"
    assert caller_line(ringing) == "Another dodi is calling"
    assert peer_line(ringing._replace(is_from_app=True)) == "A parent"
    assert (clock_text(0), clock_text(75.9), clock_text(-3)) == ("0:00", "1:15", "0:00")


def test_accept_and_decline_are_only_asked_for_by_a_tap(surface, monkeypatch):
    avatar = Avatar()
    overlay = CallOverlay(avatar)
    avatar.calls.view = CallView(CallState.INCOMING, peer="Ben")
    overlay.draw(surface)
    assert avatar.calls.asked == []  # drawing a ringing call accepts nothing

    tap(overlay, overlay._buttons["accept"])
    assert avatar.calls.asked == []  # a finger that was already there does not count

    monkeypatch.setattr(call_overlay, "ARMED_AFTER_SECONDS", 0.0)
    tap(overlay, pygame.Rect(390, 80, 20, 20))  # beside the buttons
    assert avatar.calls.asked == []
    tap(overlay, overlay._buttons["decline"])
    tap(overlay, overlay._buttons["accept"])
    assert avatar.calls.asked == ["decline", "accept"]


def test_every_state_of_a_call_can_be_drawn_and_left(surface, monkeypatch):
    monkeypatch.setattr(call_overlay, "ARMED_AFTER_SECONDS", 0.0)
    avatar = Avatar()
    overlay = CallOverlay(avatar)
    for state in (CallState.OUTGOING, CallState.CONNECTING, CallState.CONNECTED):
        for view in (CallView(state), CallView(state, peer="A very long name " * 4), CallView(state, is_from_app=True)):
            avatar.calls.view = view
            overlay.draw(surface)
            assert list(overlay._buttons) == ["hang_up"] and overlay.sig()[2] is state
        tap(overlay, overlay._buttons["hang_up"])
    assert avatar.calls.asked == ["hang_up"] * 3
    overlay.theme_name = "night"
    overlay.draw(surface)


# --------------------------------------------------------------- the calls page


def test_a_tap_on_a_device_asks_for_the_call(surface):
    avatar = Avatar()
    page = CallsScreen(avatar)
    page.open()
    loaded(page, surface)
    rows = [(target_id, label) for _, target_id, label in page._rows]
    assert rows == [("a", "Mia"), ("b", "dodi-attic")]  # kids it knows by name, else the device's name

    first = page._rows[0][0]
    page.handle_event(pygame.event.Event(pygame.MOUSEBUTTONDOWN, pos=first.center, button=1))
    page.handle_event(pygame.event.Event(pygame.MOUSEBUTTONUP, pos=(first.centerx + 200, first.centery), button=1))
    assert avatar.calls.asked == []  # that was a swipe back to the avatar
    tap(page, first)
    assert avatar.calls.asked == [("call", "a", "Mia")]


def test_says_why_there_is_nobody_to_call(surface):
    avatar = Avatar()
    page = CallsScreen(avatar)
    for change in ("nobody", "switched off", "offline", "something new", "unpaired"):
        platform = avatar.platform = Platform()
        if change == "nobody":
            platform.targets = []
        elif change == "switched off":
            platform.is_enabled = False
        elif change == "unpaired":
            platform.state = State()
        else:
            platform.fails = change
        page._loaded_at = None
        page.open()
        loaded(page, surface)
        assert page._rows == []
    avatar.calls.view = CallView(notice="not_reachable")
    page.draw(surface)
    assert "not_reachable" not in page.sig() and "Not reachable right now" in page.sig()


def test_one_message_for_every_reason_a_device_is_not_reachable():
    assert notice_text("busy") == notice_text("not_reachable") == "Not reachable right now"
    assert notice_text(None) is None
    assert notice_text("something new") == calls_screen.FALLBACK_NOTICE


# ------------------------------------------------------------------ the switch


def test_calls_are_off_until_somebody_switches_them_on_at_the_device(surface):
    avatar = Avatar()
    screen = SystemSettingsScreen(avatar)
    screen._wifi.start_scan = lambda **_: None
    screen.open("general", "connection")
    screen.draw(surface)
    assert not screen._connection._takes_calls()

    switch = screen._rects["switch_calls"]
    screen.handle_event(pygame.event.Event(pygame.MOUSEBUTTONDOWN, pos=switch.center, button=1))
    screen.draw(surface)
    assert avatar._settings["calls"] == {"enabled": True}
    assert avatar.applied == [("calls.enabled", True)]

    screen.handle_event(pygame.event.Event(pygame.MOUSEBUTTONDOWN, pos=switch.center, button=1))
    assert avatar.applied[-1] == ("calls.enabled", False)

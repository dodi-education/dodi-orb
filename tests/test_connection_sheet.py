import time

import pygame
import pytest

from display.system_settings_screen import SystemSettingsScreen
from display.connection_sheet import format_code
from platform_client import Kid, PlatformError, State

UNPAIRED = State()
PAIRED = State("paired", kids=(Kid("1", "Mia"), Kid("2", "Ben")), active_kid_id="1")


class FakePlatform:
    def __init__(self, state):
        self.state, self.calls, self.fails = state, [], None

    def pair(self, code):
        self.calls.append(("pair", code))

    def select_kid(self, kid_id):
        self.calls.append(("select_kid", kid_id))

    def unpair(self):
        self.calls.append(("unpair", None))
        if self.fails:
            raise PlatformError(self.fails)


class FakeAvatar:
    _settings = {}

    def __init__(self, platform):
        self.platform = platform

    def theme_name(self):
        return "day"


@pytest.fixture
def ui():
    pygame.init()
    surface = pygame.Surface((800, 800))

    def make(state, notice=None):
        platform = FakePlatform(state)
        screen = SystemSettingsScreen(FakeAvatar(platform))
        screen._wifi.start_scan = lambda **_: None
        screen.open("general", "connection", notice)
        screen.draw(surface)
        screen.surface = surface
        return screen, platform

    return make


def tap(screen, target):
    rect = screen._rects[target] if isinstance(target, str) else target
    screen.handle_event(pygame.event.Event(pygame.MOUSEBUTTONDOWN, pos=rect.center, button=1))
    screen.draw(screen.surface)


def type_code(screen, text):
    for ch in text:
        tap(screen, next(r for r, label in screen._rects["_kb_keys"] if label.lower() == ch.lower()))


def settle(screen):
    for _ in range(100):
        if not screen._connection._busy:
            break
        time.sleep(0.01)
    screen.draw(screen.surface)


def test_typing_a_code_connects(ui):
    screen, platform = ui(UNPAIRED)
    type_code(screen, "kphx4821abc")
    tap(screen, "kb_action")
    assert platform.calls == []  # one character is missing
    type_code(screen, "l0io")  # letters no code contains
    type_code(screen, "dzz")
    tap(screen, "kb_action")
    settle(screen)
    assert platform.calls == [("pair", "KPHX4821ABCD")]


def test_shows_the_code_in_groups():
    assert format_code("KPHX48") == "KPHX-48··-····"


def test_choosing_a_kid_and_disconnecting_after_a_question(ui):
    screen, platform = ui(PAIRED)
    tap(screen, screen._rects["_kid_rows"][1][0])
    settle(screen)
    tap(screen, "disconnect")
    tap(screen, "confirm_cancel")
    assert platform.calls == [("select_kid", "2")]
    tap(screen, "disconnect")
    tap(screen, "confirm_go")
    settle(screen)
    assert platform.calls[-1] == ("unpair", None)


def test_a_disconnect_that_failed_is_shown(ui):
    screen, platform = ui(PAIRED)
    platform.fails = "offline"
    screen._connection.disconnect()
    settle(screen)
    assert screen._connection._error == "offline"


def test_every_state_can_be_drawn(ui):
    for state in (
        UNPAIRED,
        UNPAIRED._replace(error="something new"),
        UNPAIRED._replace(status="pairing"),
        PAIRED,
        PAIRED._replace(kids=()),
    ):
        ui(state)
    ui(PAIRED, notice="insufficient_balance")

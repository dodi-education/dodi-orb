import time

import pygame
import pytest

from display.system_settings_screen import SystemSettingsScreen
from display.family_sheet import format_code
from hub import HubError

UNPAIRED = {"status": "unpaired", "error": None, "kids": [], "activeKidId": None}
PAIRED = {
    "status": "paired",
    "error": None,
    "kids": [{"id": "1", "name": "Mia"}, {"id": "2", "name": "Ben"}],
    "activeKidId": "1",
}


class FakeHub:
    def __init__(self, state):
        self.state, self.calls, self.fails = state, [], None

    def snapshot(self):
        return dict(self.state)

    def request(self, method, params=None):
        self.calls.append((method, params))
        if self.fails:
            raise HubError(self.fails)


class FakeAvatar:
    _settings = {}

    def __init__(self, hub):
        self.hub = hub

    def theme_name(self):
        return "day"


@pytest.fixture
def ui():
    pygame.init()
    surface = pygame.Surface((800, 800))

    def make(state, notice=None):
        hub = FakeHub(state)
        screen = SystemSettingsScreen(FakeAvatar(hub))
        screen._wifi.start_scan = lambda **_: None
        screen.open("general", "family", notice)
        screen.draw(surface)
        screen.surface = surface
        return screen, hub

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
        if not screen._family._busy:
            break
        time.sleep(0.01)
    screen.draw(screen.surface)


def test_typing_a_code_connects(ui):
    screen, hub = ui(UNPAIRED)
    type_code(screen, "kphx4821abc")
    tap(screen, "kb_action")
    assert hub.calls == []  # one character is missing
    type_code(screen, "l0io")  # letters no code contains
    type_code(screen, "dzz")
    tap(screen, "kb_action")
    settle(screen)
    assert hub.calls == [("pair", {"code": "KPHX4821ABCD"})]


def test_shows_the_code_in_groups():
    assert format_code("KPHX48") == "KPHX-48··-····"


def test_choosing_a_kid_and_disconnecting_after_a_question(ui):
    screen, hub = ui(PAIRED)
    tap(screen, screen._rects["_kid_rows"][1][0])
    settle(screen)
    tap(screen, "family_disconnect")
    tap(screen, "confirm_cancel")
    assert hub.calls == [("select_kid", {"kidId": "2"})]
    tap(screen, "family_disconnect")
    tap(screen, "confirm_go")
    settle(screen)
    assert hub.calls[-1] == ("unpair", None)


def test_every_state_can_be_drawn(ui):
    for state in (
        UNPAIRED,
        {**UNPAIRED, "error": "something new"},
        {**UNPAIRED, "status": "pairing"},
        {**UNPAIRED, "status": "unavailable"},
        PAIRED,
        {**PAIRED, "kids": []},
    ):
        ui(state)
    ui(PAIRED, notice="insufficient_balance")

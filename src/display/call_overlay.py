"""The call on the screen: somebody rings, this dodi rings somebody, a call runs.

Drawn over everything else for as long as :class:`calls.CallManager` has a call,
and it takes every touch during that time. The buttons only ask: accepting,
declining and hanging up are done by the control loop. Nothing here ever accepts
a call by itself, and a button that appears under a finger does not count.
"""

from __future__ import annotations

import time

import pygame

from calls import CallState

from . import icons, theme, widgets

SIZE = 800
CX = SIZE // 2

INCOMING_FROM = "{peer} is calling"
INCOMING_PARENT = "A parent is calling"
INCOMING_UNKNOWN = "Another dodi is calling"
OUTGOING_TO = "Calling {peer}…"
OUTGOING_UNKNOWN = "Calling…"
CONNECTING = "Connecting…"
IN_CALL_PARENT = "A parent"
IN_CALL_UNKNOWN = "In a call"
ACCEPT, DECLINE, CANCEL, HANG_UP = "Accept", "Decline", "Cancel", "Hang up"

ACCEPT_COLOR = (64, 168, 110)
DECLINE_COLOR = (206, 92, 80)
BUTTON_RADIUS = 78
# A touch that began before the buttons could be read does not count.
ARMED_AFTER_SECONDS = 0.6


def caller_line(view) -> str:
    """Who rings: the kids of the calling dodi, or a parent in the dodi app."""
    if view.is_from_app:
        return INCOMING_PARENT
    return INCOMING_FROM.format(peer=view.peer) if view.peer else INCOMING_UNKNOWN


def peer_line(view) -> str:
    if view.is_from_app:
        return IN_CALL_PARENT
    return view.peer or IN_CALL_UNKNOWN


def clock_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


class CallOverlay:
    """Stateless but for the buttons it drew. Lives in the avatar thread."""

    def __init__(self, avatar):
        self._avatar = avatar
        self.theme_name = "day"
        self._bg = None
        self._buttons: dict = {}     # name -> rect, as drawn
        self._state = CallState.IDLE
        self._state_since = 0.0      # this thread's clock: when the buttons changed
        self._has_touch = False

    def _view(self):
        return self._avatar.calls.view

    def _track_state(self, state) -> None:
        if state is not self._state:
            self._state, self._state_since = state, time.monotonic()
            self._buttons = {}

    def sig(self):
        """Adaptive-fps repaint key: the state, who it is, and the running second."""
        view = self._view()
        return ("call", self._avatar.theme_name(), view.state, view.peer, view.is_from_app,
                int(time.monotonic() * 2))

    # --------------------------------------------------------- event input

    def handle_event(self, event) -> None:
        t = event.type
        if t in (pygame.FINGERDOWN, pygame.FINGERMOTION, pygame.FINGERUP):
            self._has_touch = True
        if t in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP, pygame.MOUSEMOTION) and self._has_touch:
            return  # the touchscreen sends both; count each tap once
        if t not in (pygame.FINGERDOWN, pygame.MOUSEBUTTONDOWN):
            return
        self._track_state(self._view().state)
        if time.monotonic() - self._state_since < ARMED_AFTER_SECONDS:
            return
        xy = widgets.event_xy(event, SIZE)
        if xy is None:
            return
        calls = self._avatar.calls
        for name, rect in self._buttons.items():
            if rect.collidepoint(xy):
                if name == "accept":
                    calls.request_accept()
                elif name == "decline":
                    calls.request_decline()
                else:
                    calls.request_hang_up()
                return

    # ---------------------------------------------------------------- draw

    def draw(self, screen) -> None:
        view = self._view()
        self._track_state(view.state)
        tn = self._avatar.theme_name()
        if tn != self.theme_name:
            self.theme_name = tn
            self._bg = None
        th = theme.THEMES[self.theme_name]
        if self._bg is None:
            self._bg = theme.make_gradient_bg(SIZE, SIZE, th["bg_top"], th["bg_bottom"])
        screen.blit(self._bg, (0, 0))
        self._buttons = {}

        state = view.state
        if state is CallState.INCOMING:
            self._head(screen, th, "phone-incoming", caller_line(view), pulse=True)
            self._button(screen, "decline", CX - 130, DECLINE, "phone-off", DECLINE_COLOR, th)
            self._button(screen, "accept", CX + 130, ACCEPT, "phone", ACCEPT_COLOR, th)
        elif state is CallState.OUTGOING:
            line = OUTGOING_TO.format(peer=view.peer) if view.peer else OUTGOING_UNKNOWN
            self._head(screen, th, "phone-outgoing", line, pulse=True)
            self._button(screen, "hang_up", CX, CANCEL, "phone-off", DECLINE_COLOR, th)
        elif state is CallState.CONNECTING:
            self._head(screen, th, "phone", CONNECTING, pulse=True)
            self._button(screen, "hang_up", CX, CANCEL, "phone-off", DECLINE_COLOR, th)
        elif state is CallState.CONNECTED:
            self._head(screen, th, "phone", peer_line(view))
            elapsed = clock_text(time.monotonic() - self._state_since)
            widgets.text(screen, elapsed, 30, 800, th["muted"], center=(CX, 398))
            self._button(screen, "hang_up", CX, HANG_UP, "phone-off", DECLINE_COLOR, th)

    def _head(self, screen, th, icon, line, pulse=False) -> None:
        radius = 62 + (6 if pulse and int(time.monotonic() * 2) % 2 else 0)
        widgets.alpha_circle(screen, (CX, 210), radius + 16, (*theme.ACCENT, 40))
        pygame.draw.circle(screen, theme.ACCENT, (CX, 210), 62)
        icons.blit(screen, icon, CX, 210, 58, (255, 255, 255))
        size = 40
        while size > 24 and widgets.text_w(line, size, 900) > 600:
            size -= 2
        widgets.text(screen, line, size, 900, th["ink"], center=(CX, 340))

    def _button(self, screen, name, cx, label, icon, color, th) -> None:
        center = (cx, 540)
        pygame.draw.circle(screen, color, center, BUTTON_RADIUS)
        icons.blit(screen, icon, cx, 540, 70, (255, 255, 255))
        widgets.text(screen, label, 22, 800, th["ink"], center=(cx, 540 + BUTTON_RADIUS + 30))
        self._buttons[name] = pygame.Rect(cx - BUTTON_RADIUS, 540 - BUTTON_RADIUS,
                                          2 * BUTTON_RADIUS, 2 * BUTTON_RADIUS)

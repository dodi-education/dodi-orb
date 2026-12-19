"""Calls page: the family's other devices, one tap to call one.

A peer :class:`~display.avatar.DisplayMode` like the info screen, one swipe to
the right of the avatar. It only exists while "Calls" is switched on in the
settings. The list comes from the platform on a worker thread, so the render
loop never waits; the call itself is placed by the control loop
(:class:`calls.CallManager`), this page only asks for it.
"""

from __future__ import annotations

import threading
import time

import pygame

from platform_client import CallRefused

from . import icons, theme, widgets

SIZE = 800
CX = SIZE // 2

TITLE = "CALL"
LOADING = "Looking who is there…"
NOBODY = "Nobody to call yet"
NOBODY_HINT = "Switch on Calls on another dodi of your family"
NOT_PAIRED = "Connect this dodi to the dodi app first"
NOT_AVAILABLE = "Calls are not available yet"
UNNAMED = "dodi"

# Why a list can't be shown (CallRefused.code).
LIST_ERRORS = {
    "offline": "No connection to dodi",
    "not_paired": NOT_PAIRED,
}
FALLBACK_LIST_ERROR = "That did not work. Swipe back and try again"

# Why a call did not happen or ended (CallView.notice).
NOTICES = {
    "not_reachable": "Not reachable right now",
    "busy": "Not reachable right now",
    "not_enabled": NOT_AVAILABLE,
    "offline": "No connection to dodi",
    "not_paired": NOT_PAIRED,
}
FALLBACK_NOTICE = "The call did not work"

ROW_W, ROW_H, ROW_GAP = 480, 96, 14
MAX_ROWS = 4
# Ask the platform again this often while the page is open.
REFRESH_SECONDS = 30.0
ERROR_COLOR = (206, 92, 80)


def notice_text(notice: str | None) -> str | None:
    return None if notice is None else NOTICES.get(notice, FALLBACK_NOTICE)


class CallsScreen:
    """Stateful calls page. Lives in (and is driven by) the avatar thread."""

    def __init__(self, avatar):
        self._avatar = avatar
        self.theme_name = "day"
        self._bg = None
        self._rows: list = []            # (rect, target id, label), as drawn
        self._down_xy = None
        self._lock = threading.Lock()
        self._busy = False
        self._loaded_at = None           # monotonic time of the last answer
        self._targets: list = []         # (target id, label)
        self._is_enabled = True
        self._error: str | None = None

    # ---------------------------------------------------------------- state

    @property
    def _platform(self):
        return self._avatar.platform

    def open(self) -> None:
        self.theme_name = self._avatar.theme_name()
        self._bg = None
        self._down_xy = None
        self.refresh()

    def refresh(self) -> None:
        """Ask the platform who can be called, on a worker thread."""
        platform = self._platform
        if platform is None or self._busy:
            return
        self._busy = True

        def work():
            targets, is_enabled, error = [], True, None
            try:
                is_enabled, found = platform.call_targets()
                for target in found:
                    names = platform.kid_names(target.kid_ids)
                    targets.append((target.id, " & ".join(names) or target.name or UNNAMED))
            except CallRefused as refusal:
                error = refusal.code
            except Exception:  # must not kill the UI
                error = "failed"
            with self._lock:
                self._targets, self._is_enabled, self._error = targets, is_enabled, error
                self._loaded_at = time.monotonic()
                self._busy = False

        threading.Thread(target=work, name="calls-screen", daemon=True).start()

    def _snapshot(self):
        with self._lock:
            return list(self._targets), self._is_enabled, self._error, self._loaded_at

    def _notice(self) -> str | None:
        calls = self._avatar.calls
        return notice_text(calls.view.notice) if calls is not None else None

    def sig(self):
        """Adaptive-fps repaint key: changes whenever visible content changes."""
        targets, is_enabled, error, loaded_at = self._snapshot()
        return ("calls", self._avatar.theme_name(), tuple(targets), is_enabled, error,
                loaded_at is None, self._notice())

    # --------------------------------------------------------- event input

    def handle_event(self, event) -> None:
        """A tap on a row asks for the call; fires on release if it stayed a tap."""
        t = event.type
        if t in (pygame.FINGERDOWN, pygame.MOUSEBUTTONDOWN):
            self._down_xy = widgets.event_xy(event, SIZE)
            return
        if t not in (pygame.FINGERUP, pygame.MOUSEBUTTONUP):
            return
        up, down = widgets.event_xy(event, SIZE), self._down_xy
        self._down_xy = None
        if up is None or down is None:
            return
        if abs(up[0] - down[0]) > 28 or abs(up[1] - down[1]) > 28:
            return  # was a swipe, not a tap
        calls = self._avatar.calls
        if calls is None:
            return
        for rect, target_id, label in self._rows:
            if rect.collidepoint(up) and rect.collidepoint(down):
                calls.request_call(target_id, label)
                return

    # ---------------------------------------------------------------- draw

    def draw(self, screen) -> None:
        tn = self._avatar.theme_name()
        if tn != self.theme_name:
            self.theme_name = tn
            self._bg = None
        th = theme.THEMES[self.theme_name]
        if self._bg is None:
            self._bg = theme.make_gradient_bg(SIZE, SIZE, th["bg_top"], th["bg_bottom"])
        screen.blit(self._bg, (0, 0))
        self._rows = []

        targets, is_enabled, error, loaded_at = self._snapshot()
        if loaded_at is not None and time.monotonic() - loaded_at > REFRESH_SECONDS:
            self.refresh()

        widgets.text(screen, TITLE, 16, 800, th["muted"], center=(CX, 132))
        platform = self._platform
        if platform is None or not platform.is_paired:
            self._message(screen, th, NOT_PAIRED)
        elif loaded_at is None:
            self._message(screen, th, LOADING)
        elif error is not None:
            self._message(screen, th, LIST_ERRORS.get(error, FALLBACK_LIST_ERROR))
        elif not is_enabled:
            self._message(screen, th, NOT_AVAILABLE)
        elif not targets:
            self._message(screen, th, NOBODY, NOBODY_HINT)
        else:
            self._draw_rows(screen, th, targets[:MAX_ROWS])

        notice = self._notice()
        if notice:
            widgets.text(screen, notice, 19, 800, ERROR_COLOR, center=(CX, 672))

    def _message(self, screen, th, title, sub=None) -> None:
        icons.blit(screen, "phone", CX, 330, 64, th["muted"])
        widgets.text(screen, title, 22, 800, th["ink"], center=(CX, 408))
        if sub:
            widgets.text(screen, sub, 16, 700, th["muted"], center=(CX, 444))

    def _draw_rows(self, screen, th, targets) -> None:
        total = len(targets) * ROW_H + (len(targets) - 1) * ROW_GAP
        y = 400 - total // 2
        for target_id, label in targets:
            rect = pygame.Rect(CX - ROW_W // 2, y, ROW_W, ROW_H)
            pygame.draw.rect(screen, th["surface"], rect, border_radius=30)
            badge = (rect.x + 20 + 30, rect.centery)
            pygame.draw.circle(screen, theme.ACCENT, badge, 30)
            icons.blit(screen, "phone", badge[0], badge[1], 30, (255, 255, 255))
            shown = _fit(label, 30, 800, rect.w - 120)
            widgets.text(screen, shown, 30, 800, th["ink"], midleft=(rect.x + 100, rect.centery))
            self._rows.append((rect, target_id, label))
            y += ROW_H + ROW_GAP


def _fit(label: str, size: int, weight: int, width: int) -> str:
    """``label`` shortened with an ellipsis until it fits ``width`` pixels."""
    if widgets.text_w(label, size, weight) <= width:
        return label
    while len(label) > 1 and widgets.text_w(label + "…", size, weight) > width:
        label = label[:-1]
    return label.rstrip() + "…"

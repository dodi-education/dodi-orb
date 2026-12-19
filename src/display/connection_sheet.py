"""The "dodi app" sheet of the system settings: connect this bot to a family.

Unpaired it takes the code a parent sees in the dodi app; paired it shows the
kids the bot may talk to, the "Calls" switch (may the family's other devices
call this one; off unless somebody switches it on here) and lets a parent
disconnect it. The work is done by
:mod:`platform_client`, on a worker thread so the render loop never waits.
Drawing and hit-testing primitives come from the settings screen.
"""

from __future__ import annotations

import threading
from typing import Callable

import pygame

from platform_client import PlatformError, State

from . import icons, theme, widgets

CODE_LENGTH = 12
# What codes are made of: no I, L, O and 0, which are easy to mix up.
CODE_CHARS = set("ABCDEFGHJKMNPQRSTUVWXYZ123456789")

ERROR_COLOR = (206, 92, 80)

# State.error -> what a parent can do about it.
PAIRING_ERRORS = {
    "invalid_code": "That is not a valid code",
    "unknown_code": "Code not found. Check it or create a new one",
    "code_used": "This code was used already. Create a new one",
    "expired": "The code is too old. Create a new one",
    "too_many_attempts": "Too many attempts. Wait 10 minutes",
    "cancelled": "Wrong code. Create a new one in the app",
    "not_trusted": "This did not come from your app. Try a new code",
    "offline": "No internet connection",
}
FALLBACK_ERROR = "That did not work. Please try again"

# Why a paired bot can't talk right now (Conversation.refusal, PlatformError.code).
REFUSALS = {
    "insufficient_balance": "Your dodi AI credit is used up",
    "key_locked": "dodi AI is paused for your account",
    "not_available": "dodi AI is not available",
    "offline": "No connection to dodi",
}
FALLBACK_REFUSAL = "dodi AI does not answer right now"

CALLS_TITLE = "Calls"
CALLS_ON = "Your family's devices can call this dodi"
CALLS_OFF = "Nobody can call this dodi"


def format_code(code: str) -> str:
    """``KPHX48`` -> ``KPHX-48··-····``"""
    padded = code.ljust(CODE_LENGTH, "·")
    return "-".join(padded[i:i + 4] for i in range(0, CODE_LENGTH, 4))


class ConnectionSheet:
    def __init__(self, owner):
        self._owner = owner          # SystemSettingsScreen
        self._code = ""
        self._busy = False
        self._error: str | None = None
        self.notice: str | None = None  # why talking did not work, shown once
        self._hide_error = False        # typing again clears the last error

    @property
    def _platform(self):
        return self._owner._avatar.platform

    def _state(self) -> State:
        return self._platform.state if self._platform is not None else State()

    def status_label(self) -> str:
        """The navigation row's status."""
        state = self._state()
        if state.status == "paired":
            return next((k.name for k in state.kids if k.id == state.active_kid_id), "Connected")
        return "Connecting…" if state.status == "pairing" else "Not connected"

    def open(self, notice: str | None = None) -> None:
        self._code = ""
        self._error = None
        self._hide_error = True
        self.notice = notice

    # --------------------------------------------------------------- actions

    def _run(self, action: Callable[[], None]) -> None:
        """Do something that may ask the platform, on a worker thread."""
        if self._busy:
            return
        self._busy, self._error = True, None

        def work():
            try:
                action()
            except PlatformError as e:
                self._error = e.code
            except Exception:  # must not kill the UI
                self._error = "failed"
            finally:
                self._busy = False

        threading.Thread(target=work, name="connection-sheet", daemon=True).start()

    def disconnect(self) -> None:
        self.notice = None
        self._run(self._platform.unpair)

    # ---------------------------------------------------------------- input

    def handle(self, xy) -> None:
        o = self._owner
        if o._hit("sheet_close", xy):
            o.sub = None
            return
        state = self._state()
        if state.status == "paired":
            for rect, kid_id in o._rects.get("_kid_rows", []):
                if rect.collidepoint(xy):
                    if kid_id != state.active_kid_id:
                        self._run(lambda: self._platform.select_kid(kid_id))
                    return
            if o._hit("switch_calls", xy):
                self._set_calls(not self._takes_calls())
                return
            if o._hit("disconnect", xy):
                o._confirm = "disconnect"
                return
        elif state.status == "unpaired" and not self._busy:
            if o._kb_event(xy, self._on_char, self._on_back, self._on_connect):
                return
        if not o._hit("sheet_panel", xy):
            o.sub = None

    def _takes_calls(self) -> bool:
        return bool(self._owner._get(("calls", "enabled"), False))

    def _set_calls(self, enabled: bool) -> None:
        """Write the switch; the platform is told through the live-apply hook."""
        self._owner._set(("calls", "enabled"), enabled, apply_key="calls.enabled")

    def _on_char(self, ch: str) -> None:
        ch = ch.upper()
        if ch in CODE_CHARS and len(self._code) < CODE_LENGTH:
            self._code += ch
            self._hide_error = True

    def _on_back(self) -> None:
        self._code = self._code[:-1]
        self._hide_error = True

    def _on_connect(self) -> None:
        if len(self._code) == CODE_LENGTH:
            self._hide_error = False
            code, self._code = self._code, ""
            self._run(lambda: self._platform.pair(code))

    # ----------------------------------------------------------------- draw

    def draw(self, screen, th) -> None:
        o = self._owner
        panel = o._sheet(screen, th, 540, 588)
        o._sheet_header(screen, th, panel, "dodi app")
        state = self._state()
        if state.status == "paired":
            self._draw_paired(screen, th, panel, state)
        elif state.status == "pairing" or self._busy:
            o._spinner(screen, th, panel.centerx, panel.centery - 30, 24, theme.ACCENT)
            self._lines(screen, th, panel, panel.centery + 34,
                        "Connecting…", "Keep the dodi app open on your phone")
        else:
            self._draw_code(screen, th, panel, state)

    @staticmethod
    def _lines(screen, th, panel, y, title, sub) -> None:
        widgets.text(screen, title, 19, 800, th["ink"], center=(panel.centerx, y))
        widgets.text(screen, sub, 15, 600, th["muted"], center=(panel.centerx, y + 28))

    def _draw_code(self, screen, th, panel, state: State) -> None:
        o = self._owner
        widgets.text(screen, "In the dodi app, open Settings, Access, Add device",
                     15, 700, th["muted"], center=(panel.centerx, panel.y + 88))
        widgets.text(screen, "and type the code it shows", 15, 700, th["muted"],
                     center=(panel.centerx, panel.y + 110))
        fld = pygame.Rect(panel.x + 22, panel.y + 138, panel.w - 44, 72)
        pygame.draw.rect(screen, th["surface2"], fld, border_radius=18)
        widgets.text(screen, format_code(self._code), 34, 800,
                     th["ink"] if self._code else th["muted"], center=fld.center)
        code = None if self._hide_error else (self._error or state.error)
        if code:
            widgets.text(screen, PAIRING_ERRORS.get(code, FALLBACK_ERROR), 15, 800, ERROR_COLOR,
                         center=(panel.centerx, fld.bottom + 24))
        o._draw_keyboard(screen, th, panel, "Connect")

    def _draw_paired(self, screen, th, panel, state: State) -> None:
        o = self._owner
        y = panel.y + 78
        if self.notice:
            box = pygame.Rect(panel.x + 22, y, panel.w - 44, 62)
            pygame.draw.rect(screen, th["surface2"], box, border_radius=16)
            widgets.text(screen, REFUSALS.get(self.notice, FALLBACK_REFUSAL), 17, 800, th["ink"],
                         center=(box.centerx, box.centery - 10))
            widgets.text(screen, "A parent can check this in the dodi app", 14, 600, th["muted"],
                         center=(box.centerx, box.centery + 13))
            y = box.bottom + 16
        kids = state.kids
        widgets.text(screen, "Dodi talks to", 15, 700, th["muted"], center=(panel.centerx, y + 8))
        y += 28
        calls = pygame.Rect(panel.x + 22, panel.bottom - 22 - 56 - 14 - 72, panel.w - 44, 72)
        bottom = calls.y - 16
        rowh = 60
        rows = []
        for kid in kids[:max(0, (bottom - y) // rowh)]:
            r = pygame.Rect(panel.x + 22, y, panel.w - 44, rowh - 6)
            on = kid.id == state.active_kid_id
            pygame.draw.rect(screen, th["surface2"] if on else th["surface"], r, border_radius=16)
            widgets.text(screen, kid.name, 20, 800, th["ink"], midleft=(r.x + 24, r.centery))
            if on:
                icons.blit(screen, "check", r.right - 28, r.centery, 22, theme.ACCENT)
            rows.append((r, kid.id))
            y += rowh
        o._rects["_kid_rows"] = rows
        if not kids:
            o._spinner(screen, th, panel.centerx, y + 40, 18, theme.ACCENT)
        if self._error:
            text = REFUSALS.get(self._error, FALLBACK_ERROR)
            widgets.text(screen, text, 15, 800, ERROR_COLOR, center=(panel.centerx, bottom + 2))
        self._draw_calls(screen, th, calls)
        btn = pygame.Rect(panel.x + 22, panel.bottom - 22 - 56, panel.w - 44, 56)
        pygame.draw.rect(screen, ERROR_COLOR, btn, width=2, border_radius=18)
        widgets.text(screen, "Disconnecting…" if self._busy else "Disconnect", 18, 800, ERROR_COLOR,
                     center=btn.center)
        o._rects["disconnect"] = btn

    def _draw_calls(self, screen, th, row) -> None:
        """The "Calls" switch: off until somebody switches it on at this device."""
        on = self._takes_calls()
        pygame.draw.rect(screen, th["surface2"], row, border_radius=16)
        icons.blit(screen, "phone", row.x + 34, row.centery, 26, theme.ACCENT)
        widgets.text(screen, CALLS_TITLE, 19, 800, th["ink"], midleft=(row.x + 62, row.centery - 11))
        widgets.text(screen, CALLS_ON if on else CALLS_OFF, 14, 600, th["muted"],
                     midleft=(row.x + 62, row.centery + 12))
        widgets.draw_switch(screen, th, row.right - 16 - 74, row.centery - 21, on)
        self._owner._rects["switch_calls"] = row  # the whole row: an easy target

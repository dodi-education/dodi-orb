#!/usr/bin/env python3
"""
DODI - Didactic Doing Robot Companion
Main entry point for the application.

DODI runs a native, full-duplex live conversation with a cloud AI provider
(e.g. Gemini Live). It has two modes:

* DEAF   — the microphone is off (privacy default). The avatar wears headphones.
* NORMAL — the microphone is on and audio is streamed to/from the AI provider.

The screen is double-tapped to toggle modes. NORMAL drops back to DEAF after a
configurable inactivity timeout, or immediately on another double-tap.

A call with another device of the family is a third state on top of DEAF: the
conversation with the AI ends first, and the microphone only opens once a
person accepted the call on the screen (see ``calls``).
"""

import sys
import os
import signal
import logging
import argparse
import asyncio
import datetime as _dt
import time
from pathlib import Path
from typing import Optional


# Auto-activate virtual environment if not already active
def ensure_venv():
    """Re-exec using venv Python if not already in the virtual environment."""
    venv_path = Path(__file__).parent.parent / "venv"
    venv_python = venv_path / "bin" / "python"

    # Check if we're already in the project's venv
    in_venv = hasattr(sys, 'prefix') and sys.prefix != sys.base_prefix
    in_project_venv = in_venv and Path(sys.prefix).resolve() == venv_path.resolve()

    if not in_project_venv:
        if venv_python.exists():
            # Re-execute with venv Python
            import os
            os.execv(str(venv_python), [str(venv_python)] + sys.argv)
        else:
            # Venv doesn't exist - tell user to run install
            print("Virtual environment not found.")
            print("Please run: sudo ./scripts/install.sh")
            sys.exit(1)


ensure_venv()

# Now imports will use venv packages
from dotenv import load_dotenv

from audio import AudioInput, AudioOutput
from calls import CallManager
from calls.ringtone import Ringtone
from streaming.dodi_ai import DodiAiProvider
from streaming.factory import create_streaming_provider, is_provider_available
from conversation import InactivityTimer, Mode, TurnRecorder
from display import AvatarDisplay, detect_screen
from night_mode import NightModeManager
from night_mode.display_power import set_brightness, set_power
from alarm.manager import AlarmManager
from network import weather as weather_mod
from network import wifi as wifi_mod
from network.weather import WeatherController
from platform_client import PlatformClient, PlatformError
from settings_store import load_settings, save_settings
from log_config import LOG_FORMAT, setup_file_logging

# Load environment variables
PROJECT_DIR = Path(__file__).parent.parent
load_dotenv(PROJECT_DIR / ".env")

# Configure logging. The console handler is captured by systemd into the journal;
# file logging (optional) is added in main() once settings are loaded.
logging.basicConfig(
    level=logging.INFO,
    format=LOG_FORMAT,
)
logger = logging.getLogger("DODI")

# How often the control loop kicks a background weather refresh. The forecast
# changes slowly, so 15 minutes is plenty; the alarm forces an extra refresh just
# before it rings (see AlarmManager).
WEATHER_KICK_INTERVAL = 15 * 60.0


class DODI:
    """Main DODI application: a two-mode live-conversation companion."""

    def __init__(self, settings: dict, debug: bool = False):
        self.settings = settings
        self.running = False
        self.debug = debug

        # Audio settings
        audio_config = settings.get("audio", {})
        self.sample_rate = audio_config.get("sample_rate", 16000)
        self.device_name = audio_config.get("input_device")
        self.volume = audio_config.get("volume", 100)

        # Streaming config (the live conversation provider)
        streaming_config = settings.get("streaming", {})
        self.use_streaming = streaming_config.get("enabled", True)
        self.streaming_provider_name = streaming_config.get("active", "gemini")
        self.streaming_provider_config = streaming_config.get(self.streaming_provider_name, {})

        # Inactivity timeout: NORMAL -> DEAF after this many idle seconds.
        conversation_config = settings.get("conversation", {})
        self.active_timeout = conversation_config.get("timeout_seconds", 10.0)

        # Idle display-off (power_options). null/None => disabled in that context.
        power_cfg = settings.get("power_options", {})
        self._turn_off_day = power_cfg.get("turn_off_display")             # None | seconds
        self._turn_off_night = power_cfg.get("turn_off_display_night_mode")  # None | seconds
        self._last_interaction = time.monotonic()
        self._display_off = False
        self._display_context = "day"  # "day" | "night" | "alarm" | "settings"

        # Runtime state
        self._mode = Mode.DEAF
        self._timer = InactivityTimer(self.active_timeout)
        self._provider = None
        self._persona: str = ""

        # The family this bot belongs to, if a parent connected it in the dodi app.
        self._platform = PlatformClient()
        self._turns: Optional[TurnRecorder] = None  # set while a family's talk is recorded

        # Shared weather forecast: fetched in the background and injected into the
        # AI system prompt so the user can ask about the weather. Shared with the
        # info screen (same cache) via avatar.bind_weather() in main().
        self._weather = WeatherController()
        self._last_weather_kick = None  # None -> fetch on the first loop tick

        # Display (wired up by main())
        self._avatar: Optional[AvatarDisplay] = None
        # Night mode + alarm engine (wired up by main())
        self._night_mode: Optional[NightModeManager] = None
        self._alarm = None

        # Audio components (lazy; also used by night_mode for the alarm)
        self._audio_input: Optional[AudioInput] = None
        self._audio_output: Optional[AudioOutput] = None

        # Calls with the family's other devices. Off unless the "Calls" switch is
        # on; the platform is told the switch's position at every (re)connect.
        self._platform.set_takes_calls(self._calls_enabled())
        self._calls = CallManager(
            self._platform,
            self._open_call_room,
            Ringtone(self._init_audio_output, self._ring_volume),
            is_enabled=self._calls_enabled,
            is_blocked=self._is_call_blocked,
            before_call=self._enter_deaf,
            on_incoming=self._on_incoming_call,
            ring_timeout_seconds=float(self._calls_config().get("ring_timeout_seconds", 45)),
        )

    # --------------------------------------------------------------- helpers

    def _init_audio_input(self) -> AudioInput:
        """Initialize (but do not start) the microphone capture."""
        if self._audio_input is None:
            self._audio_input = AudioInput(
                sample_rate=self.sample_rate,
                device_name=self.device_name,
            )
        return self._audio_input

    def _init_audio_output(self) -> AudioOutput:
        """Initialize audio output (used by night_mode for the alarm)."""
        if self._audio_output is None:
            self._audio_output = AudioOutput(volume=self.volume)
        return self._audio_output

    # ----------------------------------------------------------------- calls

    def _calls_config(self) -> dict:
        return self.settings.get("calls") or {}

    def _calls_enabled(self) -> bool:
        """The device's "Calls" switch (off by default)."""
        return bool(self._calls_config().get("enabled", False))

    def _ring_volume(self) -> int:
        return int(self._calls_config().get("ring_volume", 60))

    def _is_call_blocked(self) -> bool:
        """Night mode and a ringing alarm win over a call: unreachable while they last."""
        if self._night_mode is not None and self._night_mode.is_active():
            return True
        return self._alarm is not None and self._alarm.is_ringing()

    def _open_call_room(self):
        """The audio of a call. Imported here: only a call needs the rtc library."""
        from calls.rtc import LiveKitRoom

        audio = self.settings.get("audio", {})
        return LiveKitRoom(input_device=self.device_name, output_device=audio.get("output_device"))

    def _on_incoming_call(self) -> None:
        """A call rings: it takes the screen, like an alarm does."""
        if self._avatar is not None:
            self._avatar.close_settings()
        self._last_interaction = time.monotonic()

    def apply_setting(self, key: str, value) -> None:
        """Live-apply a change from the system settings UI.

        The UI has already written ``value`` into the shared settings dict and saved
        it; this makes the *running* app honor it immediately for the keys that would
        otherwise only take effect on restart. Keys not handled here need no live hook
        (they are re-read from the dict when next used). Always best-effort.
        """
        try:
            if key == "audio.volume":
                v = int(value)
                self.volume = v
                if self._audio_output is not None:
                    self._audio_output.volume = v
                if self._provider is not None:
                    # Affects the openai path immediately; gemini's per-session output
                    # picks it up on the next activation (fine for a slider).
                    try:
                        self._provider.volume = v
                    except Exception:
                        pass
            elif key == "power_options.turn_off_display":
                self._turn_off_day = value            # None | seconds; read each tick
            elif key == "power_options.turn_off_display_night_mode":
                self._turn_off_night = value
            elif key == "night_mode.display.brightness":
                mgr = self._night_mode
                if mgr is not None:
                    mgr._brightness = int(value)
                    mgr.reapply_display()             # no-op unless a night session is active
            elif key == "night_mode.schedule":
                mgr = self._night_mode
                if mgr is not None:
                    mgr._schedule = value             # _run re-reads it within <=60s
            elif key == "night_mode.enabled":
                mgr = self._night_mode
                if mgr is not None:
                    mgr.set_enabled(bool(value))      # live start/stop of the scheduler
            elif key == "night_mode.disable_wifi":
                mgr = self._night_mode
                if mgr is not None:
                    # Applies on the next session transition (the manager re-reads it).
                    mgr._disable_wifi = bool(value)
            elif key == "internet.disable_wifi":
                self._apply_wifi_disabled(bool(value))
            elif key == "calls.enabled":
                self._platform.set_takes_calls(bool(value))
        except Exception as e:
            logger.warning(f"apply_setting({key!r}) failed: {e}")

    def _apply_wifi_disabled(self, disabled: bool) -> None:
        """Power the Wi-Fi radio off/on to match the Internet 'Disable Wi-Fi' setting.

        Disabling cuts all internet (the streaming assistant included). Enabling
        re-activates the radio, reconnects the last network, and nudges a weather
        refresh. We don't fight an active night session that wants Wi-Fi off.
        """
        if disabled:
            wifi_mod.radio_off()
            return
        night = self._night_mode
        if night is not None and night.is_active() and getattr(night, "_disable_wifi", False):
            return  # night mode is intentionally holding Wi-Fi off
        # radio_on() is fast and NetworkManager auto-reconnects saved profiles; we do
        # NOT block this (UI) thread on connect(). Nudge a weather refresh once back.
        wifi_mod.radio_on()
        self._last_weather_kick = None  # let the loop fetch a fresh forecast promptly

    def load_persona(self) -> str:
        """Load the active persona text (used as the AI system prompt)."""
        if self._persona:
            return self._persona

        persona_config = self.settings.get("persona", {})
        persona_dir = PROJECT_DIR / persona_config.get("directory", "personas/")
        active_persona = persona_config.get("active", "default")
        persona_file = persona_dir / f"{active_persona}.txt"

        if persona_file.exists():
            self._persona = persona_file.read_text()
            logger.info(f"Loaded persona: {active_persona}")
        else:
            logger.warning(f"Persona file not found: {persona_file}")
            self._persona = ""

        return self._persona

    # ----------------------------------------------------------------- weather

    def _weather_location(self):
        """``(lat, lon, name)`` if a usable weather location is configured, else None."""
        w = self.settings.get("weather", {}) or {}
        lat, lon, name = w.get("lat"), w.get("lon"), w.get("location_name")
        if lat is None or lon is None or not name:
            return None
        try:
            return float(lat), float(lon), str(name)
        except (TypeError, ValueError):
            return None

    def _maybe_refresh_weather(self) -> None:
        """Kick a background forecast fetch on a 15-minute cadence.

        Runs every control-loop tick but no-ops until ``WEATHER_KICK_INTERVAL``
        has elapsed since the last kick. Uses ``force=True`` so the cadence is a
        clean 15 minutes regardless of the controller's own freshness cache (which
        still guards the info screen's per-frame calls).
        """
        now = time.monotonic()
        if self._last_weather_kick is not None and \
                now - self._last_weather_kick < WEATHER_KICK_INTERVAL:
            return
        self._last_weather_kick = now
        loc = self._weather_location()
        if loc is not None:
            self._weather.start_fetch(loc[0], loc[1], force=True)

    def refresh_weather_now(self) -> None:
        """Force a fresh forecast fetch immediately (e.g. just before an alarm
        rings) and re-align the regular cadence so the loop doesn't double-fetch."""
        loc = self._weather_location()
        if loc is None:
            return
        self._weather.start_fetch(loc[0], loc[1], force=True)
        self._last_weather_kick = time.monotonic()

    def _weather_context(self) -> str:
        """Formatted forecast block for the system prompt (``""`` if unavailable)."""
        loc = self._weather_location()
        if loc is None:
            return ""
        results = self._weather.snapshot().get("results") or []
        if not results:
            return ""
        return weather_mod.forecast_context(loc[2], results, _dt.date.today())

    def build_system_prompt(self, instructions: Optional[str] = None) -> str:
        """The persona (or a family's ``instructions``) plus the weather forecast."""
        persona = instructions or self.load_persona()
        ctx = self._weather_context()
        if not ctx:
            return persona
        return f"{persona}\n\n{ctx}" if persona else ctx

    def _can_use_voice_streaming(self) -> bool:
        """True if streaming is enabled and the provider's API key is set."""
        return self.use_streaming and is_provider_available(self.streaming_provider_name)

    # ------------------------------------------------------- activity signals

    def _mark_activity(self) -> None:
        """Record voice activity: feeds both the DEAF timeout and display-idle."""
        self._timer.mark()
        self._last_interaction = time.monotonic()

    def _on_transcript(self, text: str) -> None:
        """Any transcript (user or AI) counts as conversation activity."""
        self._mark_activity()
        if self.debug and text.strip():
            print(f"[transcript] {text}")

    def _on_turn_end(self) -> None:
        """The AI finished a turn — recent activity, keep the session alive."""
        self._mark_activity()
        if self._turns is not None:
            self._turns.finish()

    def _open_connection_sheet(self, notice: Optional[str] = None) -> None:
        if self._avatar is not None:
            self._avatar.open_system_settings_at("general", "connection", notice)

    # ----------------------------------------------------------- mode changes

    async def _enter_normal(self) -> None:
        """DEAF -> NORMAL: mic on + connect to the live provider."""
        if self._mode == Mode.NORMAL:
            return

        if not self.use_streaming:
            logger.error("Voice streaming is disabled. Staying DEAF.")
            return

        # Connected to a family: the child's companion, on the family's dodi AI.
        family = None
        if self._platform.is_paired:
            loop = asyncio.get_running_loop()
            try:
                family = await loop.run_in_executor(None, self._platform.start_conversation)
            except PlatformError as e:
                logger.error(f"Cannot start a conversation: {e.code}. Staying DEAF.")
                self._open_connection_sheet("offline")
                return
            if family.voice is None and not self._can_use_voice_streaming():
                logger.error(f"dodi AI refused: {family.refusal}. Staying DEAF.")
                self._open_connection_sheet(family.refusal)
                return
        elif not self._can_use_voice_streaming():
            # Not connected and no API key of its own: ask for a parent's code.
            self._open_connection_sheet()
            return

        logger.info("Entering NORMAL mode (microphone on)")

        # Microphone on.
        audio_input = self._init_audio_input()
        audio_input.start()
        audio_input.clear_queue()

        # Fresh provider per activation (connect-on-activate).
        try:
            if family is not None and family.voice is not None:
                provider = DodiAiProvider(
                    **family.voice._asdict(),
                    greeting=family.greeting,
                    input_sample_rate=self.sample_rate,
                    volume=self.volume,
                )
            else:
                provider = create_streaming_provider(
                    self.streaming_provider_name,
                    self.streaming_provider_config,
                    input_sample_rate=self.sample_rate,
                    volume=self.volume,
                )
            if family is not None:
                self._turns = TurnRecorder(self._platform.record_turn)
                provider.on_fragment = self._turns.add
            await provider.start_session(
                system_prompt=self.build_system_prompt(family and family.instructions),
                on_transcript=self._on_transcript,
                on_end=self._on_turn_end,
            )
        except Exception as e:
            logger.error(f"Failed to start voice session: {e}")
            audio_input.stop()
            self._end_family_conversation()
            return

        self._provider = provider
        self._mode = Mode.NORMAL
        self._mark_activity()
        if self._avatar is not None:
            self._avatar.set_deaf(False)
        print("[DODI] NORMAL mode — talk to me. Double-tap to stop.")

    def _end_family_conversation(self) -> None:
        """Hand over what is left of a family's conversation (no-op otherwise)."""
        if self._turns is None:
            return
        turns, self._turns = self._turns, None
        turns.finish()
        self._platform.end_conversation()

    async def _enter_deaf(self) -> None:
        """NORMAL -> DEAF (also the startup state): disconnect + mic off.

        Idempotent and privacy-critical: always ends with the provider down,
        the microphone fully stopped, and the headphones shown.
        """
        if self._provider is not None:
            provider, self._provider = self._provider, None
            try:
                await provider.stop_session()
            except Exception as e:
                logger.warning(f"Error stopping provider: {e}")
        self._end_family_conversation()

        if self._audio_input is not None:
            # stop() joins the capture thread + tears down PyAudio; run it off
            # the event loop so it can't stall the receive task / playback.
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self._audio_input.stop)
            except Exception as e:
                logger.warning(f"Error stopping microphone: {e}")

        self._timer.clear()
        self._mode = Mode.DEAF
        if self._avatar is not None:
            self._avatar.set_deaf(True)
        logger.info("DEAF mode (microphone off)")

    # ----------------------------------------------------------- control loop

    async def _pump_once(self, loop) -> None:
        """One full-duplex step in NORMAL mode: feed mic -> provider."""
        provider = self._provider
        if provider is None:
            return

        # The AI actively speaking keeps the session alive (don't time out in
        # the middle of a response).
        if provider.is_speaking:
            self._mark_activity()

        # Read one mic chunk without blocking the event loop (so the receive
        # task and audio playback keep running).
        chunk = await loop.run_in_executor(None, self._audio_input.read, 0.05)
        if chunk and not provider.is_speaking:
            # Echo guard: don't feed the speaker's output back in while the AI
            # is talking (provider tracks is_speaking + a short cooldown).
            # Note: we deliberately do NOT reset the timeout on raw mic level —
            # ambient noise would keep it alive forever. The timeout resets on
            # real conversation turns (user/AI transcripts, turn-complete).
            await provider.send_audio(chunk)

        await asyncio.sleep(0.01)

    def _handle_settings_backlight(self, opened: bool) -> None:
        """Light the screen fully while settings is open; restore on close.

        Lets the settings overlay be readable even if night mode dimmed the
        backlight. On close, hands brightness back to a ringing alarm or the
        night-mode display.
        """
        try:
            if opened:
                set_power(True)
                set_brightness(100)
            elif self._alarm is not None and self._alarm.is_ringing():
                return  # the alarm owns the display/brightness
            elif self._night_mode is not None and self._night_mode.is_active():
                self._night_mode.reapply_display()
        except Exception as e:
            logger.warning(f"Settings backlight error: {e}")

    def _tick_display_power(self) -> None:
        """Idle display-off: park the screen after no interaction, wake on touch.

        Runs every control-loop iteration (including while night/alarm preempt the
        loop). Voice activity resets the countdown via :meth:`_mark_activity`; a
        parked screen is woken only by a touch (audio is never touched here).
        """
        av = self._avatar
        if av is None:
            return
        now = time.monotonic()

        # A screen tap is interaction — and the only thing that wakes a park.
        touched = av.interaction_event.is_set()
        if touched:
            av.interaction_event.clear()
            self._last_interaction = now

        alarm_ringing = self._alarm is not None and self._alarm.is_ringing()
        settings_open = av.settings_active
        in_call = self._calls.is_active
        night = self._night_mode is not None and self._night_mode.is_active()
        context = ("alarm" if alarm_ringing else
                   "call" if in_call else
                   "settings" if settings_open else
                   "night" if night else "day")

        # Ownership handoff (night ends, alarm starts, …): un-park if needed and
        # restart the countdown fresh for the new context.
        if context != self._display_context:
            self._display_context = context
            self._last_interaction = now
            if self._display_off:
                self._wake_display(night)

        # The alarm, a call and the settings overlay own the screen outright;
        # never park beneath them (they manage their own mode/brightness).
        if alarm_ringing or in_call or settings_open:
            self._last_interaction = now
            return

        timeout = self._turn_off_night if night else self._turn_off_day

        if self._display_off:
            if touched:  # touch-only wake
                self._wake_display(night)
            return

        if timeout is None:  # disabled in this context
            return

        if now - self._last_interaction >= timeout:
            self._sleep_display(night)

    def _sleep_display(self, night: bool) -> None:
        """Park the screen: backlight off + rendering stopped (mode untouched)."""
        try:
            set_power(False)
        except Exception as e:
            logger.warning(f"Display park error: {e}")
        if self._avatar is not None:
            self._avatar.pause_render()
        self._display_off = True
        logger.info("Display idle — parked (render off, backlight off)")

    def _wake_display(self, night: bool) -> None:
        """Wake a parked screen, resuming where it left off."""
        self._display_off = False
        if self._avatar is not None:
            self._avatar.resume_render()
        try:
            if night and self._night_mode is not None:
                self._night_mode.reapply_display()  # CLOCK + night brightness
            else:
                set_power(True)
                set_brightness(100)
        except Exception as e:
            logger.warning(f"Display wake error: {e}")
        self._last_interaction = time.monotonic()
        logger.info("Display woken")

    def _is_preempted(self) -> bool:
        """True when night mode, a ringing alarm, or settings owns the device."""
        if self._night_mode is not None and self._night_mode.is_active():
            return True
        if self._alarm is not None and self._alarm.is_ringing():
            return True
        if self._avatar is not None and self._avatar.settings_active:
            return True
        return False

    def _request_stop(self) -> None:
        """Signal handler: stop gracefully; a second signal exits hard."""
        if not self.running:
            print("\nForce exit.", flush=True)
            os._exit(130)
        print("\nShutting down... (press Ctrl+C again to force)", flush=True)
        self.running = False

    async def _run_async(self) -> None:
        """The single long-lived control loop hosting the live session."""
        self.running = True
        loop = asyncio.get_running_loop()

        # Graceful Ctrl-C / SIGTERM: flip the loop to exit and return to DEAF
        # (cleanly closing the audio stream). A second signal forces a hard exit
        # if cleanup ever wedges, so the process is always killable.
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._request_stop)
            except (NotImplementedError, RuntimeError):
                pass  # signal handlers not available on this platform

        # Start DEAF (microphone off, headphones on).
        await self._enter_deaf()

        settings_was_open = False
        try:
            while self.running:
                # Idle display-off / wake-on-touch (runs in every context,
                # including while night mode / an alarm preempt the loop below).
                self._tick_display_power()

                # Keep a fresh forecast ready for the AI system prompt + info screen.
                self._maybe_refresh_weather()

                # Manage the backlight around the settings overlay (so it's
                # readable even when night mode has dimmed the screen).
                settings_open = self._avatar is not None and self._avatar.settings_active
                if settings_open != settings_was_open:
                    self._handle_settings_backlight(settings_open)
                    settings_was_open = settings_open

                # A call with another device: the manager rings, opens and closes
                # it (and ends it when night mode or an alarm starts). While one
                # is active the device belongs to it: no conversation, and a
                # double-tap means nothing.
                try:
                    await self._calls.tick()
                except Exception as e:
                    logger.error(f"Call handling failed: {e}")
                if self._calls.is_active:
                    if self._avatar is not None:
                        self._avatar.double_tap_event.clear()
                    await asyncio.sleep(0.05)
                    continue

                # Night mode, a ringing alarm, or the open settings overlay each
                # take over the device — pause the conversation loop (mic off)
                # while any of them is active.
                if self._is_preempted():
                    if self._mode == Mode.NORMAL:
                        await self._enter_deaf()
                    await asyncio.sleep(0.2)
                    continue

                # Double-tap toggles DEAF <-> NORMAL.
                if self._avatar is not None and self._avatar.double_tap_event.is_set():
                    self._avatar.double_tap_event.clear()
                    if self._mode == Mode.DEAF:
                        await self._enter_normal()
                    else:
                        await self._enter_deaf()
                    continue

                if self._mode == Mode.DEAF:
                    await asyncio.sleep(0.05)
                    continue

                # NORMAL: pump audio, then check liveness + inactivity.
                await self._pump_once(loop)

                if self._provider is None or not self._provider.is_connected:
                    logger.warning("Provider connection lost - returning to DEAF")
                    await self._enter_deaf()
                elif self._turns is not None and not self._platform.is_paired:
                    logger.info("Disconnected by a parent - returning to DEAF")
                    await self._enter_deaf()
                elif self._timer.expired():
                    logger.info("Inactivity timeout - returning to DEAF")
                    await self._enter_deaf()
        finally:
            try:
                await self._calls.stop()
            except Exception as e:
                logger.warning(f"Error ending the call during shutdown: {e}")
            try:
                await self._enter_deaf()
            except Exception as e:
                logger.warning(f"Error during shutdown: {e}")

    def run(self) -> None:
        """Synchronous entry point: start the asyncio control loop."""
        print()
        print("=" * 50)
        print("  DODI is ready (starting in DEAF mode)")
        if not self.use_streaming:
            print("  Live provider: UNAVAILABLE (streaming.enabled is off)")
        elif self._platform.is_paired:
            print("  Live provider: dodi AI (connected to a family)")
        elif self._can_use_voice_streaming():
            print(f"  Live provider: {self.streaming_provider_name}")
        else:
            print("  Live provider: none yet. Double-tap to connect DODI to the dodi app")
        print(f"  Inactivity timeout: {self.active_timeout:.0f}s")
        print("  Double-tap the screen to start/stop talking.")
        print("  Press Ctrl+C to exit")
        print("=" * 50)
        print()

        try:
            asyncio.run(self._run_async())
        except KeyboardInterrupt:
            print("\n\nShutting down...")
        finally:
            self.running = False
            # Hard guarantee the mic is off on the way out.
            if self._audio_input is not None:
                try:
                    self._audio_input.stop()
                except Exception:
                    pass


def parse_args():
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="DODI - Didactic Doing Robot Companion"
    )
    parser.add_argument(
        "--debug", "-d",
        action="store_true",
        help="Enable debug mode - show transcriptions"
    )
    return parser.parse_args()


def main() -> int:
    """Main entry point."""
    args = parse_args()

    print("=" * 50)
    print("  DODI - Didactic Doing Robot Companion")
    if args.debug:
        print("  [DEBUG MODE ENABLED]")
    print("=" * 50)
    print()

    # Load settings
    print("[1/4] Loading settings...")
    settings = load_settings()
    if not settings:
        print("  [-] Could not load settings")
        return 1
    print("  [+] Settings loaded")

    # Optional: also write logs to a file (debug.log_file). No-op when null.
    if setup_file_logging(settings) is not None:
        print(f"  [+] File logging -> {settings['debug']['log_file']}")

    # Create DODI instance
    print("[2/4] Initializing components...")
    try:
        dodi = DODI(settings, debug=args.debug)
        print("  [+] Components initialized")
    except Exception as e:
        print(f"  [-] Initialization failed: {e}")
        logger.exception("Initialization error")
        return 1

    # Link to the family in the dodi app, if a parent connected one
    dodi._platform.start()

    # Detect and start display
    print("[3/4] Checking for display...")
    if detect_screen():
        print("  [+] Round display detected - starting avatar")
        dodi._avatar = AvatarDisplay()
        dodi._avatar.bind_settings(settings, save_settings, dodi.apply_setting)
        dodi._avatar.bind_weather(dodi._weather)  # share one forecast cache
        dodi._avatar.platform = dodi._platform
        dodi._avatar.calls = dodi._calls
        dodi._avatar.start()
        dodi._avatar.set_deaf(True)  # boot showing headphones (DEAF)
    else:
        print("  [-] No display detected - running headless")

    # Night mode manager. Always constructed when the config block exists (so the
    # settings UI can enable/disable it live); start() is a no-op while disabled.
    night_cfg = settings.get("night_mode")
    if night_cfg is not None:
        dodi._night_mode = NightModeManager(night_cfg, dodi._avatar, dodi)
        dodi._night_mode.start()
        print("  [+] Night mode " + ("enabled" if night_cfg.get("enabled") else "ready (disabled)"))

    # Reconcile the Wi-Fi radio with the saved Internet setting. NetworkManager
    # persists the radio state across reboots, so honor a disabled setting on boot.
    if settings.get("internet", {}).get("disable_wifi", False):
        wifi_mod.radio_off()
        print("  [+] Wi-Fi disabled (Internet setting)")

    # Alarm engine (decoupled from night mode; reads the `alarm` config block)
    if settings.get("alarm") is not None:
        dodi._alarm = AlarmManager(
            settings, dodi._avatar, dodi, save_settings, night_mode=dodi._night_mode
        )
        dodi._alarm.start()
        print("  [+] Alarm engine enabled")

    # Run main loop
    print("[4/4] Starting DODI...")
    try:
        dodi.run()
    except Exception as e:
        print(f"Error: {e}")
        logger.exception("Runtime error")
        return 1
    finally:
        if dodi._alarm:
            dodi._alarm.stop()
        if dodi._night_mode:
            dodi._night_mode.stop()
        if dodi._avatar:
            dodi._avatar.stop()
        dodi._platform.stop()

    return 0


if __name__ == "__main__":
    sys.exit(main())

"""The control loop with a family: who is asked, and when the microphone may run."""

import asyncio
import sys
from pathlib import Path

import pytest

from conversation import Mode
from platform_client import Conversation, PlatformError, Voice


@pytest.fixture
def main(monkeypatch):
    # main.py restarts itself in the project's venv unless it already runs there.
    monkeypatch.setattr(sys, "prefix", str(Path(__file__).resolve().parent.parent / "venv"))
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    import main as module

    return module


class FakeMic:
    def __init__(self, events):
        self.events = events

    def start(self):
        self.events.append("mic on")

    def stop(self):
        self.events.append("mic off")

    def clear_queue(self):
        pass


class FakePlatform:
    def __init__(self, events, is_paired=True, has_voice=True, error=None, refusal=None):
        self.events, self.is_paired, self.error = events, is_paired, error
        voice = Voice("wss://x", "t", "m", "eve") if has_voice else None
        self.start = Conversation("You are Captain Coco.", "Greet me!", voice, refusal)
        self.said = []

    def start_conversation(self):
        self.events.append("start")
        if self.error:
            raise PlatformError(self.error)
        return self.start

    def record_turn(self, role, text, began):
        self.said.append((role, text))

    def end_conversation(self):
        self.said.append("end")


class FakeProvider:
    made = []
    fails = False

    def __init__(self, **kwargs):
        self.kwargs, self.on_fragment, self.prompt = kwargs, None, None
        self.is_connected = True
        FakeProvider.made.append(self)

    async def start_session(self, system_prompt=None, on_transcript=None, on_end=None):
        if FakeProvider.fails:
            raise OSError("no line")
        self.prompt, self.on_end = system_prompt, on_end

    async def stop_session(self):
        pass


class FakeAvatar:
    def __init__(self):
        self.opened = []

    def set_deaf(self, deaf):
        pass

    def open_system_settings_at(self, section, sub, notice=None):
        self.opened.append((section, sub, notice))


@pytest.fixture
def bot(main, monkeypatch):
    for key in ("GEMINI_API_KEY", "GROK_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    FakeProvider.made, FakeProvider.fails = [], False
    monkeypatch.setattr(main, "DodiAiProvider", FakeProvider)
    monkeypatch.setattr(main, "create_streaming_provider", lambda *a, **kw: FakeProvider(local=True))

    def make(is_enabled=True, **platform):
        events = []
        dodi = main.DODI({"streaming": {"enabled": is_enabled, "active": "gemini"}})
        dodi._platform = FakePlatform(events, **platform)
        dodi._avatar = FakeAvatar()
        dodi._audio_input = FakeMic(events)
        return dodi, events

    return make


def test_a_family_conversation_is_recorded_until_the_end(bot):
    dodi, events = bot()

    async def talk():
        await dodi._enter_normal()
        provider = FakeProvider.made[0]
        assert events == ["start", "mic on"]  # in this order
        assert provider.kwargs["token"] == "t" and provider.kwargs["greeting"] == "Greet me!"
        assert provider.prompt.startswith("You are Captain Coco.")
        provider.on_fragment("kid", "Hi")
        provider.on_fragment("dodi", "Ahoy")
        provider.on_end()
        provider.on_fragment("kid", "Bye")
        await dodi._enter_deaf()

    asyncio.run(talk())
    assert dodi._platform.said == [("kid", "Hi"), ("dodi", "Ahoy"), ("kid", "Bye"), "end"]
    assert events[-1] == "mic off" and dodi._mode == Mode.DEAF


@pytest.mark.parametrize(
    "platform, opened",
    [
        ({"is_paired": False}, [("general", "connection", None)]),
        ({"has_voice": False, "refusal": "insufficient_balance"}, [("general", "connection", "insufficient_balance")]),
        ({"error": "offline"}, [("general", "connection", "offline")]),
        ({"is_enabled": False}, []),
    ],
)
def test_without_a_conversation_the_microphone_stays_off(bot, platform, opened):
    dodi, events = bot(**platform)
    asyncio.run(dodi._enter_normal())
    assert "mic on" not in events
    assert dodi._mode == Mode.DEAF
    assert dodi._avatar.opened == opened


def test_a_line_that_does_not_open_turns_the_microphone_off_again(bot):
    dodi, events = bot()
    FakeProvider.fails = True
    asyncio.run(dodi._enter_normal())
    assert events == ["start", "mic on", "mic off"]
    assert dodi._platform.said == ["end"]


def test_an_own_key_still_works_without_a_family(bot, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-real")
    dodi, events = bot(is_paired=False)
    asyncio.run(dodi._enter_normal())
    assert events == ["mic on"]
    assert FakeProvider.made[0].kwargs == {"local": True}
    assert FakeProvider.made[0].on_fragment is None  # nothing is recorded


def test_an_own_key_steps_in_for_dodi_ai_as_the_familys_companion(bot, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-real")
    dodi, _ = bot(has_voice=False, refusal="insufficient_balance")
    asyncio.run(dodi._enter_normal())
    provider = FakeProvider.made[0]
    assert provider.kwargs == {"local": True}
    assert provider.prompt.startswith("You are Captain Coco.")
    assert provider.on_fragment is not None

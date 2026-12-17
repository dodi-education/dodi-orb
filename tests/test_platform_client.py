import json
import logging
from datetime import date, datetime, timezone

import httpx
import pytest

from fake_platform import FakePlatform, wait_for
from platform_client import Kid, PlatformClient, PlatformError, State, Voice
from platform_client import encryption as enc
from platform_client.memory import parse_answer
from platform_client.storage import Storage

NOW = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
TODAY = date.today().isoformat()


class Bot:
    """A bot with its disk; ``restart`` switches it off and on."""

    def __init__(self, platform, directory):
        self.platform, self.directory, self.client = platform, directory, None
        self.restart()

    def restart(self):
        if self.client:
            self.client.stop()
        self.client = PlatformClient(
            Storage(self.directory), self.platform.http(), poll_seconds=0.01, retry_seconds=0.02
        )
        self.client.start()
        return self.client

    def pair(self):
        self.client.pair(self.platform.create_code())
        assert self.platform.answer_device() == "connected"
        wait_for(lambda: self.client.state.kids)
        return self.client

    def on_disk(self):
        return "\n".join(p.read_text() for p in self.directory.glob("*.json"))


@pytest.fixture
def platform():
    return FakePlatform()


@pytest.fixture
def bot(platform, tmp_path):
    made = Bot(platform, tmp_path / "data")
    yield made
    made.client.stop()
    platform.hang_up()


# ------------------------------------------------------------------- pairing


def test_redeems_the_code_waits_for_the_app_and_knows_the_kid(bot, platform):
    bot.client.pair(platform.create_code().lower().replace("-", " "))
    assert bot.client.state.status == "pairing"
    with pytest.raises(PlatformError, match="already_paired"):
        bot.client.pair("KPHX-4821-ABCD")
    platform.answer_device()
    wait_for(lambda: bot.client.state.kids)
    assert bot.client.state == State("paired", None, (Kid(platform.mia, "Mia"),), platform.mia)
    assert bot.directory.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in bot.directory.glob("*.json"))
    assert enc.to_base64url(platform.family_key) not in bot.on_disk()


def test_goes_on_after_a_restart_before_and_after_the_app_answered(bot, platform):
    bot.client.pair(platform.create_code())
    assert bot.restart().state.status == "pairing"
    platform.answer_device()
    wait_for(lambda: bot.client.state.status == "paired")
    bot.restart()
    wait_for(lambda: bot.client.state.kids)


def test_says_what_is_wrong_with_a_code(bot, platform):
    def error(code):
        bot.client.pair(code)
        return bot.client.state

    assert error("KPHX-4821") == State(error="invalid_code")
    assert error("KPHX-4821-ABCD") == State(error="unknown_code")
    platform.create_code()
    bot.client.pair("KPHX-4821-ABCE")  # a typing mistake in the secret half
    assert platform.answer_device() == "cancelled"
    wait_for(lambda: bot.client.state.error == "cancelled")
    assert error("KPHX-4821-ABCD").error == "code_used"
    platform.is_online = False
    assert error("KPHX-4821-ABCD") == State(error="offline")


def test_takes_no_key_the_family_did_not_vouch_for(bot, platform):
    platform.tamper = lambda delivery: delivery.update(proof=enc.to_base64url(b"\0" * 32))
    bot.client.pair(platform.create_code())
    platform.answer_device()
    wait_for(lambda: bot.client.state.error == "not_trusted")
    assert "delivery" not in bot.on_disk()


# ------------------------------------------------------------- conversations


def test_starts_with_everything_needed_and_greets(bot, platform):
    client = bot.pair()
    start = client.start_conversation()
    assert start.instructions == "Be a pirate.\nMemory: Loves mangos\nChild: Mia"
    assert start.voice == Voice("wss://api.x.ai/v1/realtime", "eph-1", "grok-voice", "eve")
    assert start.refusal is None
    assert [start.greeting, client.start_conversation().greeting] == ["Greet me!", "Say hi."]


def test_wishes_a_happy_birthday_once(bot, platform):
    platform.birthdate = f"2019{TODAY[4:]}"
    client = bot.pair()
    assert [client.start_conversation().greeting for _ in range(2)] == ["Happy birthday!", "Say hi."]


def test_without_credit_says_why(bot, platform):
    client = bot.pair()
    platform.has_credit = False
    start = client.start_conversation()
    assert (start.voice, start.refusal) == (None, "insufficient_balance")
    assert "pirate" in start.instructions


def test_adds_to_a_day_another_device_began(bot, platform):
    platform.add_day(TODAY, ("kid", "Hi"))
    client = bot.pair()
    client.start_conversation()
    client.record_turn("dodi", "Ahoy 🌈", NOW)  # an emoji that arrived in two halves
    wait_for(lambda: platform.said() == ["Hi", "Ahoy 🌈"])
    client.end_conversation()
    wait_for(lambda: "Ahoy" not in bot.on_disk())


def test_two_devices_at_the_same_time_lose_nothing(bot, platform):
    client = bot.pair()
    client.start_conversation()
    client.record_turn("kid", "One", NOW)
    wait_for(lambda: platform.said() == ["One"])
    row = platform.days[0]
    other = {"id": "o", "role": "kid", "text": "From the app", "occurred_at": "2026-01-01T06:00:00.000Z"}
    entries = [other, *platform.vault.open_json(row["content_enc"])["entries"]]
    row.update(version=9, content_enc=platform.vault.seal_json_for(platform.mia, {"v": 1, "entries": entries}))
    client.record_turn("kid", "Two", NOW)
    wait_for(lambda: platform.said() == ["From the app", "One", "Two"])


def test_keeps_turns_while_offline_and_saves_them_after_a_restart(bot, platform):
    client = bot.pair()
    client.start_conversation()
    platform.is_online = False
    client.record_turn("kid", "Are you there?", NOW)
    client.end_conversation()
    wait_for(lambda: "Are you there?" in bot.on_disk())
    platform.hang_up()
    platform.is_online = True
    bot.restart()  # nobody has to start talking again
    wait_for(lambda: platform.said() == ["Are you there?"])


def test_switching_off_saves_the_last_words(bot, platform):
    client = bot.pair()
    client.start_conversation()
    client.record_turn("kid", "Bye", NOW)
    client.end_conversation()
    client.stop()
    assert platform.said() == ["Bye"]


def test_goes_on_under_the_kids_new_key(bot, platform):
    client = bot.pair()
    client.start_conversation()
    client.record_turn("kid", "Before", NOW)
    wait_for(lambda: platform.said() == ["Before"])
    platform.new_key(platform.mia)
    client.record_turn("kid", "After", NOW)
    wait_for(lambda: platform.said() == ["Before", "After"])


def test_uses_a_parents_change_at_once(bot, platform):
    client = bot.pair()
    client.start_conversation()
    context = "GET /api/authorized-clients/self/context"
    before = platform.count(context)
    client.start_conversation()
    assert platform.count(context) == before  # nothing changed: no need to ask
    platform.memory = "Loves dinosaurs"
    platform.announce("context_changed")
    wait_for(lambda: "dinosaurs" in client.start_conversation().instructions)


def test_says_so_without_a_network(bot, platform):
    client = bot.pair()
    platform.is_online = False
    with pytest.raises(PlatformError, match="offline"):
        client.start_conversation()


def test_offers_the_kids_a_parent_allows(bot, platform):
    client = bot.pair()
    with pytest.raises(PlatformError, match="unknown_kid"):
        client.select_kid(platform.ben)
    platform.allowed = [platform.mia, platform.ben]
    platform.announce("context_changed")
    wait_for(lambda: len(client.state.kids) == 2)
    client.select_kid(platform.ben)
    assert "Ben" in client.start_conversation().instructions
    platform.allowed = [platform.mia]
    platform.announce("context_changed")
    wait_for(lambda: client.state.active_kid_id == platform.mia)


# -------------------------------------------------------------------- memory


def answer(**changes):
    return json.dumps({"creates": [], "reinforces": [], "discards": [], "dossier": "New", **changes})


def test_works_finished_days_into_the_memory(bot, platform):
    old, turns = platform.add_day("2026-01-01", ("kid", "I like steam trains"), ("dodi", "Choo"))
    platform.add_day(TODAY, ("kid", "Not yet"))
    known = "44444444-4444-4444-8444-444444444444"
    platform.memories = [{
        "id": known, "category": None, "sources": [],
        "content_enc": platform.vault.seal_for(platform.mia, "Likes trains"),
    }]
    turn = turns[0]["id"]
    platform.answers = ["```json\n" + answer(
        creates=[
            {"content": "Loves steam trains", "category": "interests", "transcript_entry_ids": [turn, "made-up"]},
            {"content": "Invented", "category": "other", "transcript_entry_ids": ["made-up"]},
        ],
        reinforces=[{"memory_id": known, "transcript_entry_ids": [turn]}],
        discards=[{"memory_id": "made-up", "transcript_entry_id": turn}],
        dossier="## Interests\n- Loves steam trains a lot",
    ) + "\n```"]
    bot.pair()
    wait_for(lambda: platform.syncs)
    [question] = platform.questions
    assert question["model"] == "thinker"
    assert question["messages"][0]["content"].startswith("Keep the memory. Be a pirate.")
    asked = question["messages"][1]["content"]
    assert "I like steam trains" in asked and "Likes trains" in asked and "Not yet" not in asked

    [sync] = platform.syncs
    assert sync["processedTranscripts"] == [{"id": old["id"], "version": 4}]
    assert sync["expectedMemoryVersion"] == 1
    [created] = sync["creates"]
    [source] = created["sources"]
    assert platform.vault.open(created["content_enc"]) == "Loves steam trains" and "content" not in created
    assert source["transcript_entry_id"] == turn
    assert sync["reinforces"] == [
        {"memoryId": known, "sources": [{"transcript_entry_id": turn, "relation": "supports"}]}
    ]
    assert sync["discards"] == []
    dossier = platform.vault.open(sync["memoryDossierEnc"])
    assert dossier == f"## Interests\n- Loves steam trains a lot [source:{source['id']}]"


def test_reads_only_real_updates():
    dossier = "Wrote ```print(1)``` today"
    assert parse_answer(json.dumps({"dossier": dossier}))["dossier"] == dossier
    assert parse_answer('```json\n{"dossier": "x"}\n```')["dossier"] == "x"
    for text in ("Sorry, no.", '{"dossier": "cut o', "## About", "", "[]", "null", "{}", '{"error": "x"}'):
        assert parse_answer(text) is None


def test_a_day_with_only_a_greeting_needs_no_model(bot, platform):
    row, _ = platform.add_day("2026-01-01", ("dodi", "Hello?"))
    bot.pair()
    wait_for(lambda: platform.syncs)
    assert platform.syncs == [{"processedTranscripts": [{"id": row["id"], "version": 4}]}]
    assert platform.questions == []


def test_a_refusal_never_becomes_the_memory(bot, platform):
    platform.add_day("2026-01-01", ("kid", "Hi"))
    platform.answers = ["I'm sorry, I can't help with that.", '{"dossier": "cut off in the mid']
    client = bot.pair()
    wait_for(lambda: len(platform.questions) == 2)
    # A new connection on the same day must not pay for it again; the next talk may.
    platform.hang_up()
    wait_for(lambda: platform.count("GET /api/authorized-clients/self/events") >= 2 and client._link.family.is_live)
    client._memories.wait(5)
    assert len(platform.questions) == 2 and platform.syncs == []
    platform.answers = [400, answer()]  # this model knows no JSON mode
    client.start_conversation()
    client.end_conversation()
    wait_for(lambda: platform.syncs)
    assert "response_format" not in platform.questions[-1]


def test_starts_over_when_a_parent_changed_the_memory_meanwhile(bot, platform):
    platform.add_day("2026-01-01", ("kid", "Hi"))

    original = platform._signed_in

    def change_once(name, request, body):
        if name.endswith("/memory-sync") and platform.memory_version == 1:
            platform.memory, platform.memory_version = "Written by a parent", 2
        return original(name, request, body)

    platform._signed_in = change_once
    platform.answers = [answer(dossier="Old base"), answer(dossier="New base")]
    bot.pair()
    wait_for(lambda: platform.syncs)
    assert "Written by a parent" in platform.questions[1]["messages"][1]["content"]
    [sync] = platform.syncs
    assert sync["expectedMemoryVersion"] == 2
    assert platform.vault.open(sync["memoryDossierEnc"]) == "New base"


# ------------------------------------------------------------- being removed


def assert_erased(bot):
    assert bot.client.state == State()
    assert list(bot.directory.iterdir()) == []


def test_forgets_the_family_when_removed(bot, platform):
    client = bot.pair()
    client.start_conversation()
    platform.is_removed = True
    platform.announce("unpaired")
    wait_for(lambda: not client.is_paired)
    client.record_turn("kid", "Too late", NOW)
    client.end_conversation()
    client._turns.wait(5)
    client._saves.wait(5)
    assert_erased(bot)


def test_does_not_believe_the_channel_alone(bot, platform):
    client = bot.pair()
    signed_in = platform.count("POST /api/authorized-clients/token")
    platform.announce("unpaired")
    wait_for(lambda: platform.count("POST /api/authorized-clients/token") > signed_in)
    assert client.is_paired


def test_notices_after_being_switched_off(bot, platform):
    bot.pair()
    bot.client.stop()
    platform.hang_up()
    platform.is_removed = True
    bot.restart()
    wait_for(lambda: not bot.client.is_paired)
    assert_erased(bot)


@pytest.mark.parametrize("broken", [
    lambda: httpx.Response(401, json={"error": "Unauthorized"}),
    lambda: httpx.Response(401, text="<html>"),
    lambda: httpx.Response(404, json={"error": "Unknown or inactive client"}),
    lambda: httpx.Response(502, text="<html>"),
])
def test_never_forgets_the_family_because_of_anything_else(bot, platform, broken):
    bot.pair()
    platform.always = broken
    platform.hang_up()
    client = bot.restart()
    with pytest.raises(PlatformError, match="offline"):
        client.start_conversation()
    assert client.is_paired
    assert (bot.directory / "platform.json").exists()


def test_disconnects_itself_but_only_when_the_platform_heard_it(bot, platform):
    client = bot.pair()
    platform.is_online = False
    with pytest.raises(PlatformError, match="offline"):
        client.unpair()
    assert client.is_paired
    platform.is_online = True
    client.unpair()
    assert_erased(bot)
    platform.is_removed = False
    bot.pair()  # and can be added again


def test_logs_nothing_about_the_family(bot, platform, caplog):
    caplog.set_level(logging.INFO)
    client = bot.pair()
    client.start_conversation()
    client.record_turn("kid", "A secret", NOW)
    wait_for(lambda: platform.said())
    client.unpair()
    assert "unpaired" in caplog.text
    for secret in ("Mia", "mangos", "A secret", "eph-1", platform.mia, platform.account_id):
        assert secret not in caplog.text

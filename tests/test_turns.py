from datetime import datetime, timedelta, timezone

from conversation.turns import TurnRecorder


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


def recorder():
    turns = []
    return TurnRecorder(lambda *t: turns.append(t), Clock()), turns


def test_fragments_become_turns():
    rec, turns = recorder()
    for role, text in [("kid", "Why is "), ("kid", "the sky blue?"), ("dodi", "Good "), ("dodi", "question!")]:
        rec.add(role, text)
    assert turns == []
    rec.finish()
    assert turns == [
        ("kid", "Why is the sky blue?", "2026-12-17T08:00:01.000Z"),
        ("dodi", "Good question!", "2026-12-17T08:00:02.000Z"),
    ]


def test_the_kids_words_come_first_even_when_their_text_is_late():
    rec, turns = recorder()
    rec.add("dodi", "Hello")
    rec.add("kid", "Hi dodi")
    rec.add("dodi", " Mia")
    rec.finish()
    assert [t[:2] for t in turns] == [("kid", "Hi dodi"), ("dodi", "Hello Mia")]
    assert turns[0][2] < turns[1][2]


def test_nothing_said_is_no_turn():
    rec, turns = recorder()
    rec.add("dodi", "  ")
    rec.finish()
    rec.finish()
    assert turns == []

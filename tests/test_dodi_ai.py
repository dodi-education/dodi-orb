import asyncio
import base64
import json

from streaming.dodi_ai import DodiAiProvider


class FakeSocket:
    def __init__(self, messages=()):
        self.sent = []
        self._messages = list(messages)

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return json.dumps(self._messages.pop(0))


def play(messages, greeting="Greet me!"):
    """Run a session over canned messages; returns (provider, socket, fragments, turn ends)."""
    provider = DodiAiProvider("tok", "wss://x", "grok-voice", "eve", greeting, input_sample_rate=16000)
    fragments, ends = [], []
    provider.on_fragment = lambda role, text: fragments.append((role, text))
    provider._end_callback = lambda: ends.append(True)
    provider._instructions = "Be kind."
    provider._ws = FakeSocket(messages)
    provider._connected = True
    socket = provider._ws
    asyncio.run(provider._receive_loop())
    return provider, socket, fragments, ends


def test_configures_the_session_then_greets_once():
    _, socket, _, _ = play([{"type": "session.created"}, {"type": "session.updated"}, {"type": "session.updated"}])
    update, greeting, respond = socket.sent
    assert update["type"] == "session.update"
    assert update["session"]["instructions"] == "Be kind."
    assert update["session"]["voice"] == "eve"
    assert update["session"]["audio"]["input"]["format"] == {"type": "audio/pcm", "rate": 16000}
    assert greeting["item"]["content"] == [{"type": "input_text", "text": "Greet me!"}]
    assert respond == {"type": "response.create"}


def test_hands_on_both_sides_and_the_end_of_a_turn():
    item = {"type": "conversation.item.input_audio_transcription.updated", "item_id": "1"}
    audio = base64.b64encode(b"\x00\x00").decode()
    provider, _, fragments, ends = play([
        {**item, "transcript": "Why is"},
        {**item, "transcript": "Why is the sky"},
        {"type": "response.output_audio.delta", "delta": audio},
        {**item, "type": item["type"].replace("updated", "completed"), "transcript": "Why is the sky blue?"},
        {"type": "response.output_audio_transcript.delta", "delta": "Good question!"},
        {"type": "response.done"},
    ])
    assert "".join(t for r, t in fragments if r == "kid") == "Why is the sky blue?"
    assert "".join(t for r, t in fragments if r == "dodi") == "Good question!"
    assert ends == [True]


def test_transcripts_sent_piece_by_piece_are_joined():
    item = {"type": "conversation.item.input_audio_transcription.delta", "item_id": "1"}
    done = {"type": "conversation.item.input_audio_transcription.completed", "item_id": "1"}
    _, _, fragments, _ = play([{**item, "delta": "I like "}, {**item, "delta": "trains"}, {**done, "transcript": "I like trains."}])
    assert "".join(t for _, t in fragments) == "I like trains."


def test_a_session_that_ended_is_not_connected():
    provider, _, _, _ = play([])
    assert provider.is_connected is False

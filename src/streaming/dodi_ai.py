"""dodi AI voice session: xAI realtime with the hub's short-lived token.

A paired dodi-bot holds no API key. The hub (src/hub) fetches a token that opens
one session; the sound then goes to xAI directly. The message names are those of
xAI's current protocol, the same the dodi apps use.
"""

import json
import logging
from typing import Optional
from urllib.parse import quote

try:
    import websockets
except ImportError:
    websockets = None

from .openai_realtime import OpenAIRealtimeProvider

logger = logging.getLogger(__name__)

_TOKEN_PREFIX = "xai-client-secret."

# Today's message names -> the ones OpenAIRealtimeProvider handles.
_ALIASES = {
    "response.output_audio.delta": "response.audio.delta",
    "response.output_audio_transcript.delta": "response.audio_transcript.delta",
}


class DodiAiProvider(OpenAIRealtimeProvider):
    """One conversation on dodi AI."""

    def __init__(
        self,
        token: str,
        url: str,
        model: str,
        voice: str,
        greeting: str = "",
        input_sample_rate: int = 16000,
        volume: int = 100,
    ):
        # The microphone's rate goes to xAI as it is, so nothing is resampled here.
        super().__init__(
            api_key=token,
            model=model,
            voice=voice,
            sample_rate=24000,
            base_url=url,
            input_sample_rate=24000,
            volume=volume,
        )
        self._mic_rate = input_sample_rate
        self._greeting = greeting
        self._instructions = ""
        self._kid_items: dict[str, str] = {}  # item id -> transcript so far

    async def connect(self, system_prompt: Optional[str] = None) -> None:
        if websockets is None:
            raise ImportError("websockets package required")
        self._instructions = system_prompt or ""
        token = self.api_key
        if not token.startswith(_TOKEN_PREFIX):
            token = _TOKEN_PREFIX + token
        self._ws = await websockets.connect(
            f"{self.base_url}?model={quote(self.model)}",
            subprotocols=[token],
            open_timeout=10,
        )
        self._connected = True
        logger.info("Connected to dodi AI")

    async def _configure_session(self, system_prompt: Optional[str] = None) -> None:
        await self._ws.send(json.dumps({
            "type": "session.update",
            "session": {
                "instructions": system_prompt or "",
                "voice": self.voice,
                "turn_detection": {"type": "server_vad"},
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": self._mic_rate},
                        "transcription": {},
                    },
                    "output": {"format": {"type": "audio/pcm", "rate": self.sample_rate}},
                },
            },
        }))

    async def _receive_loop(self) -> None:
        try:
            await super()._receive_loop()
        finally:
            # Whoever ended it: the control loop goes back to DEAF (mic off).
            self._connected = False

    async def _handle_message(self, msg: dict) -> None:
        msg_type = msg.get("type", "")
        if msg_type == "session.created":
            await self._configure_session(self._instructions)
            return
        if msg_type == "session.updated":
            greeting, self._greeting = self._greeting, ""
            if greeting:
                await self.send_text_prompt(greeting)
            return
        if msg_type.startswith("conversation.item.input_audio_transcription."):
            if msg_type.endswith((".updated", ".delta", ".completed")):
                self._on_kid_transcript(msg)
                return
        if msg_type in _ALIASES:
            msg = {**msg, "type": _ALIASES[msg_type]}
        await super()._handle_message(msg)

    def _on_kid_transcript(self, msg: dict) -> None:
        """Pass on only what is new: an update may repeat the text so far."""
        item = str(msg.get("item_id", ""))
        known = self._kid_items.get(item, "")
        full = msg.get("transcript")
        if isinstance(full, str) and full.startswith(known):
            new, known = full[len(known):], full
        elif isinstance(full, str) and known and msg["type"].endswith(".completed"):
            new = ""  # a corrected wording of what was passed on already
        else:
            new = full if isinstance(full, str) else msg.get("delta") or ""
            known += new
        self._kid_items[item] = known
        if new:
            self._emit_fragment("kid", new)
            if self._transcript_callback:
                self._transcript_callback(new)

    async def send_text_prompt(self, text: str) -> None:
        # Not through the base class: it logs the beginning of the text.
        if not self._connected or not self._ws:
            return
        await self._ws.send(json.dumps({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
        }))
        await self._ws.send(json.dumps({"type": "response.create"}))

    def get_provider_name(self) -> str:
        return "dodi AI"

"""The audio of one call: a room on the rtc server, the microphone and the speaker.

The only module that knows the rtc library is LiveKit. It is imported when the
first call starts, so a device without it still runs everything else.

Every audio frame is encrypted here with the call's key before it leaves, and
only a peer holding the same key can decode it. The rtc server relays the frames
and can read none of them. A peer that does not encrypt is never played.

The microphone and the speaker are opened through the library's own devices,
which run echo cancellation between the two: what the speaker plays is taken
out of what the microphone hears. Both are found by name, never by card number.
"""

import asyncio
import logging
from typing import Any, Optional

from audio import cpu_governor
from audio.speaker_mute import SpeakerMute

logger = logging.getLogger("DODI.calls")

# The library's audio processing works on 10 ms frames at this rate.
SAMPLE_RATE = 48000
# Unmute once the output stream runs, so the amp's switch-on pop stays unheard.
_UNMUTE_AFTER_SECONDS = 0.3


def find_device(name: Optional[str], kind: str) -> Optional[int]:
    """The index sounddevice has *right now* for the device called ``name``.

    ``kind`` is ``input`` or ``output``. ``None`` (no name, or no such device)
    means the system default. Card numbers change between boots, names do not.
    """
    if not name:
        return None
    import sounddevice as sd

    channels = f"max_{kind}_channels"
    for index, device in enumerate(sd.query_devices()):
        if name.lower() in str(device.get("name", "")).lower() and device.get(channels, 0) > 0:
            return index
    logger.warning("No %s device called %r, using the default", kind, name)
    return None


class LiveKitRoom:
    """One call's room. Implements :class:`calls.manager.CallRoom`.

    The shared key is the call key's base64url text as bytes, with the library's
    default key derivation (PBKDF2) and salt: the dodi app hands the same text to
    its rtc library, which derives the frame key the same way.
    """

    def __init__(
        self,
        input_device: Optional[str] = None,
        output_device: Optional[str] = None,
        hw_mute: bool = True,
        echo_cancellation: bool = True,
    ):
        self._input_device = input_device
        self._output_device = output_device
        # Only scripts/call_spike.py switches this off, to hear the difference.
        self._echo_cancellation = echo_cancellation
        self._mute = SpeakerMute(enabled=hw_mute)
        self._room: Any = None
        self._microphone: Any = None
        self._player: Any = None
        self._tasks: set = set()
        self._has_governor = False
        self._has_peer_left = False
        self._is_closed = False

    @property
    def is_connected(self) -> bool:
        return self._room is not None and self._room.isconnected()

    @property
    def has_peer_left(self) -> bool:
        return self._has_peer_left

    async def connect(self, url: str, token: str, key: str) -> None:
        """Join the room and open the microphone. Raises if either fails; nothing stays open then."""
        from livekit import rtc

        try:
            room = self._room = rtc.Room()
            room.on("participant_disconnected", self._on_peer_left)
            room.on("disconnected", self._on_peer_left)
            room.on("track_subscribed", self._on_track)
            encryption = rtc.E2EEOptions(
                key_provider_options=rtc.KeyProviderOptions(shared_key=key.encode("utf-8")),
            )
            await room.connect(url, token, rtc.RoomOptions(auto_subscribe=True, encryption=encryption))
            if not room.e2ee_manager.enabled:
                # Never talk into a room that would carry the audio unencrypted.
                raise RuntimeError("The call's room is not encrypted")

            cpu_governor.acquire()
            self._has_governor = True
            devices = rtc.MediaDevices(input_sample_rate=SAMPLE_RATE, output_sample_rate=SAMPLE_RATE)
            self._mute.mute()  # the streams open into a muted amp
            self._microphone = devices.open_input(
                enable_aec=self._echo_cancellation,
                noise_suppression=True,
                high_pass_filter=True,
                auto_gain_control=True,
                input_device=find_device(self._input_device, "input"),
                # Two seconds of frames: a short stall of the loop drops nothing.
                queue_capacity=200,
            )
            # Opened after the input: the player then feeds what it plays to the echo canceller.
            self._player = devices.open_output(output_device=find_device(self._output_device, "output"))
            await self._player.start()

            track = rtc.LocalAudioTrack.create_audio_track("microphone", self._microphone.source)
            options = rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
            await room.local_participant.publish_track(track, options)

            for participant in room.remote_participants.values():
                for publication in participant.track_publications.values():
                    if publication.track is not None:
                        self._on_track(publication.track, publication, participant)
            self._later(self._unmute())
        except BaseException:
            await self.close()
            raise

    async def _unmute(self) -> None:
        await asyncio.sleep(_UNMUTE_AFTER_SECONDS)
        if not self._is_closed:
            self._mute.unmute()

    def _later(self, work) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_peer_left(self, *_: Any) -> None:
        self._has_peer_left = True

    def _on_track(self, track: Any, publication: Any, participant: Any) -> None:
        from livekit import rtc

        if track.kind != rtc.TrackKind.KIND_AUDIO or self._player is None:
            return
        if publication.encryption_type == rtc.EncryptionType.NONE:
            logger.warning("the other side does not encrypt: not played")
            return
        self._later(self._play(track))

    async def _play(self, track: Any) -> None:
        try:
            await self._player.add_track(track)
        except Exception as error:
            logger.warning("the other side can't be played: %s", type(error).__name__)

    async def close(self) -> None:
        """Microphone off, speaker muted, room left. Safe to call twice."""
        self._is_closed = True
        self._mute.mute()
        for task in list(self._tasks):
            task.cancel()
        microphone, self._microphone = self._microphone, None
        player, self._player = self._player, None
        room, self._room = self._room, None
        for part in (microphone, player):
            if part is not None:
                try:
                    await part.aclose()
                except Exception as error:
                    logger.warning("closing the call's audio failed: %s", type(error).__name__)
        if room is not None:
            try:
                await room.disconnect()
            except Exception as error:
                logger.warning("leaving the call's room failed: %s", type(error).__name__)
        if self._has_governor:
            self._has_governor = False
            cpu_governor.release()

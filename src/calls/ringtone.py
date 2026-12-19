"""The ring of an incoming call: one sound file, looped until somebody answers."""

import logging
from pathlib import Path
from typing import Callable, Optional

from alarm.audio_loader import load_audio

logger = logging.getLogger("DODI.calls")

RING_FILE = Path(__file__).resolve().parent.parent.parent / "assets" / "audio" / "dodi-ring.mp3"


class Ringtone:
    """Plays through the speaker the alarm uses, at the ring's own volume.

    ``audio_output`` gives the shared :class:`audio.AudioOutput` (made when first
    needed); ``volume`` the current ring volume in percent.
    """

    def __init__(self, audio_output: Callable, volume: Callable[[], int], path: Path = RING_FILE):
        self._audio_output = audio_output
        self._volume = volume
        self._path = path
        self._loaded: Optional[tuple] = None
        self._playing = None  # the output that rings right now
        self._volume_before: Optional[int] = None

    def start(self) -> None:
        self.stop()
        try:
            if self._loaded is None:
                self._loaded = load_audio(self._path)  # decoded once, then kept
            if self._loaded is None:
                return  # no file or no decoder: the screen still shows the call
            samples, sample_rate = self._loaded
            output = self._audio_output()
            self._volume_before = output.volume
            output.volume = self._volume()
            output.play_async(samples, sample_rate=sample_rate, loop=True)
            self._playing = output
        except Exception as error:
            logger.warning("the ring can't be played: %s", error)

    def stop(self) -> None:
        output, self._playing = self._playing, None
        if output is not None:
            try:
                output.interrupt()
                if self._volume_before is not None:
                    output.volume = self._volume_before
            except Exception as error:
                logger.warning("stopping the ring failed: %s", error)

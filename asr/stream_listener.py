"""Find utterances in audio that another owner supplies.

This is for a microphone that must stay apart from this computer's voice
features. The shared ``MicInputService`` also feeds wake words and Main Chat,
so audio from a remote client must never be published there. Endpointing is the
same code with the same settings, except for a longer pause before a turn ends.
"""

from __future__ import annotations

import threading

import numpy as np

from asr import manager
from asr.mic_input_service import MicInputService

# Speech has pauses. The desktop defaults (350 and 450 ms) end a turn at a comma;
# on an RTX 3080, 800 ms kept such sentences whole and answered about 0.3 s later.
_MIN_END_SILENCE_MS = 800


def _capture_settings() -> dict:
    settings = manager.capture_settings()
    for name in ("min_silence_ms", "energy_end_ms"):
        settings[name] = max(settings[name], _MIN_END_SILENCE_MS)
    return settings


class _SuppliedInput(MicInputService):
    """A private input service that cannot be started again once ended."""

    def __init__(self, stream) -> None:
        super().__init__()
        self._ended = False
        self._lifecycle = threading.Lock()
        self.use_capture(stream)

    def start(self, *args, **kwargs) -> None:
        # Starting clears the stop request, so a late start must not undo end().
        with self._lifecycle:
            if not self._ended:
                super().start(*args, **kwargs)

    def end(self) -> None:
        with self._lifecycle:
            self._ended = True
            self.stop()


class UtteranceCapture:
    def __init__(self, listener: "StreamListener", stream) -> None:
        self._listener = listener
        self._input = _SuppliedInput(stream)

    def run(self) -> np.ndarray | None:
        """Block until one utterance, silence for the listen timeout, or ``end``."""
        try:
            return self._input.capture_utterance(
                vad_model=self._listener.vad_model(), consume_handoff=False,
                **_capture_settings())
        finally:
            self._input.end()

    def end(self) -> None:
        self._input.end()


class StreamListener:
    """One client's listener. Run one capture at a time: they share a VAD."""

    def __init__(self) -> None:
        self._vad: object | None = None
        self._vad_loaded = False

    def vad_model(self) -> object | None:
        if not self._vad_loaded:
            self._vad, _degraded = manager.load_vad()
            self._vad_loaded = True
        return self._vad

    def capture(self, stream) -> UtteranceCapture:
        return UtteranceCapture(self, stream)

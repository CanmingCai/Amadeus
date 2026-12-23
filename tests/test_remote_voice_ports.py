"""Recognition and synthesis for audio that never touches local devices."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest

from asr.manager import ASRManager
from server.handlers import asr_handler
from server.handlers.asr_handler import AsrHandler
from tts import pipeline


class _Recognizer:
    def __init__(self) -> None:
        self.active = 0
        self.overlapped = False

    def transcribe(self, audio, sample_rate=16000, context=""):
        self.active += 1
        self.overlapped |= self.active > 1
        time.sleep(0.02)
        self.active -= 1
        return f"{len(audio)}"


def _manager(backend) -> ASRManager:
    manager = ASRManager.__new__(ASRManager)
    manager._backend = backend
    manager._backend_ready = threading.Event()
    manager._backend_ready.set()
    manager._backend_load_err = None
    manager._recognition_lock = threading.Lock()
    manager._recognition_tickets = set()
    manager._final_transcription_lock = threading.Lock()
    manager.context = ""
    return manager


def test_supplied_audio_is_recognized_one_utterance_at_a_time():
    backend = _Recognizer()
    manager = _manager(backend)
    with ThreadPoolExecutor(4) as pool:
        texts = list(pool.map(manager.transcribe_audio, [np.zeros(n) for n in (1, 2, 3, 4)]))
    assert texts == ["1", "2", "3", "4"]
    assert not backend.overlapped
    assert not manager.is_recognizing()


def test_unavailable_recognizer_is_an_error_not_silence():
    manager = _manager(_Recognizer())
    manager._backend_load_err = "missing model"
    with pytest.raises(RuntimeError):
        manager.transcribe_audio(np.zeros(1))


def test_supplied_audio_does_not_start_or_route_the_listener(monkeypatch):
    monkeypatch.setattr(asr_handler, "ASR_IDLE_UNLOAD_SECONDS", 60)

    async def run():
        routed = []
        handler = AsrHandler()
        handler.configure(asr_manager=_manager(_Recognizer()), on_recognized=routed.append)
        assert await handler.transcribe_audio(np.zeros(7)) == "7"
        assert handler.listening_state()["active"] is False
        assert routed == []
        assert handler._unload_task is not None  # the idle model is still released later
        handler._unload_task.cancel()

    asyncio.run(run())


class _Runtime:
    def __init__(self, chunks, graph=False) -> None:
        self.chunks, self.cuda_graph_enabled = chunks, graph
        self.requests = []

    def infer_stream(self, **request):
        self.requests.append(request)
        yield from self.chunks


@pytest.fixture
def engine(monkeypatch):
    def install(runtime):
        monkeypatch.setattr(pipeline, "_tts_runtime", runtime)
        monkeypatch.setattr(pipeline, "_tts_executor", None)
        monkeypatch.setattr(pipeline, "_exp_tts_semaphore", asyncio.Semaphore(1))
        monkeypatch.setattr(pipeline, "graph_tts_lock", asyncio.Lock())
        monkeypatch.setattr(pipeline, "_playback_manager", None)
    return install


def test_synthesis_returns_all_chunks_without_playback(engine):
    runtime = _Runtime([(32000, np.ones(2), "a"), (32000, None, ""), (32000, np.zeros(1), "b")])

    async def run():
        engine(runtime)
        return await pipeline.synthesize_audio("聞こえる？")

    rate, audio = asyncio.run(run())
    assert rate == 32000 and audio.tolist() == [1.0, 1.0, 0.0]
    assert runtime.requests[0]["ref_audio_path"] == pipeline._get_ref_audio("")


def test_synthesis_waits_for_the_serial_graph_engine(engine):
    async def run():
        engine(_Runtime([(32000, np.ones(1), "")], graph=True))
        async with pipeline.graph_tts_lock:
            waiting = asyncio.create_task(pipeline.synthesize_audio("待って"))
            await asyncio.sleep(0.05)
            assert not waiting.done()
        await waiting

    asyncio.run(run())


def test_synthesis_reports_missing_engine_and_empty_audio(engine):
    async def run():
        for runtime in (None, _Runtime([])):
            engine(runtime)
            with pytest.raises(RuntimeError):
                await pipeline.synthesize_audio("はい")

    asyncio.run(run())

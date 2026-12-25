"""A browser page stands in for the local microphone and speaker."""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
from fastapi import FastAPI, WebSocket
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from asr.mic_input_service import MicInputService
from server.browser_audio import BrowserAudio
from tts.playback import StreamPlayer


def _tone(samples: int) -> np.ndarray:
    return (0.5 * np.sin(np.arange(samples) * 0.1)).astype(np.float32)


@pytest.fixture
def local_audio(monkeypatch):
    """Local devices that only record whether anybody opened them."""
    speakers, microphones = [], []

    class Microphone:
        def read(self, samples, exception_on_overflow=False):
            time.sleep(0.005)
            return np.full(samples, 1000, dtype=np.int16).tobytes()

        stop_stream = close = Mock()

    def open_speaker(**_kwargs):
        speaker = SimpleNamespace(write=Mock(), stop_stream=Mock(), close=Mock(), is_active=lambda: True)
        speakers.append(speaker)
        return speaker

    def open_microphone(*_args, **_kwargs):
        microphones.append(Microphone())
        return microphones[-1], 0

    pa = SimpleNamespace(open=open_speaker, terminate=Mock())
    monkeypatch.setitem(sys.modules, "pyaudio", SimpleNamespace(PyAudio=lambda: pa, paFloat32=1))
    monkeypatch.setitem(sys.modules, "asr.microphone", SimpleNamespace(
        configured_device_index=lambda: None,
        device_descriptor_for_index=lambda index, pa: SimpleNamespace(
            device_class="internal", index=index, name="fake", host_api="fake"),
        open_input_stream_with_fallback=open_microphone,
    ))
    return SimpleNamespace(speakers=speakers, microphones=microphones)


@pytest.fixture
def page(local_audio):
    audio = BrowserAudio()
    microphone = MicInputService()
    player = StreamPlayer(SimpleNamespace(publish_mouth_value=Mock()))
    on_detached = AsyncMock()
    audio.configure(microphone=microphone, player=player, on_detached=on_detached)
    app = FastAPI()

    @app.websocket("/audio/ws")
    async def endpoint(ws: WebSocket):
        await audio.handle_connection(ws)

    with TestClient(app) as client:
        yield SimpleNamespace(
            connect=lambda: client.websocket_connect("/audio/ws"), audio=audio,
            microphone=microphone, player=player, on_detached=on_detached, local=local_audio,
        )
    microphone.close()
    player.cleanup()


def _wait_until(condition) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "condition was not reached"
        time.sleep(0.01)


def test_page_microphone_reaches_consumers_without_opening_the_local_one(page):
    with page.connect() as ws:
        assert ws.receive_json() == {"type": "ready", "capture_sample_rate": 16000}
        cursor = page.microphone.cursor()
        sent = (_tone(1024) * 32767).astype("<i2")
        # Message boundaries carry no meaning; frames are re-cut to 512 samples.
        ws.send_bytes(sent[:300].tobytes())
        ws.send_bytes(sent[300:].tobytes())
        received = np.concatenate([cursor.read(timeout=2).audio, cursor.read(timeout=2).audio])
    np.testing.assert_allclose(received, sent / 32768.0, atol=1e-6)
    assert page.local.microphones == []


def test_speech_plays_in_the_page_at_playback_speed(page):
    speech = _tone(12000)  # 0.5 s
    with page.connect() as ws:
        ws.receive_json()
        page.player.initialize(24000)
        started = time.monotonic()
        page.player.play_chunk(speech)
        elapsed = time.monotonic() - started
        assert ws.receive_json() == {"type": "playback.start", "sample_rate": 24000}
        received = b""
        while len(received) < len(speech) * 2:
            received += ws.receive_bytes()
    np.testing.assert_allclose(np.frombuffer(received, "<i2") / 32767.0, speech, atol=1e-4)
    # "Playing" state and mouth motion follow write(), so it may only run
    # ahead of the page by the bounded network lead (0.25 s).
    assert elapsed >= 0.2
    assert page.local.speakers == []


def test_interruption_discards_unplayed_speech(page):
    with page.connect() as ws:
        ws.receive_json()
        page.player.initialize(24000)
        page.player.play_chunk(_tone(2400))
        assert ws.receive_json()["type"] == "playback.start"
        page.player.stop()
        while (message := ws.receive()).get("text") is None:
            pass
        assert "playback.flush" in message["text"]


def test_disconnect_ends_the_turn_before_the_local_speaker_returns(page):
    outputs = []

    async def on_detached():
        page.player.initialize(24000)
        outputs.append(len(page.local.speakers))

    page.on_detached.side_effect = on_detached
    with page.connect() as ws:
        ws.receive_json()
    _wait_until(lambda: outputs and page.player._open_output is None)
    assert outputs == [0]
    page.player.initialize(24000)
    assert len(page.local.speakers) == 1
    assert not page.audio.attached


async def test_cancelled_connection_still_restores_local_audio():
    audio, player = BrowserAudio(), Mock()
    detaching = asyncio.Event()

    async def on_detached():
        detaching.set()
        await asyncio.sleep(0.05)

    audio.configure(microphone=Mock(), player=player, on_detached=on_detached)
    ws = SimpleNamespace(accept=AsyncMock(), send_json=AsyncMock(), receive_bytes=asyncio.Event().wait)
    connection = asyncio.create_task(audio.handle_connection(ws))
    await asyncio.sleep(0.05)
    connection.cancel()
    await detaching.wait()
    connection.cancel()
    await asyncio.sleep(0.2)
    assert player.use_output.call_args.args == (None,)


def test_local_microphone_returns_only_when_someone_listens(page):
    with page.connect() as ws:
        ws.receive_json()
        cursor = page.microphone.cursor()
    _wait_until(lambda: page.microphone._stream is None)
    time.sleep(0.3)
    assert page.local.microphones == []
    _wait_until(lambda: cursor.read(timeout=0.1) is not None)
    assert len(page.local.microphones) == 1


def test_an_utterance_does_not_continue_on_another_microphone(page):
    result = []
    with page.connect() as ws:
        ws.receive_json()
        page.microphone.start()
        thread = threading.Thread(target=lambda: result.append(page.microphone.capture_utterance(
            vad_model=None, threshold=0.5, timeout_s=30, min_silence_ms=350, speech_pad_ms=0,
            min_speech_ms=10, max_speech_sec=30, preroll_ms=100, energy_start_rms=0.01,
        )))
        thread.start()
        for _ in range(5):
            ws.send_bytes((_tone(512) * 32767).astype("<i2").tobytes())
        time.sleep(0.2)
    thread.join(timeout=3)
    assert result == [None]


def test_quiet_microphone_is_not_cut_off_within_a_sentence(page, monkeypatch):
    class Vad:
        def __init__(self, *_args, **_kwargs):
            self.speaking = False

        def __call__(self, chunk, return_seconds=False):
            was_speaking, self.speaking = self.speaking, bool(np.any(chunk))
            if self.speaking != was_speaking:
                return {"start": 0} if self.speaking else {"end": 0}

        def reset_states(self):
            pass

    monkeypatch.setitem(sys.modules, "silero_vad", SimpleNamespace(VADIterator=Vad))
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(from_numpy=lambda chunk: chunk))
    # A car browser recorded speech peaking at 9%, about 0.03 RMS. Soft syllables
    # (here 0.005) then stay below the 0.008 silence threshold for over 450 ms.
    loud, soft = _tone(10 * 512) * 0.09, _tone(20 * 512) * 0.015
    sentence = np.concatenate([loud, soft, loud])
    pcm = (np.concatenate([sentence, np.zeros(512)]) * 32767).astype("<i2").tobytes()
    with page.connect() as ws:
        ws.receive_json()
        open_cursor = page.microphone.cursor

        def cursor():
            opened = open_cursor()
            # Speak only once the capture listens; it does not look back.
            ws.send_bytes(pcm)
            return opened

        monkeypatch.setattr(page.microphone, "cursor", cursor)
        audio = page.microphone.capture_utterance(
            vad_model=object(), threshold=0.5, timeout_s=5, min_silence_ms=350, speech_pad_ms=0,
            min_speech_ms=10, max_speech_sec=30, preroll_ms=100,
        )
    assert audio is not None and len(audio) >= len(sentence)


def test_newest_page_replaces_the_previous_one(page):
    with page.connect() as old:
        old.receive_json()
        with page.connect() as new:
            assert new.receive_json()["type"] == "ready"
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:
                    message = old.receive()
                    old._raise_on_close(message)
            assert closed.value.code == 4001
            page.on_detached.assert_not_awaited()
            cursor = page.microphone.cursor()
            new.send_bytes(bytes(1024))
            assert cursor.read(timeout=2) is not None
    _wait_until(lambda: page.on_detached.await_count == 1)


def test_partial_sample_ends_the_connection(page):
    with page.connect() as ws:
        ws.receive_json()
        ws.send_bytes(b"\x00")
        _wait_until(lambda: not page.audio.attached)


def test_endpoint_keeps_the_main_socket_boundary():
    from server.app import _handle_websocket_connection
    from server.local_auth import LocalAuthPolicy

    async def attempt(origin: str, policy: LocalAuthPolicy) -> tuple[bool, SimpleNamespace]:
        ws = SimpleNamespace(headers={"origin": origin}, close=AsyncMock())
        manager = SimpleNamespace(handle_connection=AsyncMock())
        accepted = await _handle_websocket_connection(
            ws, manager, backend_port=17777, auth_policy=policy)
        return accepted, manager

    required = LocalAuthPolicy(mode="required", token="t" * 32, instance_nonce="n" * 16)
    accepted, manager = asyncio.run(attempt("https://example.com", LocalAuthPolicy.disabled()))
    assert not accepted and not manager.handle_connection.called
    accepted, manager = asyncio.run(attempt("http://127.0.0.1:17777", required))
    assert not accepted and not manager.handle_connection.called

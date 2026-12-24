"""Browser microphone and speaker for the existing voice pipeline.

One WebSocket carries both directions as mono PCM16 little-endian binary
frames: 16 kHz microphone audio up, synthesized speech down. While a page is
connected it replaces the local microphone (``MicInputService.use_capture``)
and speaker (``StreamPlayer.use_output``); recognition, endpointing, synthesis
and playback order stay with their current owners. Chat and ASR control stay on
the main ``/ws`` connection.

Server control messages are JSON text:

- ``{"type": "ready", "capture_sample_rate": 16000}``
- ``{"type": "playback.start", "sample_rate": N}`` before audio at a new rate
- ``{"type": "playback.flush"}``: discard audio that has not been played yet
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

import numpy as np
from starlette.websockets import WebSocketDisconnect

from config.background_tasks import spawn_background

logger = logging.getLogger(__name__)

CAPTURE_SAMPLE_RATE = 16000
# Speech sent ahead of real time, so network jitter does not reach the speaker.
# It must stay below ASR_ECHO_TAIL_GUARD_MS, which covers the unplayed tail.
_PLAYBACK_LEAD_SECONDS = 0.25
_SEND_INTERVAL_SECONDS = 0.04
_CAPTURE_READ_TIMEOUT_SECONDS = 0.25
_CAPTURE_BUFFER_BYTES = 2 * CAPTURE_SAMPLE_RATE * 2


class _BrowserMicrophone:
    """PyAudio-shaped blocking reader over received microphone frames."""

    def __init__(self) -> None:
        self._pcm = bytearray()
        self._condition = threading.Condition()

    def feed(self, pcm: bytes) -> None:
        with self._condition:
            self._pcm += pcm
            # Nobody is reading: keep only recent audio.
            del self._pcm[:-_CAPTURE_BUFFER_BYTES]
            self._condition.notify_all()

    def read(self, samples: int, exception_on_overflow: bool = False) -> bytes:
        size = samples * 2
        with self._condition:
            if not self._condition.wait_for(
                lambda: len(self._pcm) >= size, timeout=_CAPTURE_READ_TIMEOUT_SECONDS
            ):
                return b""
            pcm = bytes(self._pcm[:size])
            del self._pcm[:size]
            return pcm


class _BrowserSpeaker:
    """PyAudio-shaped output stream; ``write`` blocks at the playback rate."""

    def __init__(self, link: "_BrowserLink", sample_rate: int) -> None:
        self._link = link
        self._sample_rate = sample_rate
        self._played_until = 0.0

    def write(self, audio: bytes) -> None:
        samples = np.frombuffer(audio, dtype=np.float32)
        pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        self._link.play(self._sample_rate, pcm)
        now = time.monotonic()
        self._played_until = max(self._played_until, now) + len(samples) / self._sample_rate
        ahead = self._played_until - now - _PLAYBACK_LEAD_SECONDS
        if ahead > 0:
            time.sleep(ahead)

    def stop_stream(self) -> None:
        self._link.flush()

    def close(self) -> None:
        pass


class _BrowserLink:
    """One connected page. ``play`` and ``flush`` may be called from any thread."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.microphone = _BrowserMicrophone()
        self._loop = asyncio.get_running_loop()
        self._pending = bytearray()
        self._pending_rate = 0
        self._flush_requested = False
        self._wake = asyncio.Event()

    def play(self, sample_rate: int, pcm: bytes) -> None:
        self._loop.call_soon_threadsafe(self._queue_audio, sample_rate, pcm)

    def flush(self) -> None:
        self._loop.call_soon_threadsafe(self._queue_flush)

    def _queue_audio(self, sample_rate: int, pcm: bytes) -> None:
        # The player stops (and so flushes) before it changes the rate, so the
        # pending buffer never mixes two rates.
        self._pending_rate = sample_rate
        self._pending += pcm
        self._wake.set()

    def _queue_flush(self) -> None:
        self._pending.clear()
        self._flush_requested = True
        self._wake.set()

    async def send_loop(self) -> None:
        announced_rate = 0
        await self.ws.send_json({"type": "ready", "capture_sample_rate": CAPTURE_SAMPLE_RATE})
        while True:
            await self._wake.wait()
            self._wake.clear()
            if self._flush_requested:
                self._flush_requested = False
                await self.ws.send_json({"type": "playback.flush"})
            if self._pending:
                pcm, rate = bytes(self._pending), self._pending_rate
                self._pending.clear()
                if rate != announced_rate:
                    await self.ws.send_json({"type": "playback.start", "sample_rate": rate})
                    announced_rate = rate
                await self.ws.send_bytes(pcm)
            # The player writes 10 ms windows; send them in larger messages.
            await asyncio.sleep(_SEND_INTERVAL_SECONDS)

    async def receive_loop(self) -> None:
        while True:
            pcm = await self.ws.receive_bytes()
            if len(pcm) % 2:
                raise ValueError("microphone frame is not whole PCM16 samples")
            self.microphone.feed(pcm)


class BrowserAudio:
    """Selects one page as the voice pipeline's microphone and speaker.

    The newest page wins: after a dropped connection the old socket can look
    alive for a while, and it must not lock out the page that reconnected.
    Callers authenticate the socket before handing it over.
    """

    def __init__(self) -> None:
        self._link: _BrowserLink | None = None
        self._microphone: Any = None
        self._player: Any = None
        self._on_detached: Callable[[], Awaitable[None]] | None = None
        self._output_lock = asyncio.Lock()

    def configure(
        self,
        *,
        microphone: Any,
        player: Any,
        on_detached: Callable[[], Awaitable[None]],
    ) -> None:
        self._microphone = microphone
        self._player = player
        self._on_detached = on_detached

    @property
    def attached(self) -> bool:
        return self._link is not None

    async def handle_connection(self, ws: Any, *, subprotocol: str | None = None) -> None:
        await ws.accept(subprotocol=subprotocol)
        link = _BrowserLink(ws)
        previous, self._link = self._link, link
        logger.info("browser audio attached%s", " (replaced another page)" if previous else "")
        self._microphone.use_capture(link.microphone)
        tasks: list[asyncio.Task] = []
        try:
            await self._select_output()
            tasks = [asyncio.create_task(link.send_loop()), asyncio.create_task(link.receive_loop())]
            if previous is not None:
                await self._close_replaced(previous)
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                error = task.exception()
                if error is not None and not isinstance(error, WebSocketDisconnect):
                    logger.warning("browser audio connection failed: %s", error)
        finally:
            for task in tasks:
                task.cancel()
            if self._link is link:
                self._link = None
                # The server may cancel this handler while it closes the socket;
                # local audio has to come back regardless.
                await asyncio.shield(spawn_background(self._detach()))

    @staticmethod
    async def _close_replaced(link: _BrowserLink) -> None:
        try:
            await asyncio.wait_for(link.ws.close(code=4001, reason="replaced"), timeout=1.0)
        except Exception:
            logger.debug("replaced browser audio socket was already gone", exc_info=True)

    async def _detach(self) -> None:
        logger.info("browser audio detached; local audio restored")
        if self._link is None:
            self._microphone.use_capture(None)
        # End the browser's turn before the local speaker returns, so the rest
        # of a reply is never spoken in a room the listener is not in.
        try:
            if self._on_detached is not None:
                await self._on_detached()
        finally:
            await self._select_output()

    async def _select_output(self) -> None:
        # Connections can change during the switch; the lock makes the last
        # switch reflect the connection that is current by then.
        async with self._output_lock:
            link = self._link
            open_output = None if link is None else (
                lambda sample_rate: _BrowserSpeaker(link, sample_rate)
            )
            # Stopping the current device can block, so it stays off the loop.
            await asyncio.to_thread(self._player.use_output, open_output)


browser_audio = BrowserAudio()

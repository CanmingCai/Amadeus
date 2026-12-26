"""Live conversation for one signed-in remote page, over one WebSocket.

A turn is: hear one utterance, answer it, speak the answer sentence by
sentence. Nothing here touches this computer's microphone, speaker, wake word
or Main Chat: the page's audio goes to a listener of its own, and the reply
comes from the same words-only model call as ``/api/chat``. The caller
authenticates the socket before handing it over. docs/remote_access.md has the
message contract.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np
from starlette.websockets import WebSocket, WebSocketDisconnect

from config.background_tasks import spawn_background
from server.browser_audio import CAPTURE_SAMPLE_RATE, BrowserMicrophone

logger = logging.getLogger(__name__)

# One microphone message is 1 KiB; control messages are shorter.
MAX_MESSAGE_BYTES = 16 * 1024
_SPEECH_CHUNK_BYTES = 32 * 1024
_CLOSE_TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True, slots=True)
class ReplySentence:
    text: str
    # Payload of render.character_intent, or None to keep the current pose.
    intent: dict[str, Any] | None = None


class _Capture(Protocol):
    def run(self) -> np.ndarray | None: ...
    def end(self) -> None: ...


class _Listener(Protocol):
    def capture(self, stream: BrowserMicrophone) -> _Capture: ...


@dataclass(frozen=True, slots=True)
class LiveServices:
    """What a live conversation needs beyond the plain remote services."""

    prepare: Callable[[], Awaitable[None]]
    open_listener: Callable[[], _Listener]
    reply: Callable[[list[dict[str, str]]], AsyncIterator[ReplySentence]]
    subtitle: Callable[[str], Awaitable[str]]


class Conversation(Protocol):
    history: list[dict[str, str]]
    chat_lock: asyncio.Lock

    def remember(self, text: str, reply: str) -> None: ...


class _TurnFailed(Exception):
    """Ends a turn with an error code that the page can explain."""


def pcm16(audio: np.ndarray) -> bytes:
    samples = np.asarray(audio).reshape(-1)
    if samples.dtype != np.int16:
        samples = (np.clip(samples.astype(np.float32), -1.0, 1.0) * 32767).astype(np.int16)
    return samples.astype("<i2").tobytes()


def _join(sentences: list[str]) -> str:
    text = ""
    for sentence in sentences:
        # The splitter strips the space that Latin text needs between sentences.
        text += f" {sentence}" if text and text[-1].isascii() else sentence
    return text


async def _uncancelled(work: Awaitable[Any]) -> Any:
    """Await model work that keeps its engine permit until it really ends.

    Cancelling it would release the permit while its thread still runs.
    """
    return await asyncio.shield(spawn_background(work))


class LiveVoice:
    def __init__(
        self,
        ws: WebSocket,
        services: LiveServices,
        *,
        transcribe: Callable[[np.ndarray], Awaitable[str | None]],
        synthesize: Callable[[str], Awaitable[tuple[int, np.ndarray]]] | None,
        conversation: Conversation,
        signed_in: Callable[[], bool],
        allowed: Callable[[str], bool],
    ) -> None:
        self._ws = ws
        self._services = services
        self._transcribe = transcribe
        self._synthesize = synthesize
        self._conversation = conversation
        self._signed_in = signed_in
        self._allowed = allowed
        self._listener = services.open_listener()
        self._microphone: BrowserMicrophone | None = None
        self._turn: asyncio.Task | None = None
        self._subtitles: set[asyncio.Task] = set()
        self._send_lock = asyncio.Lock()
        self._announced_rate = 0
        self._sentences = 0
        self._speech_failed = False

    async def run(self) -> None:
        await self._ws.accept()
        await self._send({"type": "ready", "capture_sample_rate": CAPTURE_SAMPLE_RATE})
        spawn_background(self._prepare())
        try:
            while True:
                message = await self._ws.receive()
                if message["type"] == "websocket.disconnect":
                    return
                pcm = message.get("bytes")
                if pcm is None:
                    if not await self._control(message.get("text") or ""):
                        await self.close(1003, "unsupported message")
                        return
                elif len(pcm) % 2:
                    await self.close(1003, "unsupported audio")
                    return
                elif self._microphone is not None:
                    self._microphone.feed(pcm)
        except WebSocketDisconnect:
            pass
        finally:
            await self._end_turn()

    async def close(self, code: int, reason: str) -> None:
        await self._end_turn()
        try:
            await asyncio.wait_for(self._ws.close(code=code, reason=reason), _CLOSE_TIMEOUT_SECONDS)
        except Exception:
            logger.debug("remote live socket was already gone", exc_info=True)

    async def _prepare(self) -> None:
        try:
            await self._services.prepare()
        except Exception:
            # The turn that needs the recognizer reports the failure.
            logger.exception("remote speech recognition could not be prepared")

    async def _control(self, text: str) -> bool:
        try:
            kind = json.loads(text)["type"]
        except (ValueError, KeyError, TypeError, RecursionError):
            return False
        if kind not in ("listen", "stop"):
            return False
        if not self._signed_in():
            await self.close(4401, "login required")
            return True
        await self._end_turn()
        # Everything sent before this belongs to the turn that just ended.
        await self._send({"type": "playback.flush"})
        if kind == "listen":
            self._turn = asyncio.create_task(self._run_turn())
        return True

    async def _end_turn(self) -> None:
        turn, self._turn = self._turn, None
        tasks = [task for task in (turn, *self._subtitles) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _send(self, message: dict[str, Any]) -> None:
        async with self._send_lock:
            await self._ws.send_json(message)

    async def _run_turn(self) -> None:
        end: dict[str, Any] = {"type": "turn.end"}
        self._speech_failed = False
        try:
            text = await self._hear()
            if text is None:
                end["reason"] = "no_speech"
            else:
                await self._send({"type": "heard", "text": text})
                await self._answer(text)
                if self._speech_failed:
                    end["error"] = "speech_failed"
        except WebSocketDisconnect:
            return
        except _TurnFailed as exc:
            end["error"] = str(exc)
        except Exception:
            logger.exception("remote live turn failed")
            end["error"] = "live_failed"
        await self._send(end)

    async def _hear(self) -> str | None:
        """Return the next words, or None when nobody spoke in time."""
        while True:
            await self._send({"type": "listening"})
            audio = await self._capture()
            if audio is None:
                return None
            if not self._allowed("transcribe"):
                raise _TurnFailed("rate_limited")
            await self._send({"type": "thinking"})
            try:
                text = str(await _uncancelled(self._transcribe(audio)) or "").strip()
            except Exception:
                logger.exception("remote transcription failed")
                raise _TurnFailed("transcribe_failed") from None
            if text:
                return text
            # A noise ended the capture; keep listening.

    async def _capture(self) -> np.ndarray | None:
        microphone = BrowserMicrophone()
        capture = self._listener.capture(microphone)
        self._microphone = microphone
        work = asyncio.ensure_future(asyncio.to_thread(capture.run))
        try:
            return await asyncio.shield(work)
        finally:
            self._microphone = None
            if not work.done():
                # The next capture shares this one's VAD, so wait for its end.
                await asyncio.to_thread(capture.end)
                await asyncio.wait([work])

    async def _answer(self, text: str) -> None:
        conversation = self._conversation
        if conversation.chat_lock.locked():
            raise _TurnFailed("busy")
        if not self._allowed("chat"):
            raise _TurnFailed("rate_limited")
        async with conversation.chat_lock:
            said: list[str] = []
            sentences = self._services.reply(
                [*conversation.history, {"role": "user", "content": text}])
            try:
                async for sentence in sentences:
                    await self._speak(sentence)
                    said.append(sentence.text)
            except WebSocketDisconnect:
                raise
            except Exception:
                logger.exception("remote live chat failed")
                raise _TurnFailed("chat_failed") from None
            finally:
                await sentences.aclose()
                if said:
                    # After an interruption she remembers what she got to say.
                    conversation.remember(text, _join(said))
            if not said:
                raise _TurnFailed("chat_failed")

    async def _speak(self, sentence: ReplySentence) -> None:
        subtitle = asyncio.create_task(self._services.subtitle(sentence.text))
        self._subtitles.add(subtitle)
        subtitle.add_done_callback(self._subtitles.discard)
        rate, pcm = 0, b""
        if self._synthesize is not None:
            try:
                rate, audio = await _uncancelled(self._synthesize(sentence.text))
                pcm = pcm16(audio)
            except Exception:
                logger.exception("remote speech failed")
                self._speech_failed = True
        self._sentences += 1
        message: dict[str, Any] = {
            "type": "sentence", "id": self._sentences, "text": sentence.text,
            "seconds": len(pcm) / 2 / rate if pcm else 0, "intent": sentence.intent,
        }
        late = not subtitle.done()
        if not late:
            message["subtitle"] = self._subtitle_result(subtitle, sentence.text)
        await self._send(message)
        if pcm and rate != self._announced_rate:
            await self._send({"type": "playback.start", "sample_rate": int(rate)})
            self._announced_rate = rate
        for start in range(0, len(pcm), _SPEECH_CHUNK_BYTES):
            async with self._send_lock:
                await self._ws.send_bytes(pcm[start:start + _SPEECH_CHUNK_BYTES])
        if late:
            # Speech does not wait for a slow translation.
            task = asyncio.create_task(self._send_subtitle(message["id"], subtitle, sentence.text))
            self._subtitles.add(task)
            task.add_done_callback(self._subtitles.discard)

    async def _send_subtitle(self, sentence_id: int, subtitle: asyncio.Task, text: str) -> None:
        await asyncio.wait([subtitle])
        await self._send({"type": "subtitle", "id": sentence_id,
                          "subtitle": self._subtitle_result(subtitle, text)})

    @staticmethod
    def _subtitle_result(subtitle: asyncio.Task, text: str) -> str:
        if subtitle.cancelled() or subtitle.exception() is not None:
            return text
        return subtitle.result() or text

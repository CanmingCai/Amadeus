"""The character's side of a remote conversation: words, pose and subtitle.

The selected Chat model is asked for words only. No Session, memory, Work,
Provider or AUIP owner sees the message, and control tags in the answer are
dropped as text, so a remote message cannot start a task.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from collections.abc import AsyncIterator, Callable
from typing import Any

from config import settings
from core.chat_runtime import ChatRuntime
from render.spriteforge_intent import spriteforge_intent_payload
from server.remote_live import ReplySentence
from vts.expression_controller import ExpressionController

logger = logging.getLogger(__name__)

_KANA = re.compile("[\u3041-\u30ff]")


class _ReplyAbandoned(Exception):
    """Stops the model stream after the listener interrupted the reply."""


def _query(messages: list[dict[str, str]], on_text: Callable[[str], None] | None = None) -> str:
    from llm import client as llm_client
    from llm.prompts import finalize_system_prompt_language, get_system_prompt

    system = finalize_system_prompt_language(get_system_prompt("base"))
    return llm_client.remote_llm_messages_query(
        [{"role": "system", "content": system}, *messages],
        json_output=False,
        temperature=settings.COOPERATIVE_CHAT_TEMPERATURE,
        max_tokens=max(1, int(settings.COOPERATIVE_CHAT_QUERY_MAX_TOKENS)),
        timeout=max(1.0, float(settings.COOPERATIVE_CHAT_QUERY_TIMEOUT_S)),
        **({"on_text": on_text} if on_text is not None else {}),
    )


async def answer(messages: list[dict[str, str]]) -> str:
    """One complete reply as plain text."""
    from llm.stream_parser import clean_presentation_sentence

    visible, _expressions = clean_presentation_sentence(await asyncio.to_thread(_query, messages))
    return visible


def character_intent(actions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The pose for a sentence, as render.character_intent would carry it."""
    for action in reversed(actions):
        if action.get("type") == "EMO":
            emotion = ExpressionController.emotion_name(action.get("attrs", {}).get("preset"))
            if emotion and emotion not in ("neutral", "normal"):
                return spriteforge_intent_payload(ExpressionController.graph_emotion(emotion))
            return None
    return None


class _SentenceTap(ChatRuntime):
    """Main Chat's tag parsing and sentence splitting, without its playback queue."""

    def __init__(self) -> None:
        super().__init__()
        self._pending_sentence_items = self.ready = []

    async def _enqueue_sentence(self, st, safe_text: str, inline_expr_acts: list) -> None:
        actions = [*st.pending_expr_acts, *inline_expr_acts]
        st.pending_expr_acts.clear()
        st.is_first = False
        self.ready.append(ReplySentence(safe_text, character_intent(actions)))

    def take(self) -> list[ReplySentence]:
        ready = self.ready[:]
        self.ready.clear()
        return ready


async def reply(messages: list[dict[str, str]]) -> AsyncIterator[ReplySentence]:
    """Yield the reply sentence by sentence while the model still writes it."""
    loop = asyncio.get_running_loop()
    deltas: asyncio.Queue[str | None] = asyncio.Queue()
    abandoned = threading.Event()

    def on_text(delta: str) -> None:
        if abandoned.is_set():
            raise _ReplyAbandoned
        loop.call_soon_threadsafe(deltas.put_nowait, delta)

    def finished(task: asyncio.Task) -> None:
        deltas.put_nowait(None)
        if abandoned.is_set() and not task.cancelled():
            task.exception()  # Nobody is left to receive it.

    query = asyncio.create_task(asyncio.to_thread(_query, messages, on_text))
    query.add_done_callback(finished)
    tap = _SentenceTap()
    stream = tap.begin_role_text_stream(turn_id="")
    try:
        while (delta := await deltas.get()) is not None:
            await stream.feed(delta)
            for sentence in tap.take():
                yield sentence
        await query
        await stream.finish()
        for sentence in tap.take():
            yield sentence
    finally:
        # The model request runs in a thread; it stops at its next words.
        abandoned.set()


async def subtitle(text: str) -> str:
    """The caption for one spoken sentence, in the configured caption language.

    The page has its own caption key, so a desktop caption switched off does
    not apply here.
    """
    from server import presentation_runtime
    from server.wallpaper_subtitle_translator import translate_presentation_subtitle

    mode = presentation_runtime.get_caption_mode()
    if mode == "source" or not _KANA.search(text):
        return text
    translated = await translate_presentation_subtitle(text)
    if mode == "bilingual" and translated:
        return f"{translated}\n{text}"
    return translated or text

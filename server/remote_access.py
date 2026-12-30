"""Default-off remote entry: login, then the character, chat and voice only.

This is a second HTTP application on its own loopback port. An HTTPS reverse
proxy on the same computer publishes it; the desktop application on its own
port keeps its loopback Host, Origin and token checks and is never published.

The boundary is structural. This application has no route to the desktop
WebSocket, settings, Work or Providers; the only files it serves are the car
page and the pictures that page shows. Its chat calls the selected model with
text only, and live voice has its own listener, apart from the wake word and
Main Chat. A remote message therefore cannot start a task, whatever
the model answers. See docs/remote_access.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import socket
import time
import wave
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import numpy as np
import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.requests import HTTPConnection

from config.asset_paths import (
    ASSET_ROOT, IMAGE_ROOT, PROJECT_ROOT, SCENARIO_RUNTIME_ROOT, SPRITEFORGE_RUNTIME_ROOT,
)
from config.environment import EnvironmentReader
from server.remote_live import MAX_MESSAGE_BYTES, LiveServices, LiveVoice, pcm16

logger = logging.getLogger(__name__)

ENABLED_ENV = "AMADEUS_REMOTE_ENABLED"
ORIGIN_ENV = "AMADEUS_REMOTE_ORIGIN"
CODE_HASH_ENV = "AMADEUS_REMOTE_CODE_HASH"
PORT_ENV = "AMADEUS_REMOTE_PORT"
DEFAULT_PORT = 17780

# "__Host-" makes the browser itself refuse the cookie without HTTPS.
SESSION_COOKIE = "__Host-amadeus-remote"
SESSION_SECONDS = 24 * 60 * 60
MAX_SESSIONS = 5

MAX_JSON_BYTES = 16 * 1024
MAX_CHAT_CHARS = 2000
MAX_HISTORY_MESSAGES = 20
MAX_REPLIES = 10
SAMPLE_RATE = 16000
MAX_AUDIO_SECONDS = 30
MAX_AUDIO_BYTES = SAMPLE_RATE * 2 * MAX_AUDIO_SECONDS + 4096

# (requests, seconds). One owner uses this entry, so limits are shared by all
# sessions: signing in again does not buy a fresh allowance.
RATE_LIMITS = {
    "login": (10, 15 * 60),
    "chat": (20, 60),
    "transcribe": (20, 60),
    "speech": (30, 60),
}

# No I, L, O or U: the code is read off one screen and typed on another.
_CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CODE_LENGTH = 16
_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_PUBLIC_ROUTES = {("GET", "/"), ("POST", "/api/login")}
_PAGE = Path(__file__).with_name("remote_access.html")

CAR_PAGE = "/render/web/car.html"
LIVE_ROUTE = "/api/live"
_PAGE_ROOT = PROJECT_ROOT / "render" / "web"
# The wallpaper images and the installed scene and character packs.
_ASSET_ROOTS = (IMAGE_ROOT, SCENARIO_RUNTIME_ROOT, SPRITEFORGE_RUNTIME_ROOT)
# The renderer compiles its shader uniform code at run time ('unsafe-eval') and
# decodes textures in workers that it creates from blobs.
_CAR_PAGE_POLICY = (
    "default-src 'none'; script-src 'self' 'unsafe-eval' blob:; worker-src 'self' blob:; "
    "connect-src 'self' blob: data:; img-src 'self' blob: data:; media-src 'self' blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


class RemoteAccessConfigurationError(ValueError):
    """The remote entry was enabled with missing or unsafe settings."""


def generate_access_code() -> str:
    raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))
    return "-".join(raw[index:index + 4] for index in range(0, _CODE_LENGTH, 4))


def hash_access_code(code: str) -> str:
    # Codes are generated with 80 random bits, never chosen by a person, so a
    # plain digest is enough: there is no dictionary to try against it.
    normalized = re.sub(r"[\s-]", "", str(code)).upper()
    return "sha256:" + hashlib.sha256(normalized.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class RemoteAccessConfig:
    origin: str
    host: str
    code_hash: str = field(repr=False)
    port: int = DEFAULT_PORT

    @classmethod
    def from_environment(cls, environment: EnvironmentReader) -> "RemoteAccessConfig | None":
        """Return None when off. Enabled with a bad value is an error, not a default."""
        if not environment.boolean(ENABLED_ENV, False):
            return None
        origin = environment.string(ORIGIN_ENV).strip().lower().rstrip("/")
        parts = urlsplit(origin)
        if parts.scheme != "https" or not parts.hostname or origin != f"https://{parts.netloc}" \
                or "@" in parts.netloc:
            raise RemoteAccessConfigurationError(
                f"{ORIGIN_ENV} must be an https address without a path, "
                "such as https://amadeus.example.com")
        code_hash = environment.secret(CODE_HASH_ENV)
        if not _HASH_RE.fullmatch(code_hash):
            raise RemoteAccessConfigurationError(
                f"{CODE_HASH_ENV} must be the value printed by python -m server.remote_access")
        port = environment.integer(PORT_ENV, DEFAULT_PORT)
        if not 1 <= port <= 65535:
            raise RemoteAccessConfigurationError(f"{PORT_ENV} must be from 1 to 65535")
        return cls(origin=origin, host=parts.netloc, code_hash=code_hash, port=port)


def clear_inherited_remote_environment(environ: MutableMapping[str, str]) -> None:
    """Keep the login digest out of Provider and model child processes."""
    environ.pop(CODE_HASH_ENV, None)


@dataclass(frozen=True, slots=True)
class RemoteServices:
    """Everything a signed-in remote client can reach."""

    chat: Callable[[list[dict[str, str]]], Awaitable[str]]
    transcribe: Callable[[np.ndarray], Awaitable[str | None]]
    # None when speech synthesis is disabled on this computer.
    synthesize: Callable[[str], Awaitable[tuple[int, np.ndarray]]] | None
    car_scene: Callable[[], dict[str, Any]]
    live: LiveServices


@dataclass(eq=False)
class _Session:
    expires_at: float
    history: list[dict[str, str]] = field(default_factory=list)
    replies: OrderedDict[str, str] = field(default_factory=OrderedDict)
    chat_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def remember(self, text: str, reply: str) -> None:
        self.history = [*self.history, {"role": "user", "content": text},
                        {"role": "assistant", "content": reply}][-MAX_HISTORY_MESSAGES:]


class _RateLimiter:
    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._used: dict[str, deque[float]] = {name: deque() for name in RATE_LIMITS}

    def retry_after(self, name: str) -> int:
        """Count this request, or return the seconds to wait if it is over the limit."""
        limit, window = RATE_LIMITS[name]
        used, now = self._used[name], self._clock()
        while used and used[0] <= now - window:
            used.popleft()
        if len(used) >= limit:
            return max(1, int(used[0] + window - now) + 1)
        used.append(now)
        return 0


class _Rejected(Exception):
    def __init__(self, status: int, error: str, *, retry_after: int = 0) -> None:
        self.status = status
        self.error = error
        self.retry_after = retry_after


def _error(status: int, error: str, *, retry_after: int = 0) -> JSONResponse:
    headers = {"Retry-After": str(retry_after)} if retry_after else None
    return JSONResponse({"error": error}, status_code=status, headers=headers)


async def _read_body(request: Request, limit: int) -> bytes:
    # Count received bytes; Content-Length is only the client's claim.
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise _Rejected(413, "too_large")
    return bytes(body)


async def _read_text_field(request: Request, name: str) -> str:
    try:
        value = json.loads(await _read_body(request, MAX_JSON_BYTES))[name]
    except (ValueError, KeyError, TypeError, RecursionError):
        value = None
    if not isinstance(value, str) or not value.strip():
        raise _Rejected(400, "invalid_request")
    return value.strip()


def decode_wav(body: bytes) -> np.ndarray:
    """Decode the one accepted recording format into 16 kHz float PCM."""
    try:
        with wave.open(io.BytesIO(body)) as recording:
            if (recording.getnchannels(), recording.getsampwidth(),
                    recording.getframerate()) != (1, 2, SAMPLE_RATE):
                raise _Rejected(415, "unsupported_audio")
            frames = recording.readframes(SAMPLE_RATE * MAX_AUDIO_SECONDS + 1)
    except (wave.Error, EOFError):
        raise _Rejected(415, "unsupported_audio") from None
    samples = np.frombuffer(frames[:len(frames) // 2 * 2], dtype="<i2")
    if not samples.size:
        raise _Rejected(400, "empty_audio")
    if samples.size > SAMPLE_RATE * MAX_AUDIO_SECONDS:
        raise _Rejected(413, "too_large")
    return samples.astype(np.float32) / 32768.0


def encode_wav(sample_rate: int, audio: np.ndarray) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(int(sample_rate))
        target.writeframes(pcm16(audio))
    return output.getvalue()


def _private_file(request: Request, base: Path, rel_path: str,
                  roots: tuple[Path, ...]) -> Response:
    """Serve one file below ``roots``, for this browser's cache only."""
    target = (base / rel_path).resolve()
    if not any(target.is_relative_to(root.resolve()) for root in roots) \
            or not target.is_file():
        raise _Rejected(404, "not_found")
    # "private" keeps a proxy or CDN from storing what is behind the login.
    # Addresses with a version never change; the rest are checked every time.
    cache = "private, max-age=31536000, immutable" if request.query_params.get("v") \
        else "private, no-cache"
    response = FileResponse(target, media_type=mimetypes.guess_type(target.name)[0],
                            stat_result=target.stat(), headers={"Cache-Control": cache})
    if request.headers.get("if-none-match") == response.headers["etag"]:
        return Response(status_code=304, headers={
            "Cache-Control": cache, "ETag": response.headers["etag"]})
    return response


def create_remote_app(
    config: RemoteAccessConfig,
    services: RemoteServices,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> FastAPI:
    app = FastAPI(title="amadeus-remote", docs_url=None, redoc_url=None, openapi_url=None)
    sessions: OrderedDict[str, _Session] = OrderedDict()
    limiter = _RateLimiter(clock)
    # One owner, one conversation: the newest page replaces the previous one.
    live_page: tuple[_Session, LiveVoice] | None = None

    def require_allowance(name: str) -> None:
        wait = limiter.retry_after(name)
        if wait:
            raise _Rejected(429, "rate_limited", retry_after=wait)

    async def end_live(session: _Session | None = None, *, code: int, reason: str) -> None:
        nonlocal live_page
        if live_page is not None and session in (None, live_page[0]):
            (_owner, voice), live_page = live_page, None
            await voice.close(code, reason)

    def current_session(request: HTTPConnection) -> _Session | None:
        token = request.cookies.get(SESSION_COOKIE, "")
        session = sessions.get(token)
        if session is not None and session.expires_at <= clock():
            del sessions[token]
            return None
        return session

    async def admit(request: Request, call_next) -> Response:
        """One gate for every path, including paths that do not exist."""
        if request.headers.get("host", "").lower() != config.host:
            return _error(421, "wrong_host")
        if request.method not in {"GET", "HEAD"} and request.headers.get("origin") != config.origin:
            return _error(403, "untrusted_origin")
        if (request.method, request.url.path) not in _PUBLIC_ROUTES:
            session = current_session(request)
            if session is None:
                if request.method == "GET" and request.url.path == CAR_PAGE:
                    return RedirectResponse("/", status_code=303)  # A bookmark: sign in first.
                return _error(401, "login_required")
            request.state.session = session
        return await call_next(request)

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        response = await admit(request, call_next)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.exception_handler(_Rejected)
    async def rejected(_request: Request, exc: _Rejected):
        return _error(exc.status, exc.error, retry_after=exc.retry_after)

    @app.get("/")
    async def page():
        nonce = secrets.token_urlsafe(16)
        return Response(
            _PAGE.read_text(encoding="utf-8").replace("__NONCE__", nonce),
            media_type="text/html; charset=utf-8",
            headers={"Content-Security-Policy": (
                "default-src 'none'; connect-src 'self'; "
                f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")},
        )

    @app.post("/api/login")
    async def login(request: Request):
        # Attempts are counted before the code is checked. The proxy hides the
        # client address, so this limit is global; open sessions keep working.
        require_allowance("login")
        code = await _read_text_field(request, "code")
        if not hmac.compare_digest(hash_access_code(code), config.code_hash):
            logger.warning("remote login rejected")
            return _error(401, "wrong_code")
        while len(sessions) >= MAX_SESSIONS:
            _token, oldest = sessions.popitem(last=False)
            await end_live(oldest, code=4401, reason="login required")
        token = secrets.token_urlsafe(32)
        sessions[token] = _Session(expires_at=clock() + SESSION_SECONDS)
        logger.info("remote login accepted; open sessions=%s", len(sessions))
        response = JSONResponse({"ok": True})
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_SECONDS, path="/",
                            secure=True, httponly=True, samesite="strict")
        return response

    @app.post("/api/logout")
    async def logout(request: Request):
        sessions.pop(request.cookies[SESSION_COOKIE], None)
        await end_live(request.state.session, code=4401, reason="login required")
        response = JSONResponse({"ok": True})
        response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True,
                               samesite="strict")
        return response

    @app.get("/api/status")
    async def status():
        return {"ok": True, "speech": services.synthesize is not None}

    @app.post("/api/chat")
    async def chat(request: Request):
        require_allowance("chat")
        session: _Session = request.state.session
        text = await _read_text_field(request, "text")
        if len(text) > MAX_CHAT_CHARS:
            raise _Rejected(413, "too_large")
        if session.chat_lock.locked():
            raise _Rejected(409, "busy")
        async with session.chat_lock:
            messages = [*session.history, {"role": "user", "content": text}]
            try:
                reply = await services.chat(messages)
            except Exception:
                logger.exception("remote chat failed")
                raise _Rejected(502, "chat_failed") from None
            if not reply:
                raise _Rejected(502, "chat_failed")
            session.remember(text, reply)
        reply_id = secrets.token_urlsafe(9)
        session.replies[reply_id] = reply
        while len(session.replies) > MAX_REPLIES:
            session.replies.popitem(last=False)
        return {"reply_id": reply_id, "text": reply}

    @app.post("/api/transcribe")
    async def transcribe(request: Request):
        require_allowance("transcribe")
        audio = decode_wav(await _read_body(request, MAX_AUDIO_BYTES))
        try:
            text = await services.transcribe(audio)
        except Exception:
            logger.exception("remote transcription failed")
            raise _Rejected(502, "transcribe_failed") from None
        return {"text": str(text or "").strip()}

    @app.post("/api/speech")
    async def speech(request: Request):
        # Speaks a reply from this session by id. Arbitrary text is refused so
        # the character voice is not a general synthesis service.
        require_allowance("speech")
        session: _Session = request.state.session
        text = session.replies.get(await _read_text_field(request, "reply_id"))
        if text is None:
            raise _Rejected(404, "unknown_reply")
        if services.synthesize is None:
            raise _Rejected(503, "speech_disabled")
        try:
            sample_rate, audio = await services.synthesize(text)
        except Exception:
            logger.exception("remote speech failed")
            raise _Rejected(502, "speech_failed") from None
        return Response(encode_wav(sample_rate, audio), media_type="audio/wav")

    @app.get("/car/scene.json")
    async def car_scene():
        return {**await asyncio.to_thread(services.car_scene), "live": LIVE_ROUTE}

    @app.get("/render/web/{rel_path:path}")
    async def page_file(request: Request, rel_path: str):
        # The other pages in this directory belong to the desktop.
        is_car_page = request.url.path == CAR_PAGE
        if rel_path.lower().endswith(".html") and not is_car_page:
            raise _Rejected(404, "not_found")
        response = _private_file(request, _PAGE_ROOT, rel_path, (_PAGE_ROOT,))
        if is_car_page:
            response.headers["Content-Security-Policy"] = _CAR_PAGE_POLICY
        return response

    @app.get("/assets/{rel_path:path}")
    async def picture(request: Request, rel_path: str):
        return _private_file(request, ASSET_ROOT, rel_path, _ASSET_ROOTS)

    @app.websocket(LIVE_ROUTE)
    async def live(ws: WebSocket):
        # HTTP middleware does not see WebSockets, so this repeats its gate.
        nonlocal live_page
        session = current_session(ws)
        if ws.headers.get("host", "").lower() != config.host \
                or ws.headers.get("origin") != config.origin or session is None:
            await ws.close(code=1008)
            return
        voice = LiveVoice(
            ws, services.live, transcribe=services.transcribe, synthesize=services.synthesize,
            conversation=session, signed_in=lambda: current_session(ws) is session,
            allowed=lambda name: not limiter.retry_after(name))
        previous, live_page = live_page, (session, voice)
        if previous is not None:
            await previous[1].close(4001, "replaced")
        try:
            await voice.run()
        finally:
            if live_page is not None and live_page[1] is voice:
                live_page = None

    return app


def _bind(port: int) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "posix":
            # Without this, open connections keep the port busy. Not on Windows:
            # there it would let two programs share the port.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
    except OSError:
        listener.close()
        raise
    return listener


class _RemoteServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, listener: socket.socket) -> None:
        super().__init__(config)
        self._listener = listener
        self._port = listener.getsockname()[1]
        self._relisten_failed = False

    async def on_tick(self, counter: int) -> bool:
        should_exit = await super().on_tick(counter)
        if not should_exit and self._listener.fileno() == -1:
            await self._relisten()
        return should_exit

    async def _relisten(self) -> None:
        """Listen again after asyncio closed the listener.

        On Windows, asyncio closes it for good when one client resets while
        its connection is being accepted. Open connections are not affected.
        """
        try:
            listener = _bind(self._port)
        except OSError as exc:
            if not self._relisten_failed:
                logger.error("remote access cannot listen on port %s again yet (%s)",
                             self._port, exc)
            self._relisten_failed = True
            return
        config = self.config

        def create_protocol() -> asyncio.Protocol:
            return config.http_protocol_class(
                config=config, server_state=self.server_state, app_state=self.lifespan.state)

        # Drop the closed one: closing it again at shutdown can raise and leave
        # this one open.
        self.servers = [await asyncio.get_running_loop().create_server(
            create_protocol, sock=listener, backlog=config.backlog)]
        self._listener = listener
        self._relisten_failed = False
        logger.warning("remote access is listening on port %s again", self._port)

    @contextlib.contextmanager
    def capture_signals(self):
        # The desktop server in this process owns the signal handlers.
        yield


class RemoteAccessServer:
    """Own the remote listener; its failure must not stop the desktop backend."""

    def __init__(self, server: _RemoteServer, listener: socket.socket) -> None:
        self._server = server
        self._listener = listener
        self._task = asyncio.create_task(server.serve(sockets=[listener]))

    @classmethod
    def start(cls, config: RemoteAccessConfig,
              services: RemoteServices) -> "RemoteAccessServer | None":
        # Bind here: uvicorn exits the whole process when its own bind fails.
        try:
            listener = _bind(config.port)
        except OSError as exc:
            logger.error("remote access stays off: port %s is unavailable (%s)",
                         config.port, exc)
            return None
        server = _RemoteServer(uvicorn.Config(
            create_remote_app(config, services), log_level="info", access_log=False,
            proxy_headers=False, server_header=False, lifespan="off",
            ws="auto", ws_max_size=MAX_MESSAGE_BYTES,
            timeout_graceful_shutdown=3), listener)
        logger.warning("remote access enabled for %s on http://127.0.0.1:%s",
                       config.origin, config.port)
        return cls(server, listener)

    async def close(self) -> None:
        self._server.should_exit = True
        await asyncio.gather(self._task, return_exceptions=True)
        self._listener.close()


def main() -> None:
    code = generate_access_code()
    print("Access code (type this in the car; it is not stored anywhere):")
    print(f"  {code}")
    print("Add this line to .env:")
    print(f"  {CODE_HASH_ENV}={hash_access_code(code)}")


if __name__ == "__main__":
    main()

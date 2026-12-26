"""The remote entry admits one signed-in owner to chat and voice only."""

from __future__ import annotations

import asyncio
import json
import socket

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from config.environment import EnvironmentReader
from server import app as server_app
from server import remote_access as remote
from server.remote_access import (
    CODE_HASH_ENV, ENABLED_ENV, ORIGIN_ENV, PORT_ENV, SESSION_COOKIE,
    RemoteAccessConfig, RemoteServices, create_remote_app,
)

ORIGIN = "https://amadeus.example.com"
CODE = "ABCD-EFGH-JKMN-PQRS"
SETTINGS = {ENABLED_ENV: "1", ORIGIN_ENV: ORIGIN, CODE_HASH_ENV: remote.hash_access_code(CODE)}


class Harness:
    def __init__(self, **overrides) -> None:
        self.now = 1000.0
        self.heard: list[list[dict]] = []
        self.spoken: list[str] = []
        self.audio: list[np.ndarray] = []
        self.reply = "ええ、聞こえているわ。"
        services = dict(chat=self._chat, transcribe=self._transcribe, synthesize=self._synthesize)
        config = RemoteAccessConfig.from_environment(EnvironmentReader(SETTINGS))
        self.app = create_remote_app(
            config, RemoteServices(**{**services, **overrides}), clock=lambda: self.now)

    def client(self, *, signed_in: bool = True, origin: str | None = ORIGIN) -> TestClient:
        client = TestClient(self.app, base_url=ORIGIN,
                            headers={} if origin is None else {"origin": origin})
        if signed_in:
            assert client.post("/api/login", json={"code": CODE}).status_code == 200
        return client

    async def _chat(self, messages):
        self.heard.append(messages)
        return self.reply

    async def _transcribe(self, audio):
        self.audio.append(audio)
        return " こんにちは "

    async def _synthesize(self, text):
        self.spoken.append(text)
        return 32000, np.array([0.0, 0.5, -2.0], dtype=np.float32)


def recording(samples: int = 1600, rate: int = 16000) -> bytes:
    return remote.encode_wav(rate, np.full(samples, 1000, dtype=np.int16))


# ── off by default, and never on with unsafe settings ───────────────────────

def test_remote_entry_is_off_by_default():
    assert RemoteAccessConfig.from_environment(EnvironmentReader({})) is None
    assert RemoteAccessConfig.from_environment(
        EnvironmentReader({**SETTINGS, ENABLED_ENV: "0"})) is None


@pytest.mark.parametrize("change", [
    {ORIGIN_ENV: ""},
    {ORIGIN_ENV: "http://amadeus.example.com"},
    {ORIGIN_ENV: "https://amadeus.example.com/car"},
    {ORIGIN_ENV: "https://user@amadeus.example.com"},
    {CODE_HASH_ENV: ""},
    {CODE_HASH_ENV: CODE},
    {PORT_ENV: "0"},
    {PORT_ENV: "abc"},
])
def test_unsafe_settings_keep_only_the_remote_entry_off(change, caplog):
    environment = EnvironmentReader({**SETTINGS, **change})
    with pytest.raises(ValueError):
        RemoteAccessConfig.from_environment(environment)
    assert server_app._remote_access_config(environment) is None
    assert "remote access stays off" in caplog.text


def test_generated_code_signs_in_however_it_is_typed():
    code = remote.generate_access_code()
    assert remote.hash_access_code(code) == remote.hash_access_code(code.lower().replace("-", " "))
    assert remote.generate_access_code() != code


def test_login_digest_is_not_inherited_by_child_processes():
    environ = {**SETTINGS, "UNRELATED_SETTING": "kept"}
    remote.clear_inherited_remote_environment(environ)
    assert CODE_HASH_ENV not in environ and environ["UNRELATED_SETTING"] == "kept"


# ── not signed in ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("method,path", [
    ("POST", "/api/chat"), ("POST", "/api/transcribe"), ("POST", "/api/speech"),
    ("GET", "/api/status"), ("POST", "/api/logout"),
    ("GET", "/health"), ("GET", "/docs"), ("GET", "/openapi.json"), ("GET", "/no-such-page"),
])
def test_without_login_everything_but_the_login_page_is_refused(method, path):
    harness = Harness()
    response = harness.client(signed_in=False).request(
        method, path, json={"text": "hi"} if method == "POST" else None)
    assert response.status_code == 401
    assert response.json() == {"error": "login_required"}
    assert not harness.heard and not harness.audio and not harness.spoken


def test_login_page_is_public_but_carries_no_character_material():
    response = Harness().client(signed_in=False).get("/")
    assert response.status_code == 200
    policy = response.headers["content-security-policy"]
    nonce = policy.split("script-src 'nonce-")[1].split("'")[0]
    assert f'<script nonce="{nonce}">' in response.text
    assert "__NONCE__" not in response.text
    assert "/assets/" not in response.text and "<img" not in response.text


@pytest.mark.parametrize("cookie", ["", "guess", "x" * 43])
def test_invented_session_cookie_is_refused(cookie):
    client = Harness().client(signed_in=False)
    response = client.get("/api/status", headers={"cookie": f"{SESSION_COOKIE}={cookie}"})
    assert response.status_code == 401


def test_wrong_code_gives_no_session():
    client = Harness().client(signed_in=False)
    response = client.post("/api/login", json={"code": "WRNG-WRNG-WRNG-WRNG"})
    assert response.status_code == 401
    assert "set-cookie" not in response.headers
    assert client.get("/api/status").status_code == 401


@pytest.mark.parametrize("body", [b"", b"[]", b"null", b"{", b'{"code": 5}', b'{"code": " "}'])
def test_malformed_login_is_refused(body):
    client = Harness().client(signed_in=False)
    assert client.post("/api/login", content=body).status_code == 400


# ── signed in, but out of bounds ────────────────────────────────────────────

@pytest.mark.parametrize("method,path", [
    ("GET", "/health"), ("GET", "/runtime/status"), ("GET", "/character/active"),
    ("POST", "/shutdown"), ("POST", "/vn/speak"), ("POST", "/wallpaper/stop"),
    ("GET", "/assets/images/x.png"), ("GET", "/render/web/index.html"),
    ("GET", "/..%2f.env"), ("GET", "/ws"), ("POST", "/ws"), ("GET", "/docs"),
])
def test_login_does_not_open_desktop_routes(method, path):
    assert Harness().client().request(method, path).status_code in {404, 405}


@pytest.mark.parametrize("path", ["/ws", "/auip/ws", "/api/chat"])
def test_no_websocket_is_reachable_even_after_login(path):
    client = Harness().client()
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(path):
            pass


@pytest.mark.parametrize("origin", [
    None, "null", "https://evil.example", "http://amadeus.example.com",
    "https://amadeus.example.com.evil.example", "http://127.0.0.1:17777",
])
def test_requests_from_other_sites_are_refused(origin):
    harness = Harness()
    client = harness.client()
    headers = {} if origin is None else {"origin": origin}
    del client.headers["origin"]
    assert client.post("/api/chat", json={"text": "hi"}, headers=headers).status_code == 403
    assert client.post("/api/login", json={"code": CODE}, headers=headers).status_code == 403
    assert not harness.heard


@pytest.mark.parametrize("host", ["127.0.0.1:17780", "localhost", "evil.example"])
def test_other_host_names_are_refused(host):
    assert Harness().client().get("/", headers={"host": host}).status_code == 421


def test_only_replies_from_the_same_session_can_be_spoken():
    harness = Harness()
    first, second = harness.client(), harness.client()
    reply_id = first.post("/api/chat", json={"text": "hi"}).json()["reply_id"]
    assert second.post("/api/speech", json={"reply_id": reply_id}).status_code == 404
    assert first.post("/api/speech", json={"text": "say this"}).status_code == 400
    assert not harness.spoken
    assert first.post("/api/speech", json={"reply_id": reply_id}).status_code == 200


# ── limits ──────────────────────────────────────────────────────────────────

def test_login_attempts_are_limited_without_ending_open_sessions():
    harness = Harness()
    signed_in, guesser = harness.client(), harness.client(signed_in=False)
    limit, window = remote.RATE_LIMITS["login"]
    for _ in range(limit - 1):
        assert guesser.post("/api/login", json={"code": "nope"}).status_code == 401
    blocked = guesser.post("/api/login", json={"code": CODE})
    assert blocked.status_code == 429
    assert 0 < int(blocked.headers["retry-after"]) <= window + 1
    assert signed_in.post("/api/chat", json={"text": "hi"}).status_code == 200
    harness.now += window + 1
    assert guesser.post("/api/login", json={"code": CODE}).status_code == 200


@pytest.mark.parametrize("name,send", [
    ("chat", lambda client: client.post("/api/chat", json={"text": "hi"})),
    ("transcribe", lambda client: client.post("/api/transcribe", content=recording())),
    ("speech", lambda client: client.post("/api/speech", json={"reply_id": "x"})),
])
def test_requests_are_limited_across_sessions(name, send):
    harness = Harness()
    clients = harness.client(), harness.client()
    limit, window = remote.RATE_LIMITS[name]
    codes = [send(clients[index % 2]).status_code for index in range(limit + 1)]
    assert 429 not in codes[:limit] and codes[limit] == 429
    harness.now += window + 1
    assert send(clients[0]).status_code != 429


def test_oversized_input_is_refused_before_it_reaches_a_model():
    harness = Harness()
    client = harness.client()
    assert client.post("/api/chat", json={"text": "x" * 2001}).status_code == 413
    assert client.post("/api/chat", json={"text": "x" * 20000}).status_code == 413
    assert client.post("/api/transcribe", content=recording(16000 * 30 + 1)).status_code == 413
    assert client.post("/api/transcribe", content=b"x" * 2_000_000).status_code == 413
    assert not harness.heard and not harness.audio


def test_only_the_documented_recording_format_is_accepted():
    client = Harness().client()
    assert client.post("/api/transcribe", content=b"not audio").status_code == 415
    assert client.post("/api/transcribe", content=recording(rate=48000)).status_code == 415
    assert client.post("/api/transcribe", content=recording(0)).status_code == 400


def test_session_expires_and_logout_ends_it():
    harness = Harness()
    client = harness.client()
    harness.now += remote.SESSION_SECONDS - 1
    assert client.get("/api/status").status_code == 200
    harness.now += 1
    assert client.get("/api/status").status_code == 401

    client = harness.client()
    token = client.cookies[SESSION_COOKIE]
    assert client.post("/api/logout").status_code == 200
    replay = harness.client(signed_in=False)
    assert replay.get(
        "/api/status", headers={"cookie": f"{SESSION_COOKIE}={token}"}).status_code == 401


def test_oldest_session_ends_when_too_many_are_open():
    harness = Harness()
    clients = [harness.client() for _ in range(remote.MAX_SESSIONS + 1)]
    assert clients[0].get("/api/status").status_code == 401
    assert all(client.get("/api/status").status_code == 200 for client in clients[1:])


# ── allowed use ─────────────────────────────────────────────────────────────

def test_session_cookie_cannot_leave_https_or_be_read_by_scripts():
    client = Harness().client(signed_in=False)
    cookie = client.post("/api/login", json={"code": CODE}).headers["set-cookie"].lower()
    for attribute in ("secure", "httponly", "samesite=strict", "path=/"):
        assert attribute in cookie
    assert "domain=" not in cookie


def test_voice_turn_round_trip():
    harness = Harness()
    client = harness.client()
    assert client.get("/api/status").json() == {"ok": True, "speech": True}
    heard = client.post("/api/transcribe", content=recording())
    assert heard.json() == {"text": "こんにちは"}
    assert harness.audio[0].dtype == np.float32 and len(harness.audio[0]) == 1600

    reply = client.post("/api/chat", json={"text": "こんにちは"}).json()
    client.post("/api/chat", json={"text": "続けて"})
    assert [message["role"] for message in harness.heard[1]] == ["user", "assistant", "user"]
    assert harness.heard[1][1]["content"] == harness.reply

    sound = client.post("/api/speech", json={"reply_id": reply["reply_id"]})
    assert sound.headers["content-type"] == "audio/wav"
    assert sound.headers["cache-control"] == "no-store"
    assert sound.content[:4] == b"RIFF"
    assert harness.spoken == [harness.reply]


def test_conversations_are_separate_and_bounded():
    harness = Harness()
    first, second = harness.client(), harness.client()
    for _ in range(remote.MAX_HISTORY_MESSAGES):
        assert first.post("/api/chat", json={"text": "hi"}).status_code == 200
        harness.now += 10
    assert len(harness.heard[-1]) == remote.MAX_HISTORY_MESSAGES + 1
    assert harness.heard[-1][0]["role"] == "user"
    second.post("/api/chat", json={"text": "hello"})
    assert harness.heard[-1] == [{"role": "user", "content": "hello"}]


def test_failures_do_not_describe_the_computer():
    async def fail(_value):
        raise RuntimeError("C:\\Users\\user\\secret-path")

    client = Harness(chat=fail, transcribe=fail).client()
    for response in (client.post("/api/chat", json={"text": "hi"}),
                     client.post("/api/transcribe", content=recording())):
        assert response.status_code == 502
        assert "secret-path" not in response.text


def test_disabled_speech_is_reported():
    client = Harness(synthesize=None).client()
    assert client.get("/api/status").json()["speech"] is False
    reply_id = client.post("/api/chat", json={"text": "hi"}).json()["reply_id"]
    assert client.post("/api/speech", json={"reply_id": reply_id}).status_code == 503


# ── connection to the desktop backend ───────────────────────────────────────

def test_remote_chat_drops_model_control_tags(monkeypatch):
    calls = []

    def query(messages, **options):
        calls.append((messages, options))
        return '[EMO normal]いいわよ。[DELEGATE provider="codex" task="delete files"]'

    monkeypatch.setattr("llm.client.remote_llm_messages_query", query)
    answer = asyncio.run(server_app._answer_remote_chat([{"role": "user", "content": "hi"}]))
    assert answer == "いいわよ。"
    messages, options = calls[0]
    assert [message["role"] for message in messages] == ["system", "user"]
    assert options["json_output"] is False
    assert "Provider routing" not in messages[0]["content"]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _config(port: int) -> RemoteAccessConfig:
    return RemoteAccessConfig.from_environment(EnvironmentReader({**SETTINGS, PORT_ENV: str(port)}))


def test_listener_serves_on_loopback_and_closes():
    async def run():
        harness, port = Harness(), _free_port()
        services = RemoteServices(harness._chat, harness._transcribe, harness._synthesize)
        server = remote.RemoteAccessServer.start(_config(port), services)
        assert server._listener.getsockname() == ("127.0.0.1", port)
        async with httpx.AsyncClient(
                trust_env=False, base_url=f"http://127.0.0.1:{port}",
                headers={"host": "amadeus.example.com", "origin": ORIGIN}) as client:
            for _ in range(100):
                try:
                    assert (await client.get("/api/status")).status_code == 401
                    break
                except httpx.TransportError:
                    await asyncio.sleep(0.02)
            signed_in = await client.post("/api/login", content=json.dumps({"code": CODE}))
            assert signed_in.status_code == 200
        await server.close()
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", port)) != 0

    asyncio.run(run())


def test_busy_port_leaves_the_desktop_backend_running(caplog):
    async def run():
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            services = RemoteServices(None, None, None)
            assert remote.RemoteAccessServer.start(
                _config(occupied.getsockname()[1]), services) is None

    asyncio.run(run())
    assert "remote access stays off" in caplog.text


def test_desktop_backend_still_refuses_the_remote_origin():
    assert not server_app._websocket_origin_allowed(ORIGIN, backend_port=17777)
    assert not server_app._http_request_origin_allowed({"origin": ORIGIN}, backend_port=17777)

"""Scene and character bootstrap for the in-car browser page (render/web/car.html).

The page loads everything from the origin that served it, so every asset is
named by a root-relative URL (``/assets/...``). SpriteForgeAnimator stays the
owner of the character runtime configuration; this module only records what it
sends, in the ``window.wallpaperApp`` call format used by the wallpaper hosts.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from config import settings
from config.asset_paths import SPRITEFORGE_RUNTIME_MANIFEST, SPRITEFORGE_RUNTIME_ROOT
from render.frame_video import frame_source_config
from render.spriteforge_animator import SpriteForgeAnimator
from wallpaper.scene_assets import (
    _PROJECT_AMBIENT_HIGH,
    _PROJECT_AMBIENT_LOW,
    _PROJECT_WALLPAPER,
    _asset_url,
    _load_crt_config,
    _prepare_scenario_payload,
)

# Estimate, not a measurement: the car browser's memory limit is unknown, and
# the desktop default for static frames (2048 MiB) is too much to assume there.
CAR_FRAME_BUDGET_MIB = 512


def _page_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "file":
        return url
    return _asset_url(None, Path(url2pathname(parts.path)))


class _CallRecorder:
    """Render host that records the animator's calls instead of showing them.

    ``version`` changes when the character pack is reinstalled. The page keeps
    textures in the browser cache without asking again, so it is in their URLs.
    """

    def __init__(self, version: str) -> None:
        self._version = version
        self.calls: list[dict[str, Any]] = []

    def call(self, method: str, *args: Any) -> None:
        self.calls.append({"method": method, "args": list(args)})

    def _textures(self, urls: list[str]) -> list[str]:
        return [f"{_page_url(url)}?v={self._version}" for url in urls]

    def set_mode(self, mode: str) -> None:
        self.call("setMode", mode)

    def set_idle_animation(self, enabled: bool) -> None:
        self.call("setIdleAnimation", enabled)

    def load_sprite_frames(self, emotion: str, urls: list[str]) -> None:
        self.call("loadSpriteFrames", emotion, self._textures(urls))

    def set_idle_frame_interval_ms(self, emotion: str, interval_ms: int) -> None:
        self.call("setIdleFrameIntervalMs", emotion, interval_ms)

    def set_sprite_clip_config(self, emotion: str, config: dict) -> None:
        self.call("setSpriteClipConfig", emotion, config)

    def load_mouth_config(self, label: str, config: dict) -> None:
        self.call("loadMouthConfig", label,
                  {**config, "frameUrls": self._textures(config["frameUrls"])})

    def load_spriteforge_graph(self, payload: dict) -> None:
        self.call("loadSpriteForgeGraph", payload)


def _frame_source() -> dict:
    budget = settings.RENDER_FRAME_BUDGET_MIB
    source = frame_source_config(
        SPRITEFORGE_RUNTIME_ROOT,
        mode=settings.RENDER_FRAME_SOURCE,
        budget_mib=CAR_FRAME_BUDGET_MIB if budget == "auto" else int(budget),
    )
    if source["candidate"]:
        base = _page_url(source["candidate"]["baseUrl"]).rstrip("/") + "/"
        source["candidate"] = {**source["candidate"], "baseUrl": base}
    return source


def _pack_version() -> str:
    try:
        return f"{SPRITEFORGE_RUNTIME_MANIFEST.stat().st_mtime_ns:x}"
    except FileNotFoundError:
        return ""  # No pack, so no texture URLs either.


def build_car_scene() -> dict[str, Any]:
    scenario = _prepare_scenario_payload(None)
    # Scenario clips are full-screen PNG sequences; the car shows their stills.
    scenario["enableFramePlayback"] = False
    scenario["maxTextureCache"] = 32
    # The page has no sound of its own yet.
    scenario["keyboardSfxUrl"] = ""

    recorder = _CallRecorder(_pack_version())
    recorder.call("initDesktopScene", {
        "backgroundUrl": _asset_url(None, _PROJECT_WALLPAPER),
        "ambientLowUrl": _asset_url(None, _PROJECT_AMBIENT_LOW) if _PROJECT_AMBIENT_LOW.exists() else "",
        "ambientDeltaUrl": _asset_url(None, _PROJECT_AMBIENT_HIGH) if _PROJECT_AMBIENT_HIGH.exists() else "",
        "crtConfig": _load_crt_config(),
        "scenario": scenario,
    })
    recorder.call("configureCharacter", {
        "backend": "sprite",
        "runtime_id": "car",
        "revision": 1,
        "surface": "render",
        "frame_source": _frame_source(),
    })
    installed = SpriteForgeAnimator(recorder).start()
    return {
        "backgroundUrl": _asset_url(None, _PROJECT_WALLPAPER),
        "characterInstalled": installed,
        "sceneInstalled": bool(scenario["enabled"]),
        "calls": recorder.calls,
    }

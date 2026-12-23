"""The in-car page must work from whatever origin serves it."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from render import car_scene, spriteforge_animator
from wallpaper import scene_assets

ROOT = Path(__file__).resolve().parents[1]
MINIMAL_PACK = ROOT / "examples" / "character-pack-minimal"


def _urls(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _urls(item)
    elif isinstance(value, list):
        for item in value:
            yield from _urls(item)
    elif isinstance(value, str) and ("/" in value) and value.split("?")[0].endswith((".png", ".ktx2", "/")):
        yield value


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    """A scenario pack inside a stand-in project root."""
    runtime = tmp_path / "assets" / "scenarios" / "runtime"
    runtime.mkdir(parents=True)
    (runtime / "desk one.png").write_bytes(b"png")
    (runtime / "scenario_backplate.png").write_bytes(b"png")
    (runtime / "scenario_graph.json").write_text(json.dumps({
        "nodes": [{"id": "desk", "label": "desk", "resource": "desk one.png"}], "edges": [],
    }), encoding="utf-8")
    monkeypatch.setattr(scene_assets, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(scene_assets, "_RUNTIME_SCENARIOS", runtime)
    monkeypatch.setattr(scene_assets, "_PROJECT_KEYBOARD_SFX", tmp_path / "none.wav")
    return tmp_path


def test_scenario_urls_follow_the_page_origin_or_the_loopback_port(scenario):
    page = scene_assets._prepare_scenario_payload(None)
    assert page["resources"]["desk"]["url"] == "/assets/scenarios/runtime/desk%20one.png"
    assert page["backplateUrl"] == "/assets/scenarios/runtime/scenario_backplate.png"

    desktop = scene_assets._prepare_scenario_payload(17777)
    assert desktop["backplateUrl"] == (
        "http://127.0.0.1:17777/assets/scenarios/runtime/scenario_backplate.png")


def test_installed_character_is_named_only_by_root_relative_urls(tmp_path, monkeypatch):
    monkeypatch.setattr(scene_assets, "_RUNTIME_SCENARIOS", tmp_path / "none")
    monkeypatch.setattr(scene_assets, "_SCENARIO_SOURCE_ROOT", tmp_path / "none")
    monkeypatch.setattr(spriteforge_animator, "SPRITEFORGE_RUNTIME_ROOT", MINIMAL_PACK)
    monkeypatch.setattr(car_scene, "_pack_version", lambda: "pack1")
    scene = car_scene.build_car_scene()

    assert scene["characterInstalled"] is True
    text = json.dumps(scene)
    assert "127.0.0.1" not in text and "localhost" not in text and "file:" not in text
    urls = list(_urls(scene))
    assert "/examples/character-pack-minimal/textures/placeholder.ktx2?v=pack1" in urls
    assert all(url.startswith("/") for url in urls)

    # Clips must be registered before the graph starts playing its root node.
    methods = [call["method"] for call in scene["calls"]]
    assert methods[0] == "initDesktopScene"
    assert methods[-1] == "loadSpriteForgeGraph"
    assert methods.index("configureCharacter") < methods.index("loadSpriteFrames")


def test_scene_still_loads_without_optional_packs(tmp_path, monkeypatch):
    monkeypatch.setattr(spriteforge_animator, "SPRITEFORGE_RUNTIME_ROOT", tmp_path)
    monkeypatch.setattr(scene_assets, "_RUNTIME_SCENARIOS", tmp_path / "none")
    monkeypatch.setattr(scene_assets, "_SCENARIO_SOURCE_ROOT", tmp_path / "none")
    scene = car_scene.build_car_scene()

    assert (scene["characterInstalled"], scene["sceneInstalled"]) == (False, False)
    assert [call["method"] for call in scene["calls"]] == ["initDesktopScene", "configureCharacter"]
    assert (ROOT / scene["backgroundUrl"].lstrip("/")).is_file()


def test_video_candidate_is_served_from_the_page_origin(tmp_path, monkeypatch):
    video = ROOT / "assets" / "spriteforge" / "runtime" / "kurisu" / "video"
    monkeypatch.setattr(car_scene, "frame_source_config", lambda *args, **kwargs: {
        "candidate": {"baseUrl": video.as_uri() + "/", "pack": {}}, "reason": "video_pack_available"})
    assert car_scene._frame_source()["candidate"]["baseUrl"] == (
        "/assets/spriteforge/runtime/kurisu/video/")


def test_page_does_not_name_a_local_address():
    for name in ("car.html", "car.js", "car.css"):
        source = (ROOT / "render" / "web" / name).read_text(encoding="utf-8")
        assert "127.0.0.1" not in source and "localhost" not in source

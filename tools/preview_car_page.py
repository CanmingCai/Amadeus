"""Preview the in-car page on this computer, without the backend.

    python tools/preview_car_page.py

Loopback only. Opening the page from the car needs the authenticated remote
entry; this server must not be exposed or tunnelled.
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from render.car_scene import build_car_scene  # noqa: E402
from render.server import AssetServer  # noqa: E402


def main() -> None:
    server = AssetServer(ROOT, start_port=17800)
    server.set_dynamic_route("/car/scene.json", build_car_scene)
    port = server.start()
    print(f"http://127.0.0.1:{port}/render/web/car.html  (Ctrl+C to stop)", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.stop()


if __name__ == "__main__":
    main()

"""Independent browser consumer for a generated CAD pair; not a product UI."""

from __future__ import annotations

import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
from threading import Thread
from urllib.parse import unquote, urlparse

from playwright.sync_api import sync_playwright


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pair", type=Path, help="Directory containing pair.json")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--chromium", default=shutil.which("chromium") or shutil.which("google-chrome"))
    args = parser.parse_args()
    pair = args.pair.resolve()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    browser_dir = Path(__file__).resolve().parent / "browser"
    if not (browser_dir / "node_modules/three").is_dir():
        parser.error("Run npm ci --prefix tests/browser before this check")
    paths = [pair / name for name in ("a-countersink/model.glb", "b-counterbore/model.glb", "diff/removed/model.glb")]
    validation = subprocess.run(["node", str(browser_dir / "validate.mjs"), *map(str, paths)],
                                check=True, capture_output=True, text=True)
    gltf_results = json.loads(validation.stdout)

    class Handler(SimpleHTTPRequestHandler):
        def translate_path(self, path):
            decoded = unquote(urlparse(path).path)
            if decoded.startswith("/samples/"):
                base, relative = pair, decoded[len("/samples/"):]
            else:
                base, relative = browser_dir, decoded.lstrip("/") or "smoke.html"
            target = (base / relative).resolve()
            if not target.is_relative_to(base):
                return str(base / "__not_found__")
            return str(target)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(browser_dir)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=args.chromium,
                args=["--no-sandbox", "--enable-unsafe-swiftshader", "--use-angle=swiftshader"])
            page = browser.new_page(viewport={"width": 1400, "height": 850}, device_scale_factor=1)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="networkidle")
            page.wait_for_function("window.smokeReady || window.smokeFailure", timeout=30000)
            failure = page.evaluate("window.smokeFailure || null")
            assert failure is None, failure
            assert not errors, errors
            evidence = page.evaluate("window.evidence")
            before = page.evaluate("window.cameraPosition()")
            canvas = page.locator("canvas").bounding_box()
            page.mouse.move(canvas["x"] + 680, canvas["y"] + 240)
            page.mouse.down()
            page.mouse.move(canvas["x"] + 730, canvas["y"] + 250, steps=10)
            page.mouse.up()
            after = page.evaluate("window.cameraPosition()")
            assert max(abs(a - b) for a, b in zip(before, after)) > 0.001, "Orbit drag did not rotate the camera"
            target = page.evaluate("window.coneScreenPoint()")
            page.mouse.click(target["x"], target["y"])
            reference = page.evaluate("window.pointerReference")
            assert reference == evidence["picks"][0]["reference"], f"Screen pointer hit wrong face: {reference}"
            evidence["orbit_drag"] = {"camera_before": before, "camera_after": after}
            evidence["screen_pointer_reference"] = reference
            evidence["gltf_validation"] = gltf_results
            evidence["browser_version"] = browser.version
            page.screenshot(path=str(output / "pair.png"), full_page=True)
            (output / "browser-report.json").write_text(json.dumps(evidence, indent=2) + "\n")
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print(json.dumps({"result": "passed", "report": str(output / "browser-report.json"),
                      "screenshot": str(output / "pair.png")}, indent=2))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Exercise the three right tools and real multipart H2C archives on loopback."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile

from playwright.sync_api import expect, sync_playwright

from multipart_review_browser import button, cad, scenario
from multipart_source_release_workbench import LoopbackWorkbench, ROOT, STL_SHA256


def invalid_bounds(browser, url, report):
    session = report["session"]
    preview = report["preview_ids"][1]
    context = browser.new_context(base_url=url, viewport={"width": 1460, "height": 900})
    try:
        # Deliver a valid digest for inconsistent bounds to exercise the semantic check in the viewer.
        prefix = f"/v1/previews/{preview}/artifacts/geometry-index.json"
        original = context.request.get(prefix)
        assert original.ok
        index = original.json()
        index["faces"][0]["description"]["bbox_mm"]["min"][0] -= 12
        body = json.dumps(index).encode()
        digest = sha256(body).hexdigest()

        def catalog(route):
            response = route.fetch()
            versions = response.json()
            target = next(item for item in versions if item["id"] == preview)
            artifact = next(item for item in target["snapshot"]["artifacts"] if item["name"] == "geometry-index.json")
            artifact.update(sha256=digest, byte_length=len(body))
            route.fulfill(response=response, json=versions)

        page = context.new_page()
        page.route(f"**/v1/sessions/{session}/previews", catalog)
        page.route(f"**{prefix}", lambda route: route.fulfill(content_type="application/json", body=body))
        page.goto(f"/?session={session}")
        button(page, "打开预览 fixture-v2").click()
        model = page.locator(f"#viewer-model-{preview}")
        expect(model.locator(".model-stage")).to_have_attribute("data-state", "ready")
        cad.choose(page, "添加控件", "爆炸预览")
        panel = page.get_by_role("region", name="爆炸预览", exact=True)
        expect(panel.get_by_role("slider")).to_be_disabled()
        expect(panel.get_by_text("此模型的零件归属或包围盒无法验证", exact=True)).to_be_visible()
        expect(model.locator(".model-canvas")).to_have_attribute("data-explosion", "0")
        expect(button(page.get_by_role("toolbar"), "测量")).to_be_enabled()
        assert context.request.get(prefix).body() == original.body()
    finally:
        context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    args.output.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix="marker-explosion-") as scratch, sync_playwright() as pw:
        workspace = Path(scratch)
        fixture = workspace / "fixture"
        subprocess.run([os.environ["MARKER_CAD_PYTHON"], "-m", "cad_samples.multipart_fixture", "--base-height", "4",
                        "--output", fixture], cwd=ROOT, check=True)
        deploy = LoopbackWorkbench(workspace / "data", args.output, args.bin_dir, args.web_dir)
        browser = pw.chromium.launch(executable_path=args.chromium, args=["--use-angle=swiftshader",
            "--enable-unsafe-swiftshader", "--disable-dev-shm-usage", "--no-proxy-server"])
        try:
            expect.set_options(timeout=15_000)
            report = scenario(browser, deploy, args.output, fixture, explosion=True)
            assert report["original_stl_sha256"] == STL_SHA256
            invalid_bounds(browser, deploy.url, report)
            report["explosion"]["archive_bounds_mismatch_disabled"] = True
            (args.output / "explosion-browser.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        except Exception:
            for context in browser.contexts:
                for page in context.pages:
                    page.screenshot(path=args.output / "explosion-failure.jpg", type="jpeg", quality=75)
            raise
        finally:
            browser.close()
            deploy.stop()


if __name__ == "__main__":
    main()

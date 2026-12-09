"""Import a trusted public CAD export and measure it after opening and restart."""
import argparse
from importlib import import_module
import json
from pathlib import Path
import subprocess
from urllib.request import urlopen
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from cad_samples.multipart_fixture.__main__ import build
from single_host_deployment import Deployment, LAUNCHER, record_web_crypto, result, secure_model

cad = import_module("check-cad-review")
measure = import_module("check-measurement-toolbar")


def inspect(browser, url, receipt, output, label):
    context = browser.new_context(base_url=url, viewport={"width": 1560, "height": 980})
    try:
        record_web_crypto(context)
        page = context.new_page()
        page.goto("/")
        catalog = result(page.request.get("/workbench-sessions.json"))
        assert catalog["sessions"] == [{"id": receipt["session"], "name": "公开双工件导入", "fixtureReplay": False}]
        preview = result(page.request.get(f"/v1/previews/{receipt['preview']}"))
        assert preview["session_id"] == receipt["session"] and preview["source_commit_id"]
        cad.button(page, "打开预览 fixture-v1").click()
        digest = next(row["sha256"] for row in preview["snapshot"]["artifacts"] if row["name"] == "model.glb")
        secure_model(page, page.locator(f"#viewer-model-{preview['id']}"), preview["id"], digest)
        cad.button(cad.focused(page), "顶视图").click()
        cad.choose(page, "测量", "孔径")
        point = measure.project(page, (16, 0, 6), longest_mm=38)
        page.mouse.move(*point)
        expect(measure.model(page)).to_have_attribute("data-hover-kind", "edge")
        circle = cad.response_to(page, "measure_circle", lambda: page.mouse.click(*point))
        assert circle["status"] == "measured" and abs(circle["diameter_mm"] - 6.0) < 1e-7, circle
        expect(cad.focused(page).get_by_label("测量读数")).to_contain_text("Ø6.00 mm")
        page.screenshot(path=output / f"{label}.png")
        return {"preview": preview["id"], "source_commit": preview["source_commit_id"],
                "model_sha256": digest, "diameter_mm": circle["diameter_mm"]}
    finally:
        context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch-parent", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="hxi-", dir=args.scratch_parent) as directory, sync_playwright() as pw:
        root = Path(directory)
        build(root / "export")
        deploy = Deployment(root / "data", args.output)
        deploy.env.pop("MARKER_SCRIPTED_REPLAY", None)
        browser = pw.chromium.launch(executable_path="/usr/bin/chromium", args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        try:
            url = deploy.start("first")
            with urlopen(url + "/workbench-sessions.json") as response:
                assert json.load(response)["sessions"] == []
            def import_snapshot(version, *extra, check=True):
                return subprocess.run([LAUNCHER, "import", f"export/{version}", "--source", "export/source",
                                       "--name", "公开双工件导入", *extra],
                                      cwd=root, env={**deploy.env, "MARKER_URL": url},
                                      capture_output=True, text=True, check=check, timeout=75)
            rejected = import_snapshot("fixture-v2", check=False)
            assert rejected.returncode and "explicit --session and --base" in rejected.stderr
            receipt = json.loads(import_snapshot("fixture-v1").stdout)
            initial = inspect(browser, url, receipt, args.output, "opened")
            deploy.stop()
            url = deploy.start("restarted")
            restored = inspect(browser, url, receipt, args.output, "reopened")
            assert initial == restored
            successor = json.loads(import_snapshot("fixture-v2", "--session", receipt["session"],
                                                   "--base", receipt["preview"]).stdout)
            assert successor["session"] == receipt["session"] and successor["preview"] != receipt["preview"]
            with urlopen(url + "/workbench-sessions.json") as response:
                assert len(json.load(response)["sessions"]) == 1
            (args.output / "snapshot-import.json").write_text(json.dumps(
                {"status": "passed", "opened": initial, "reopened": restored,
                 "derived_import_requires_explicit_base": True, "derived": successor}, indent=2) + "\n")
        finally:
            browser.close()
            deploy.stop()


if __name__ == "__main__":
    main()

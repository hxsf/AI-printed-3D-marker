"""Verify public replay and multipart highlights in one production workbench."""
import argparse
import hashlib
from importlib import import_module
import json
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from scripted_replay_workbench import scenario
from single_host_deployment import Deployment, record_web_crypto

cad = import_module("check-cad-review")
seed = import_module("seed-multipart")
fixture = import_module("cad_samples.multipart_fixture.__main__")


def multipart(page, url, sample, output):
    sid, (_, candidate) = seed.seed(url, sample)
    page.goto(f"{url}/?session={sid}")
    cad.button(page, "打开预览 fixture-v2").click()
    ordinary = page.get_by_role("tab", name="模型 · fixture-assembly · fixture-v2", exact=True)
    ordinary.click()
    cad.choose(page, "添加控件", "变更审查")
    panel = page.get_by_role("region", name="变更审查", exact=True)
    expect(panel.locator(".diff-change strong")).to_have_text(["修改 · left", "修改 · right"])
    highlighted = {}
    for part, ordinal in (("left", 2), ("right", 3)):
        row = panel.locator(".diff-change").filter(has_text=f"修改 · {part}")
        target = row.get_by_role("button", name="新增", exact=False)
        artifact = f"diff/solid-difference-{ordinal}/added/model.glb"
        path = f"/v1/previews/{candidate['id']}/artifacts/{artifact}"
        with page.expect_response(lambda response: response.url == url + path and response.ok) as loaded:
            target.click()
        expect(target).to_have_attribute("aria-pressed", "true")
        expect(panel.get_by_role("button", pressed=True)).to_have_count(1)
        expect(cad.focused(page).get_by_text("已显示归档 CAD 变更", exact=True)).to_be_visible()
        digest = hashlib.sha256(loaded.value.body()).hexdigest()
        expected = next(item["sha256"] for item in candidate["snapshot"]["artifacts"] if item["name"] == artifact)
        assert digest == expected
        highlighted[part] = {"path": path, "sha256": digest}
        page.screenshot(path=output / f"highlight-{part}.png")
    assert highlighted["left"]["sha256"] != highlighted["right"]["sha256"]
    ordinary.click()
    expect(cad.focused(page).get_by_text("已显示归档 CAD 变更", exact=True)).to_have_count(0)
    return {"preview_id": candidate["id"], "highlights": highlighted}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--scratch-parent", type=Path, default=Path.cwd())
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hxc-", dir=args.scratch_parent) as scratch:
        root = Path(scratch)
        sample = root / "fixture"
        fixture.build(sample, case="both")
        deploy = Deployment(root / "data", args.output)
        deploy.env["MARKER_SCRIPTED_REPLAY"] = "1"
        try:
            url = deploy.start("combined")
            assert urlsplit(url).hostname == "127.0.0.1" and urlsplit(url).port != 5173
            deploy.seed(url)
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path="/usr/bin/chromium", args=[
                    "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
                ])
                context = browser.new_context(base_url=url, viewport={"width": 1560, "height": 980})
                record_web_crypto(context)
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                replay = scenario(page, deploy, args.output, smoke_only=True)
                diff = multipart(page, url, sample, args.output)
                assert not errors, errors
                report = {"status": "passed", "origin": url, "browser": browser.version,
                          "single_api_pid": deploy.process.pid, "replay": replay, "multipart": diff}
                browser.close()
        finally:
            deploy.stop()
    (args.output / "combined.json").write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()

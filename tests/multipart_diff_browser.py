"""Exercise archived multi-part differences through the real workbench."""
import argparse
import hashlib
from importlib import import_module
import json
from pathlib import Path
import re
from shutil import copytree
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from multipart_source_release_workbench import LoopbackWorkbench

cad = import_module("check-cad-review")
seed = import_module("seed-multipart")


def unknown_part(source, target):
    copytree(source, target)
    folder = target / "fixture-v2"
    report_path = folder / "diff/diff.json"
    report = json.loads(report_path.read_bytes())
    report["changes"][0]["part_id"] = "unknown"
    report_path.write_text(json.dumps(report))
    manifest_path = folder / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    data = report_path.read_bytes()
    manifest["artifacts"]["diff/diff.json"] = {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
    manifest_path.write_text(json.dumps(manifest))


def check(browser, args, root, fixture, parts):
    db = root / (fixture.name + "-db")
    deploy = LoopbackWorkbench(db, root, args.bin_dir, args.web_dir)
    try:
        url = deploy.start(fixture.name)
        sid, (_, candidate) = seed.seed(url, fixture)
        page = browser.new_page(viewport={"width": 1560, "height": 980})
        try:
            page.goto(f"{url}/?session={sid}")
            cad.button(page, "打开预览 fixture-v2").click()
            ordinary = page.get_by_role("tab", name="模型 · fixture-assembly · fixture-v2", exact=True)
            ordinary.click()
            cad.choose(page, "添加控件", "变更审查")
            panel = page.get_by_role("region", name="变更审查", exact=True)
            if not parts:
                expect(panel.get_by_role("alert")).to_contain_text("无法读取归档差异")
                expect(panel.locator(".diff-change")).to_have_count(0)
                return
            expect(panel.locator(".diff-change strong")).to_have_text([f"修改 · {p}" for p in parts])
            for part, ordinal, x_bounds in (("left", 2, "X 5.00–13.00"), ("right", 3, "X 26.00–34.00")):
                if part not in parts:
                    continue
                row = panel.locator(".diff-change").filter(has_text=f"修改 · {part}")
                expect(row).to_contain_text(x_bounds)
                item = row.get_by_role("button", name=re.compile("新增"))
                expected = f"/v1/previews/{candidate['id']}/artifacts/diff/solid-difference-{ordinal}/added/model.glb"
                with page.expect_response(lambda response: response.url.endswith(expected) and response.ok):
                    item.click()
                expect(item).to_have_attribute("aria-pressed", "true")
                expect(panel.get_by_role("button", pressed=True)).to_have_count(1)
                expect(cad.focused(page).get_by_text("已显示归档 CAD 变更", exact=True)).to_be_visible()
            ordinary.click()
            expect(cad.focused(page).get_by_text("已显示归档 CAD 变更", exact=True)).to_have_count(0)
        finally:
            page.close()
    finally:
        deploy.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("r1", "both", "bin-dir", "web-dir"):
        parser.add_argument("--" + argument, type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory() as directory, sync_playwright() as pw:
        root = Path(directory)
        browser = pw.chromium.launch(executable_path="/usr/bin/chromium", args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
        ])
        bad = root / "unassigned"
        unknown_part(args.both, bad)
        check(browser, args, root, args.r1, ["left"])
        check(browser, args, root, args.both, ["left", "right"])
        check(browser, args, root, bad, [])
        browser.close()
    print("Multipart diff: R1, independently selectable regions, and unknown ownership passed.")


if __name__ == "__main__":
    main()

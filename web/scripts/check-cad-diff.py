#!/usr/bin/env python3
"""Check archived CAD change regions and paired sections through the workbench."""
import argparse
import base64
import json
from importlib import import_module
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
m2 = import_module("check-m2-workbench")
cad, button, choose = m2.cad, m2.button, m2.choose
B = m2.review.B


def request(api, root, path, data=None):
    reply = api.get(root + path) if data is None else api.post(root + path, data=data)
    assert reply.ok, (reply.status, reply.text())
    return reply.json()


def import_remeshed_b(api, root, session_path, base, output):
    from cad_samples.generate import archive_source, artifacts, build_snapshot, compare, write_json

    output.mkdir()
    source_hash = archive_source(output)
    variant = "b-counterbore"
    after = output / variant
    manifest = build_snapshot(output, variant, source_hash, 0.12, 0.30,
                              base_preview_id=base["cad_identity"]["preview_id"])
    before = ROOT / "artifacts/cad-sample" / variant
    report = compare(before, after, after / "diff")
    assert report["changes"] == []
    assert report["after"]["geometry_sha256"] == report["before"]["geometry_sha256"]
    manifest["artifacts"] = artifacts(after)
    write_json(after / "manifest.json", manifest)
    original_glb = next(artifact for artifact in base["snapshot"]["artifacts"] if artifact["name"] == "model.glb")
    assert manifest["artifacts"]["model.glb"]["sha256"] != original_glb["sha256"]
    session = request(api, root, session_path)
    label = "验收 · 同一 B 几何重新网格化"
    attempt = request(api, root, session_path + "/attempts", {
        "expected_input_revision": session["input_revision"], "base_preview_id": base["id"], "goal": label,
    })

    def encoded(path):
        return base64.b64encode(path.read_bytes()).decode()

    new_preview = request(api, root, f"/v1/attempts/{attempt['id']}/previews", {
        "input_revision": attempt["input_revision"], "complete": True, "snapshot": {
            "manifest_base64": encoded(after / "manifest.json"),
            "artifacts": {name: encoded(after / name) for name in manifest["artifacts"]},
            "source_files": {str(path.relative_to(output / "source")): encoded(path)
                             for path in (output / "source").rglob("*") if path.is_file()},
        },
    })
    return label, new_preview


def check(browser, url, output, fixture):
    page = browser.new_page(viewport={"width": 1700, "height": 1000})
    page.set_default_timeout(22000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url)
    parsed = urlsplit(page.url)
    root = f"{parsed.scheme}://{parsed.netloc}"
    api = page.request
    base = request(api, root, f"/v1/previews/{fixture['base_preview_id']}")
    winner = request(api, root, f"/v1/previews/{fixture['winning_preview_id']}")
    session_path = f"/v1/sessions/{base['session_id']}"
    messages = request(api, root, session_path + "/messages")
    annotation = next(message for message in messages if message["id"] == fixture["source_message_id"])
    attachment_text = annotation["attachments"][0]["source"]["annotation"]["text"]
    turn = page.get_by_role("article", name="已发送消息").filter(has_text=attachment_text)
    expect(turn).to_have_count(1)

    panel = page.get_by_role("region", name="变更审查")
    listing = panel.get_by_label("CAD 变更列表")
    winner_name = "候选 · 孔深 2.4 mm"
    candidate_card = turn.locator(".sample-edit-attempt").filter(has_text=winner_name)
    page.route(f"**/v1/previews/{winner['id']}/artifacts/diff/diff.json",
               lambda route: route.fulfill(status=503, body="test: diff report unavailable"), times=1)
    button(candidate_card, "审查变更").click()
    expect(panel.get_by_role("alert")).to_contain_text("无法读取归档差异")
    expect(listing).to_have_count(0)
    button(panel, "重试").click()
    removal = listing.get_by_role("button", name="删除 17.643 mm³")
    expect(removal).to_be_visible()
    expect(listing.get_by_role("button")).to_have_count(1)
    assert winner["base_preview_id"] == base["id"]

    overlay_path = f"/v1/previews/{winner['id']}/artifacts/diff/removed/model.glb"
    page.route(f"**{overlay_path}", lambda route: route.fulfill(status=200, body=b"not a CAD region"), times=1)
    removal.click()
    removed_view = cad.focused(page).locator(".model-canvas")
    expect(removed_view).to_have_attribute("data-preview-id", base["id"])
    expect(cad.focused(page).get_by_role("alert")).to_contain_text("下载资产与归档摘要不符")
    expect(removed_view).not_to_have_attribute("data-diff-side", "removed")
    with page.expect_response(lambda response: response.url.endswith(overlay_path) and response.ok) as region_response:
        button(cad.focused(page), "重试").click()
    expect(removed_view).to_have_attribute("data-diff-side", "removed")
    face_meshes = int(removed_view.get_attribute("data-diff-meshes"))
    assert face_meshes > 0
    page.screenshot(path=output / "cad-diff-removed.png")

    requests = []
    replies = []

    def listen(response):
        if response.url.endswith("/cad-review") and response.request.method == "POST" and response.ok:
            body = response.request.post_data_json
            if body.get("operation") == "section" and str(body.get("section_id", "")).startswith("diff-section-"):
                requests.append(body)
                replies.append(response.json())

    page.on("response", listen)
    button(panel, "并排精确剖面").click()
    old_section = page.get_by_role("region", name="基准剖面")
    new_section = page.get_by_role("region", name="候选剖面")
    expect(old_section.get_by_text("实测孔深 1.80 mm")).to_be_visible()
    expect(new_section.get_by_text("实测孔深 2.40 mm")).to_be_visible()
    old_drawing = cad.drawing(old_section)
    new_drawing = cad.drawing(new_section)
    assert old_drawing.get_attribute("viewBox") == new_drawing.get_attribute("viewBox")
    assert len(requests) == 2 and requests[0] == requests[1]
    assert requests[0]["origin_mm"] == [0, 18, 0] and requests[0]["normal"] == [0, -1, 0]
    assert {reply["preview_id"] for reply in replies} == {base["id"], winner["id"]}
    expect(old_drawing.locator("polyline[data-measured]")).to_have_count(1)
    expect(new_drawing.locator("polyline[data-measured]")).to_have_count(1)
    flip = button(cad.focused(page), "翻转剖面观察方向")
    flip.click()
    expect(old_drawing).to_have_attribute("data-observation-flipped", "true")
    expect(new_drawing).to_have_attribute("data-observation-flipped", "true")
    flip.click()
    page.screenshot(path=output / "cad-diff-paired-sections.png")

    cad.focus_model(page, winner_name)
    expect(cad.focused(page).locator(".model-canvas")).not_to_have_attribute("data-diff-side", "removed")
    cad.focus_model(page, m2.review.A)
    expect(panel.get_by_text("此版本没有基准预览")).to_be_visible()
    expect(listing).to_have_count(0)
    button(page.locator(".turn").filter(has_text="查看一个安装孔改为平底沉孔后的模型"), f"打开预览 {B}").click()
    cad.focus_model(page, B)
    expect(panel.get_by_text("此版本没有可核对的归档差异")).to_be_visible()
    expect(cad.focused(page).locator(".model-canvas")).not_to_have_attribute("data-diff-side", "removed")

    add_depth = 1.2
    turn.get_by_role("spinbutton", name="孔深（mm）").fill(str(add_depth))
    added_attempt = m2.request_from_click(page, "/sample-recess-edits", lambda: button(turn, "构建候选").click())
    added_name = "候选 · 孔深 1.2 mm"
    added_card = turn.locator(".sample-edit-attempt").filter(has_text=added_name)
    expect(button(added_card, "审查变更")).to_be_visible(timeout=100000)
    button(added_card, "审查变更").click()
    addition = listing.get_by_role("button", name="新增 17.643 mm³")
    expect(addition).to_be_visible()
    expect(listing.get_by_role("button")).to_have_count(1)
    addition.click()
    added_preview_id = request(api, root, session_path)["current_preview_id"]
    added = request(api, root, f"/v1/previews/{added_preview_id}")
    assert added["attempt_id"] == added_attempt["id"]
    added_view = cad.focused(page).locator(".model-canvas")
    expect(added_view).to_have_attribute("data-preview-id", added_preview_id)
    expect(added_view).to_have_attribute("data-diff-side", "added")
    added_meshes = int(added_view.get_attribute("data-diff-meshes"))
    assert added_meshes > 0
    page.screenshot(path=output / "cad-diff-added.png")

    with TemporaryDirectory(prefix="marker-remesh-") as scratch:
        goal, remeshed = import_remeshed_b(api, root, session_path, base, Path(scratch) / "candidate")
    remesh_turn = page.locator(".turn").filter(has_text=goal)
    button(remesh_turn, f"打开预览 {B}").click()
    expect(panel.get_by_text("CAD 内核未检出实体变化")).to_be_visible()
    expect(listing).to_have_count(0)
    expect(cad.focused(page).locator(".model-canvas")).to_have_attribute("data-preview-id", remeshed["id"])
    expect(cad.focused(page).locator(".model-canvas")).not_to_have_attribute("data-diff-side", "added")
    assert not errors, errors
    return {
        "status": "passed", "chromium": browser.version,
        "base_preview_id": base["id"], "deeper_preview_id": winner["id"], "shallower_preview_id": added["id"],
        "removed_region_download": {"sha256": region_response.value.headers.get("etag"), "meshes": face_meshes},
        "added_region_displayed_on_candidate": {"meshes": added_meshes},
        "same_plane_request": requests[0], "section_input_previews": [reply["preview_id"] for reply in replies],
        "measured_depths_mm": [1.8, 2.4], "same_viewbox_and_linked_flip": True,
        "asset_fetch_failed_then_retried": True, "mismatched_asset_hash_blocked_then_retried": True,
        "no_base_and_no_diff_report_distinguished": True, "highlight_did_not_leak": True,
        "remeshed_preview_id": remeshed["id"], "remeshed_same_brep_and_no_change": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:5182/")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--source-report", type=Path, help="Reuse a #24 browser run in this same test database")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        if args.source_report:
            fixture = json.loads(args.source_report.read_text())
        else:
            fixture = m2.scenario(browser, args.url, args.output)
        result = check(browser, args.url, args.output, fixture)
        (args.output / "cad-diff-browser.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()

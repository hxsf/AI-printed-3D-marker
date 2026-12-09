#!/usr/bin/env python3
"""Exercise Issue #21 with Chromium and the managed CAD workbench."""
import argparse
import base64
import hashlib
from importlib import import_module
import json
import math
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

review = import_module("check-review")
cad = import_module("check-cad-review")
button, choose = review.button, review.choose


def click_counterbore_wall(page):
    model = cad.focused(page)
    button(model, "适合窗口").click()
    # Project the far wall at Z=5 mm using the CAD-to-view axes and the
    # existing fit camera. The actual browser click must raycast to face-0011.
    back = (0.32, 0.86, 1.24)
    nx, ny, nz = (axis / math.hypot(*back) for axis in back)
    side = math.hypot(nx, nz)
    right = (nz / side, 0, -nx / side)
    up = (-ny * nx / side, side, -ny * nz / side)
    point = (18 - 3.5 * nx / side, 2, -18 - 3.5 * nz / side)
    rect = model.get_by_label("3D 模型画布", exact=True).bounding_box()
    scale = min(rect["width"], rect["height"]) / (48 * 1.55)
    u, v = (sum(a * b for a, b in zip(point, axis, strict=True)) for axis in (right, up))
    page.mouse.click(rect["x"] + rect["width"] / 2 + u * scale,
                     rect["y"] + rect["height"] / 2 - v * scale)
    review.selected(page, review.FACE)


def request_from_click(page, suffix, action):
    with page.expect_response(lambda response: response.url.endswith(suffix) and response.request.method == "POST",
                              timeout=60000) as received:
        action()
    response = received.value
    assert response.status == 201, (suffix, response.status, response.text())
    return response.json()


def scenario(browser, url, output, after_section=None):
    page = browser.new_page(viewport={"width": 1540, "height": 960}, base_url=url)
    page.set_default_timeout(25000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url)
    parsed = urlsplit(url)
    root = f"{parsed.scheme}://{parsed.netloc}"
    api = page.request
    sid = parse_qs(parsed.query).get("session", [None])[0]
    if sid is None:
        sid = api.get(root + "/workbench-sessions.json").json()["sessions"][0]["id"]
    session_path = f"/v1/sessions/{sid}"
    previews = api.get(root + session_path + "/previews").json()
    base = next(preview for preview in previews if preview.get("sample_recess_wall"))
    assert base["cad_identity"]["version"] == "b-counterbore"
    base_id = base["id"]
    cursor = api.get(root + session_path + "/events").json()[-1]["id"]

    b_tab = page.get_by_role("tab", name=f"模型 · 风扇座 · {review.B}", exact=True)
    if not b_tab.count():
        button(page, f"打开预览 {review.B}").click()
    cad.focus_model(page, review.B)
    choose(page, "选择", "表面")
    click_counterbore_wall(page)
    choose(page, "标注", "文字")
    annotation_text = f"B 版沉孔壁 · {uuid4().hex[:6]}"
    annotation = review.annotate(page, annotation_text)
    assert annotation["reference"] == {"preview_id": base_id, "kind": "face", "entity_id": base["sample_recess_wall"]}
    message_text = "加深标注的沉孔，保留其他孔位"
    page.get_by_role("textbox", name="对话草稿").fill(message_text)
    message = request_from_click(page, "/messages", lambda: button(page, "发送消息").click())
    attachment, = message["attachments"]
    assert attachment["preview_id"] == base_id and attachment["source"]["annotation"]["id"] == annotation["id"]

    def message_turn(in_page):
        return in_page.get_by_role("article", name="已发送消息").filter(has_text=annotation_text)

    before = api.get(root + session_path).json()
    invalid = api.post(root + session_path + "/sample-recess-edits", data={
        "expected_input_revision": before["input_revision"], "message_id": message["id"],
        "attachment_id": "unknown-attachment", "depth_mm": 2.1,
    })
    assert invalid.status == 422 and invalid.json()["error"]["code"] == "invalid_reference"
    assert api.get(root + session_path).json() == before

    turn = message_turn(page)
    expect(turn).to_have_count(1)
    turn.get_by_text("样件演示 · 修改孔深", exact=True).click()
    depth = turn.get_by_role("spinbutton", name="孔深（mm）")
    depth.fill("2.1")
    old = request_from_click(page, "/sample-recess-edits", lambda: button(turn, "构建候选").click())
    expect(turn.get_by_role("status").filter(has_text="正在构建")).to_contain_text("2.1 mm", timeout=80000)
    page.screenshot(path=output / "m2-cad-building.png")
    depth.fill("2.4")
    new = request_from_click(page, "/correct-sample-recess", lambda: button(turn, "提交纠偏").click())
    assert new["base_preview_id"] == old["base_preview_id"] == base_id
    assert new["input_revision"] == old["input_revision"] + 1
    assert new["checkpoint"] is None
    expect(turn.get_by_text("已被接替", exact=True)).to_be_visible()

    label = "候选 · 孔深 2.4 mm"
    winner_button = button(turn, f"打开预览 {label}")
    expect(winner_button).to_contain_text("当前候选", timeout=100000)
    expect(button(turn, "打开预览 候选 · 孔深 2.1 mm")).to_have_count(0)
    winner_button.click()
    cad.focus_model(page, label)
    final_session = api.get(root + session_path).json()
    winner_id = final_session["current_preview_id"]
    winner = api.get(f"{root}/v1/previews/{winner_id}").json()
    assert winner["attempt_id"] == new["id"] and winner["base_preview_id"] == base_id
    assert winner["parameters"]["edited_recess_depth_mm"] == 2.4

    section = cad.response_to(page, "section", lambda: button(turn, "打开孔位精确剖面").click())
    assert section["identity"] == winner["cad_identity"] and section["status"] == "intersected"
    assert section["plane"]["origin"] == [0, 18, 0]
    assert section["plane"]["normal"] == [0, -1, 0]
    dimensions = [edge for edge in section["edges"] if edge["geometry_type"] == "LINE"
                  and all(abs(point[0] - 21.5) < 1e-7 and abs(point[1] - 18) < 1e-7
                          for point in (edge["start_mm"], edge["end_mm"]))]
    wall, = dimensions
    assert math.isclose(wall["length_mm"], 2.4, abs_tol=1e-7)
    assert all(math.isclose(a, b, abs_tol=1e-7) for a, b in
               zip(sorted([wall["start_mm"][2], wall["end_mm"][2]]), [3.6, 6.0], strict=True))
    expect(cad.focused(page).get_by_text("实测孔深 2.40 mm", exact=True)).to_be_visible()
    expect(cad.drawing(cad.focused(page)).locator("polyline[data-measured]")).to_have_count(1)
    page.screenshot(path=output / "m2-winning-section.png")

    encoded_files = {}
    for artifact in winner["snapshot"]["artifacts"]:
        data = api.get(root + artifact["download_url"]).body()
        assert hashlib.sha256(data).hexdigest() == artifact["sha256"]
        encoded_files[artifact["name"]] = base64.b64encode(data).decode()

    stale = api.post(f"{root}/v1/attempts/{old['id']}/previews", data={
        "complete": True, "input_revision": old["input_revision"], "snapshot": {
            "manifest_base64": encoded_files.pop("manifest.json"),
            "artifacts": {name: data for name, data in encoded_files.items() if not name.startswith("source/")},
            "source_files": {name.removeprefix("source/"): data for name, data in encoded_files.items() if name.startswith("source/")},
        },
    })
    assert stale.status == 409 and stale.json()["error"]["code"] == "stale_attempt"
    conflict = api.post(f"{root}/v1/attempts/{old['id']}/correct-sample-recess", data={
        "input_revision": old["input_revision"], "depth_mm": 2.7,
    })
    assert conflict.status == 409 and conflict.json()["error"]["code"] == "stale_attempt"
    assert api.get(root + session_path).json() == final_session

    events = api.get(root + session_path + f"/events?after={cursor}").json()
    sequences = [[event for event in events if event["attempt_id"] == attempt["id"]] for attempt in (old, new)]
    assert [event["kind"] for event in sequences[0]] == ["attempt_started", "checkpoint", "progress"]
    assert [event["kind"] for event in sequences[1]] == ["attempt_corrected", "checkpoint", "progress", "preview", "attempt_finished"]
    assert sequences[1][0]["payload"]["previous_attempt_id"] == old["id"]
    assert sequences[0][-1]["payload"]["stage"] == "cad_build"
    assert sequences[1][-2]["preview_id"] == winner_id

    def reveal(in_page):
        button(message_turn(in_page), annotation_text).click()
        expect(in_page.get_by_role("tab", name=f"模型 · 风扇座 · {review.B}", exact=True)).to_have_attribute("aria-selected", "true")
        review.selected(in_page, review.FACE)

    front_end = after_section(page, turn, winner, base, section, wall, output) if after_section else None
    reveal(page)
    page.reload()
    expect(button(message_turn(page), f"打开预览 {label}")).to_contain_text("当前候选")
    reveal(page)
    new_page = browser.new_page(viewport={"width": 1540, "height": 960})
    new_page.goto(url)
    expect(button(message_turn(new_page), f"打开预览 {label}")).to_contain_text("当前候选")
    reveal(new_page)
    new_page.screenshot(path=output / "m2-original-annotation.png")
    assert not errors, errors
    return {
        "status": "passed",
        **({"frontend": front_end} if front_end else {}),
        "browser": browser.version,
        "viewport_css_px": [1540, 960],
        "base_preview_id": base_id,
        "source_message_id": message["id"],
        "source_attachment_id": attachment["id"],
        "source_reference": annotation["reference"],
        "superseded_attempt": {"id": old["id"], "depth_mm": 2.1, "events": sequences[0]},
        "winning_attempt": {"id": new["id"], "depth_mm": 2.4, "events": sequences[1]},
        "winning_preview_id": winner_id,
        "winning_model_brep_sha256": winner["cad_identity"]["geometry_sha256"],
        "section_brep_sha256": section["brep"]["sha256"],
        "section_wall": {key: wall[key] for key in ("start_mm", "end_mm", "length_mm")},
        "invalid_attachment": [invalid.status, invalid.json()["error"]["code"]],
        "late_valid_snapshot": [stale.status, stale.json()["error"]["code"]],
        "late_correction": [conflict.status, conflict.json()["error"]["code"]],
        "original_reference_reopened_after_reload_and_fresh_context": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:5173/")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        report = scenario(browser, args.url, args.output)
        (args.output / "m2-workbench-browser.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()

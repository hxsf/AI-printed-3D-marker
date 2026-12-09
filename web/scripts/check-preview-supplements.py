#!/usr/bin/env python3
"""Exercise candidate materials in Chromium with the public A/B workbench fixture."""

import argparse
from base64 import b64encode
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright


fixture = import_module("check-parameter-workbench")
TEXT = "本轮检查底部台肩。<img src=x onerror=alert(1)>"
IMAGE = "归档模型视窗截图"
SECTION = "Y=18 mm · 穿过孔轴的剖面"


def append(api, preview, material, *, submission=None, status=201):
    path = f"/v1/attempts/{preview['attempt_id']}/previews/{preview['id']}/supplements"
    request = {"input_revision": preview["input_revision"],
               "submission_id": submission or str(uuid4()), "material": material}
    response = api.post(path, data=request)
    assert response.status == status, (status, response.status, response.text())
    return response.json()


def asset(api, event, media_type):
    binding = event["payload"]["material"]["asset"]
    response = api.get(binding["url"])
    assert response.ok and response.headers["content-type"] == media_type
    assert response.headers["x-content-type-options"] == "nosniff"
    data = response.body()
    assert len(data) == binding["byte_length"]
    assert sha256(data).hexdigest() == binding["sha256"]
    return data


def verify_model_assets(api, preview):
    frozen = {}
    for record in preview["snapshot"]["artifacts"]:
        if record["name"] not in {"model.glb", "model.stl", "manifest.json", "model.brep"}:
            continue
        name = record["name"]
        response = api.get(f"/v1/previews/{preview['id']}/artifacts/{name}")
        assert response.ok, (name, response.status)
        data = response.body()
        frozen[name] = sha256(data).hexdigest()
        assert frozen[name] == record["sha256"] and len(data) == record["byte_length"]
    assert set(frozen) == {"model.glb", "model.stl", "manifest.json", "model.brep"}
    return frozen


def check_section(page, preview, section):
    title = page.get_by_role("tabpanel").filter(has_text="原点 (0, 18, 0) mm")
    drawing = title.locator(".section-canvas")
    expect(drawing).to_have_attribute("data-section-digest", section["result"]["brep"]["sha256"])
    expect(drawing).to_have_attribute("data-section-revision", "0")
    assert section["preview_id"] == preview["id"] and section["cad_identity"] == preview["cad_identity"]


def scenario(browser, args):
    context = browser.new_context(base_url=args.url, viewport={"width": 1620, "height": 940})
    page = context.new_page()
    api = context.request
    session, a, b = fixture.seed(api, args.url, args.bin_dir)
    root = f"/v1/sessions/{session}"
    entry = f"/?session={session}"
    frozen_model = verify_model_assets(api, b)
    pageerrors, live_cad_requests = [], []
    page.on("pageerror", lambda err: pageerrors.append(str(err)))
    page.on("request", lambda request: live_cad_requests.append(request.url)
            if request.method == "POST" and request.url.endswith("/cad-review") else None)
    page.goto(entry)
    chat = page.get_by_role("region", name="对话", exact=True)
    bcard = chat.get_by_role("button", name="打开预览 修订版 · 平底沉孔")
    bcard.click()
    model = page.locator(f"#viewer-model-{b['id']}")
    fixture.assert_model(model, b["id"])
    groups = chat.locator("ul.preview-materials")
    expect(groups).to_have_count(0)
    screenshot = model.locator(".model-stage").screenshot()

    old_slice, queued = fixture.freeze_slice(page, api, preview=b)
    archives = fixture.archive_digests(api, queued)
    page.get_by_role("button", name="关闭本机待打印队列", exact=True).click()
    page.get_by_role("button", name="关闭切片结果", exact=True).click()
    bcard.click()

    submission = str(uuid4())
    message = {"kind": "text", "text": TEXT}
    note = append(api, b, message, submission=submission)
    group = groups.filter(has_text=TEXT)
    expect(group.get_by_text(TEXT, exact=True)).to_be_visible()
    expect(group.locator("img")).to_have_count(0)
    assert append(api, b, message, submission=submission, status=200) == note
    assert append(api, b, {"kind": "text", "text": "重试内容不同"},
                  submission=submission, status=409)["error"]["code"] == "supplement_conflict"
    append(api, b, {"kind": "text", "text": "仍使用同一个已冻结的 GLB / STL。"})
    image_event = append(api, b, {"kind": "image", "alt": IMAGE, "data_base64": b64encode(screenshot).decode()})
    raster = asset(api, image_event, "image/png")
    assert raster.startswith(b"\x89PNG\r\n\x1a\n")
    image = group.get_by_role("img", name=IMAGE)
    image.scroll_into_view_if_needed()
    expect(group.get_by_text(f"示意图片 · {IMAGE}")).to_be_visible()
    expect(image).to_have_js_property("complete", True)
    assert image.evaluate("(img) => img.naturalWidth") > 0

    cut = {"kind": "section", "title": SECTION, "origin_mm": [0, 18, 0], "normal": [0, -1, 0]}
    section_event = append(api, b, cut)
    section = json.loads(asset(api, section_event, "application/json"))
    assert section["result"]["plane"]["units"] == "mm"
    assert section["result"]["status"] == "intersected"
    assert section["result"]["edges"] and "data_base64" not in section["result"]["brep"]
    expect(group.locator("li")).to_have_count(4)
    expect(group.get_by_text("精确 CAD 剖面", exact=False)).to_be_visible()
    group.get_by_role("button", name=SECTION, exact=True).click()
    check_section(page, b, section)
    assert not live_cad_requests, live_cad_requests
    assert not pageerrors, pageerrors
    page.screenshot(path=str(args.output / "materials.png"), animations="disabled")

    other_session = fixture.reply(api.post("/v1/sessions", data={}), 201)
    cross = fixture.reply(api.post(f"/v1/sessions/{other_session['id']}/attempts", data={
        "expected_input_revision": 0, "base_preview_id": None, "goal": "校验补充材料会话隔离"}), 201)
    assert append(api, {**b, "attempt_id": cross["id"], "input_revision": cross["input_revision"]},
                  message, status=422)["error"]["code"] == "invalid_reference"
    append(api, {**b, "id": a["id"]}, message, status=422)
    append(api, {**b, "id": str(uuid4())}, message, status=422)
    append(api, {**b, "input_revision": b["input_revision"] - 1}, message, status=409)
    append(api, b, {"kind": "image", "alt": "SVG", "data_base64": b64encode(b"<svg/>").decode()}, status=422)
    append(api, b, {"kind": "image", "alt": "外部 URL", "url": "https://example.invalid/image.png"}, status=422)
    append(api, b, {"kind": "image", "alt": "路径", "path": "/fixture/image.png"}, status=422)
    append(api, b, {**cut, "normal": [0, 0, 0]}, status=422)
    append(api, b, {"kind": "text", "text": "x" * (3 * 1024 * 1024)}, status=413)
    wrong_asset = section_event["payload"]["material"]["asset"]["url"].replace(b["id"], a["id"])
    assert api.get(wrong_asset).status == 404
    assert fixture.reply(api.get(f"{root}/events?after={section_event['id']}")) == []

    # Produce a new version through the existing deterministic parameter Agent.
    status = fixture.reply(api.get(root))
    managed = fixture.reply(api.post(f"{root}/parameter-edits", data={
        "expected_input_revision": status["input_revision"], "base_preview_id": b["id"],
        "parameter": {"parameter_id": "recess_depth_mm", "value": 2.4}}), 201)

    def winner_id():
        state = fixture.reply(api.get(f"/v1/attempts/{managed['id']}"))
        assert state["state"] != "failed", state
        return (state.get("parameter_edit") or {}).get("result_preview_id")

    winner = fixture.wait_for(page, "新版参数尝试未归档", winner_id, seconds=65)
    assert winner not in {a["id"], b["id"]}
    append(api, b, message, status=409)
    fresh = browser.new_context(base_url=args.url, viewport={"width": 1620, "height": 940})
    replay = fresh.new_page()
    replay.goto(entry)
    replay.get_by_role("button", name="项目版本历史", exact=True).click()
    history = replay.get_by_role("region", name="项目版本历史", exact=True)
    old_group = history.locator(f'.preview-materials[data-preview-id="{b["id"]}"]')
    expect(old_group.locator("li")).to_have_count(4)
    expect(history.locator(f'.preview-materials[data-preview-id="{winner}"]')).to_have_count(0)
    expect(history.locator(f'.preview-materials[data-preview-id="{a["id"]}"]')).to_have_count(0)
    old_group.get_by_role("button", name=SECTION, exact=True).click()
    check_section(replay, b, section)
    replay.reload()
    check_section(replay, b, section)
    replay.screenshot(path=str(args.output / "history-replay.png"), animations="disabled")
    assert fixture.reply(api.get(f"/v1/previews/{b['id']}")) == b
    assert verify_model_assets(api, b) == frozen_model
    assert json.loads(asset(api, section_event, "application/json")) == section
    assert asset(api, image_event, "image/png") == raster
    assert fixture.reply(api.get(f"/v1/slices/{old_slice['job']['slice_id']}")) == old_slice
    original = next(row for row in fixture.reply(api.get("/v1/print-queue"))["items"] if row["id"] == queued["id"])
    assert original == queued
    assert fixture.archive_digests(api, queued) == archives
    print(f"Verified live materials, refresh, older B and H2C archive: {b['id']}")
    return {"browser": browser.version, "session": session, "a": a["id"], "b": b["id"], "winner": winner,
            "cad_identity": b["cad_identity"], "model_files": frozen_model,
            "events": {"text": note["id"], "image": image_event["id"], "section": section_event["id"]},
            "section_plane": section["result"]["plane"], "section_brep_sha256": section["result"]["brep"]["sha256"],
            "image_sha256": sha256(raster).hexdigest(), "slice": old_slice["job"]["slice_id"],
            "queue_item": queued["id"], "queue_artifacts": archives}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:5174")
    parser.add_argument("--bin-dir", type=Path, default=fixture.ROOT / "target/debug")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        try:
            result = scenario(browser, args)
            (args.output / "report.json").write_text(json.dumps(result, indent=2) + "\n")
        except Exception:
            for i, context in enumerate(browser.contexts):
                if context.pages:
                    context.pages[-1].screenshot(path=str(args.output / f"failure-{i}.png"), timeout=5000)
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main()

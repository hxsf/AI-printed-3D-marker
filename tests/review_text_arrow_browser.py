#!/usr/bin/env python3
"""Use the production launcher and real Chromium for the text and arrow part of UE-05."""

import argparse
from importlib import import_module
import json
from pathlib import Path
import tempfile
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from review_ink_browser import checkbox, fixture
from single_host_deployment import Deployment, ROOT, cad_ui as cad, measure_ui


button = cad.button
PLAIN = "原视图 <b>纯文本</b> https://example.invalid/a hvmas"
NATIVE = "沉孔口说明"
CUT = "剖面台肩说明"
MODEL_ARROW = "箭头 · 模型原视图"
SECTION_ARROW = "箭头 · 切面 1"


def tool(page, name, command, *, double=False):
    if not double:
        button(page, "标注工具菜单").click()
    button(page, name).click()
    layer = cad.focused(page).locator(f'[data-ink-mode="{command}"]:not([data-ink-replay])')
    expect(layer).to_be_visible()
    expect(page.locator(".ink-layer:not([data-ink-replay])")).to_have_count(1)
    return layer


def xy(locator, x, y):
    rect = locator.bounding_box()
    return rect["x"] + rect["width"] * x, rect["y"] + rect["height"] * y


def model_xy(page, x, y):
    rect = cad.focused(page).get_by_label("3D 模型画布", exact=True).bounding_box()
    scale = min(rect["width"], rect["height"]) / (48 * 1.55)
    return rect["x"] + rect["width"] / 2 + x * scale, rect["y"] + rect["height"] / 2 - y * scale


def text_at(page, location, content, *, snapped, cancel=False, focus_check=False):
    page.mouse.click(*location)
    dialog = page.get_by_role("dialog", name="文字标注", exact=True)
    field = dialog.get_by_role("textbox", name="标注文字")
    expect(field).to_be_focused()
    expect(dialog.get_by_text("吸附位置" if snapped else "原视图位置", exact=True)).to_be_visible()
    if focus_check:
        page.keyboard.press("Shift+Tab")
        expect(dialog.get_by_role("button", name="关闭标注编辑")).to_be_focused()
        page.keyboard.press("Shift+Tab")
        expect(button(dialog, "取消")).to_be_focused()
        page.keyboard.press("Tab")
        expect(dialog.get_by_role("button", name="关闭标注编辑")).to_be_focused()
        page.keyboard.press("Tab")
        expect(field).to_be_focused()
    field.fill(content)
    if focus_check:
        page.keyboard.type(" hvmas")
        expect(field).to_have_value(content + " hvmas")
        expect(cad.focused(page).locator('[data-ink-mode="text"]')).to_be_visible()
    if cancel:
        page.keyboard.press("Escape")
    else:
        button(dialog, "保存标注").click()
    expect(dialog).to_have_count(0)


def arrow(page, start, end, *, cancel=False):
    page.mouse.move(*start)
    page.mouse.down()
    page.mouse.move(*end, steps=14)
    if cancel:
        page.keyboard.press("Escape")
    page.mouse.up()


def open_saved(page, item, label):
    history = page.get_by_role("article", name="已发送消息", exact=True)
    button(history, label).click()
    pane = page.locator(f'#viewer-ink-{item["id"]}')
    layer = pane.locator(".ink-layer[data-ink-replay]")
    source = item["source"]
    frame = source["frame"]
    expect(layer).to_have_attribute("data-ink-mode", source["drawing"])
    if frame["kind"] == "model":
        fixture.assert_model(pane, item["preview_id"])
        geometry = pane.locator(".model-canvas")
    else:
        geometry = pane.get_by_label("只读剖面回放", exact=True)
        expect(geometry).to_have_attribute("data-section-digest", frame["brep_sha256"])
        expect(geometry).to_have_attribute("data-section-revision", str(frame["revision"]))
        expect(geometry).to_have_attribute("data-observation-flipped", "true")
    a, b = geometry.bounding_box(), layer.bounding_box()
    assert all(abs(a[key] - b[key]) < 1 for key in ("x", "y", "width", "height"))
    assert abs(b["width"] / b["height"] - source["aspect"]) < 0.008
    if source["drawing"] == "text":
        rendered = pane.locator(".review-ink-text")
        assert rendered.text_content() == source["text"]
        expect(rendered.locator("a,b,script")).to_have_count(0)
        return rendered.evaluate("(node) => [node.style.left, node.style.top]")
    stroke = layer.locator('path[data-kind="arrow"]')
    points = stroke.get_attribute("d")
    head = layer.locator("path[data-arrowhead]").get_attribute("d")
    segments = head.split(" L ")
    assert len(segments) == 3 and points.split(" L ")[-1] == segments[1], (points, head)
    return [points, head]


def scenario(browser, deploy, output):
    url = deploy.start("original")
    seed = browser.new_context(base_url=url)
    sid, a, b = fixture.seed(seed.request, url, ROOT / "target/release")
    seed.close()
    path = f"/v1/sessions/{sid}/messages"
    session_url = f"/?session={sid}"
    context = browser.new_context(base_url=url, viewport={"width": 1620, "height": 940})
    page, api = context.new_page(), context.request
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(session_url)
    button(page, f"打开预览 {cad.B}").click()
    cad.focus_model(page, cad.B)
    button(cad.focused(page), "顶视图").click()
    draft = page.get_by_label("标注附件", exact=True)

    model_text = tool(page, "文字", "text")
    text_at(page, xy(model_text, 0.05, 0.83), "取消的文字", snapped=False, cancel=True)
    expect(checkbox(draft, "文字 · 取消的文字")).to_have_count(0)
    text_at(page, xy(model_text, 0.05, 0.83), PLAIN.removesuffix(" hvmas"), snapped=False, focus_check=True)
    expect(checkbox(draft, f"文字 · {PLAIN}")).to_be_checked()
    expect(cad.focused(page).locator(".review-ink-text")).to_have_text(PLAIN)
    text_at(page, model_xy(page, 18, 14.5), NATIVE, snapped=True)
    expect(checkbox(draft, f"文字 · {NATIVE}")).to_be_checked()

    model_arrow = tool(page, "箭头", "arrow")
    arrow(page, model_xy(page, 18, 14.5), xy(model_arrow, 0.06, 0.75), cancel=True)
    expect(checkbox(draft, MODEL_ARROW)).to_have_count(0)
    arrow(page, model_xy(page, 18, 14.5), xy(model_arrow, 0.06, 0.75))
    expect(checkbox(draft, MODEL_ARROW)).to_be_checked()
    expect(model_arrow.locator("[data-arrowhead]")).to_be_visible()

    section = cad.open_cut(page, 1, "XZ", (0, 18, 0), source=cad.B)
    assert section["status"] == "intersected"
    button(cad.focused(page), "翻转剖面观察方向").click()
    edge = max((e for e in section["edges"] if e["geometry_type"] == "LINE"), key=lambda e: e["length_mm"])
    tool(page, "文字", "text")
    text_at(page, measure_ui.section_xy(page, section, edge, fraction=0.45), CUT, snapped=True)
    expect(checkbox(draft, f"文字 · {CUT}")).to_be_checked()
    cad.choose(page, "布局", "双行")
    section_arrow = tool(page, "箭头", "arrow", double=True)
    arrow(page, xy(section_arrow, 0.29, 0.31), measure_ui.section_xy(page, section, edge, fraction=1))
    expect(checkbox(draft, SECTION_ARROW)).to_be_checked()
    cad.choose(page, "布局", "单行")

    labels = (f"文字 · {PLAIN}", f"文字 · {NATIVE}", MODEL_ARROW, f"文字 · {CUT}", SECTION_ARROW)
    expect(draft.get_by_role("checkbox", checked=True)).to_have_count(5)
    endpoint = lambda location: urlsplit(location).path == path
    page.route(endpoint, lambda route: route.fulfill(status=503, json={
        "error": {"code": "temporary", "message": "验收用暂时错误"}}), times=1)
    with page.expect_request(lambda request: endpoint(request.url) and request.method == "POST") as first:
        button(page, "发送消息").click()
    payload = first.value.post_data_json
    expect(page.get_by_text("发送失败。验收用暂时错误")).to_be_visible()
    expect(draft.get_by_role("checkbox", checked=True)).to_have_count(5)
    with page.expect_response(lambda response: endpoint(response.url) and response.request.method == "POST") as retried:
        button(page, "重试上次发送").click()
    stored = fixture.reply(retried.value, 201)
    assert retried.value.request.post_data_json == payload
    sent = stored["attachments"]
    assert len(sent) == 5 and all(item["preview_id"] == b["id"] for item in sent)
    plain, native, model, cut, arrow_mark = [item["source"] for item in sent]
    assert "anchors" not in plain and plain["text"] == PLAIN
    model_anchor, = native["anchors"]
    assert model_anchor["reference"]["preview_id"] == b["id"]
    assert model_anchor["cad_reference"]["preview_id"] == b["cad_identity"]["preview_id"]
    assert model["anchors"][0]["cad_reference"] == model_anchor["cad_reference"] and model["anchors"][1] is None
    assert model["points"][0][0] > model["points"][1][0]
    assert cut["anchors"] == [{"kind": "section", "edge_ordinal": edge["brep_edge_ordinal"]}]
    assert arrow_mark["anchors"][0] is None and arrow_mark["anchors"][1]["endpoint"] in ("start", "end")
    assert arrow_mark["points"][0][1] < arrow_mark["points"][1][1]
    assert all(item["section"]["brep"]["sha256"] == section["brep"]["sha256"] for item in (cut, arrow_mark))
    expect(draft.get_by_role("checkbox")).to_have_count(0)

    forged = json.loads(json.dumps(payload["attachments"]))
    forged[1]["source"]["anchors"][0]["reference"]["preview_id"] = a["id"]
    fixture.reply(api.post(path, data={**payload, "submission_id": str(uuid4()), "attachments": [forged[1]]}), 422)
    forged[3]["source"]["anchors"][0]["edge_ordinal"] = 9999
    fixture.reply(api.post(path, data={**payload, "submission_id": str(uuid4()), "attachments": [forged[3]]}), 422)
    assert fixture.reply(api.get(path)) == [stored]
    assert fixture.reply(api.get(f"/v1/previews/{b['id']}/annotations")) == []

    button(page, "移动").click()
    drawing = cad.drawing(cad.focused(page))
    transform = drawing.locator("g").first
    previous_transform = transform.get_attribute("transform")
    page.mouse.move(*xy(drawing, 0.38, 0.52))
    page.mouse.wheel(0, -330)
    expect(transform).not_to_have_attribute("transform", previous_transform)
    moved = cad.response_to(page, "section", lambda: cad.field(cad.focused(page), "法向偏移（mm）", 3))
    assert moved["revision"] > section["revision"]
    cad.focus_model(page, cad.B)
    button(page, "移动").click()
    page.mouse.move(*xy(cad.focused(page).locator(".model-canvas"), 0.42, 0.53))
    page.mouse.wheel(0, -330)
    fixture.wait_for(page, "live model zoom did not change",
                     lambda: measure_ui.pose(page)["zoom"] != plain["frame"]["pose"]["zoom"])
    cad.focus_model(page, cad.A)
    originals = [open_saved(page, item, label) for item, label in zip(sent, labels)]
    page.set_viewport_size({"width": 1280, "height": 840})
    assert originals == [open_saved(page, item, label) for item, label in zip(sent, labels)]
    page.screenshot(path=output / "scaled-callouts.png", animations="disabled")
    assert not errors, errors
    context.close()
    deploy.stop()

    url = deploy.start("restarted")
    fresh = browser.new_context(base_url=url, viewport={"width": 1550, "height": 920})
    page = fresh.new_page()
    cad_requests = []
    page.on("request", lambda req: cad_requests.append(req.url) if req.url.endswith("/cad-review") else None)
    page.goto(session_url)
    assert fixture.reply(fresh.request.get(path)) == [stored]
    assert originals == [open_saved(page, item, label) for item, label in zip(sent, labels)]
    assert not cad_requests, cad_requests
    page.screenshot(path=output / "callouts-after-restart.png", animations="disabled")
    return {"browser": browser.version, "fixture": "fan-seat-sample", "session": sid, "original_preview": b["id"],
            "switched_preview": a["id"], "frozen_section_revision": section["revision"], "changed_section_revision": moved["revision"],
            "attachments": [item["id"] for item in sent], "model_native_anchor": model_anchor["cad_reference"],
            "section_arrow_anchor": arrow_mark["anchors"][1], "forged_anchors_rejected": True,
            "text_focus_and_literal_rendering": True, "live_model_and_section_zoom_changed": True,
            "same_positions_after_resize_and_restart": True,
            "cad_requests_on_history_reopen": len(cad_requests)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="marker-callout-") as directory, sync_playwright() as pw:
        deploy = Deployment(Path(directory) / "data", args.output)
        browser = pw.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        try:
            report = scenario(browser, deploy, args.output)
            (args.output / "ue05-text-arrow.json").write_text(json.dumps(report, indent=2) + "\n")
        except BaseException:
            for i, context in enumerate(browser.contexts):
                if context.pages:
                    context.pages[-1].screenshot(path=args.output / f"failure-{i}.png", timeout=5000)
            raise
        finally:
            browser.close()
            deploy.stop()


if __name__ == "__main__":
    main()

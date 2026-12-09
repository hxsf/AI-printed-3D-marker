#!/usr/bin/env python3
"""UE-05 using real Chromium, CAD and the isolated production workbench."""

import argparse
from importlib import import_module
import json
from pathlib import Path
import tempfile
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from single_host_deployment import Deployment, ROOT, cad_ui as cad, wait_for


fixture = import_module("check-parameter-workbench")
button = cad.button
MODEL_LASSO = "圈选 · 模型原视图"
MODEL_BRUSH = "画笔 · 模型原视图"
SECTION_LASSO = "圈选 · 切面 1"
SECTION_BRUSH = "画笔 · 切面 1"
LOOP = [(0.34, 0.44), (0.42, 0.34), (0.55, 0.34), (0.61, 0.47),
        (0.56, 0.55), (0.42, 0.56), (0.34, 0.44)]
LINE = [(0.31, 0.46), (0.37, 0.47), (0.44, 0.42), (0.50, 0.49), (0.61, 0.43)]


def draw(page, layer, points, cancel=False):
    rect = layer.bounding_box()
    assert rect and rect["width"] * rect["height"] > 10_000
    for i, (x, y) in enumerate(points):
        page.mouse.move(rect["x"] + rect["width"] * x, rect["y"] + rect["height"] * y, steps=1 if i == 0 else 5)
        if i == 0:
            page.mouse.down()
    if cancel:
        page.keyboard.press("Escape")
    page.mouse.up()
    return rect["width"] / rect["height"]


def set_tool(page, drawing, *, double=False):
    if not double:
        button(page, "标注工具菜单").click()
    button(page, "圈选" if drawing == "lasso" else "画笔").click()
    layer = cad.focused(page).locator(f'[data-ink-mode="{drawing}"]:not([data-ink-replay])')
    expect(layer).to_be_visible()
    expect(page.locator(".ink-layer:not([data-ink-replay])")).to_have_count(1)
    return layer


def checkbox(draft, label):
    return draft.get_by_role("checkbox", name=f"附带标注 {label}", exact=True)


def replay(page, saved, label):
    history = page.get_by_role("article", name="已发送消息", exact=True)
    button(history, label).click()
    pane = page.locator(f'#viewer-ink-{saved["id"]}')
    layer = pane.locator(".ink-layer[data-ink-replay]")
    expect(layer).to_have_attribute("data-ink-mode", saved["source"]["drawing"])
    frame = saved["source"]["frame"]
    if frame["kind"] == "model":
        fixture.assert_model(pane, saved["preview_id"])
        rendered = pane.locator(".model-canvas")
    else:
        rendered = pane.get_by_label("只读剖面回放", exact=True)
        expect(rendered).to_have_attribute("data-section-digest", frame["brep_sha256"])
        expect(rendered).to_have_attribute("data-section-revision", str(frame["revision"]))
        expect(rendered).to_have_attribute("data-observation-flipped", str(frame["view"]["flipped"]).lower())
    geometry, ink = rendered.bounding_box(), layer.bounding_box()
    assert all(abs(geometry[key] - ink[key]) < 1 for key in ("x", "y", "width", "height")), (geometry, ink)
    assert abs(ink["width"] / ink["height"] - saved["source"]["aspect"]) < 0.006
    path = layer.locator("path").get_attribute("d")
    assert path.endswith(" Z") == (saved["source"]["drawing"] == "lasso")
    return path


def scenario(browser, deploy, output):
    url = deploy.start("original")
    seed = browser.new_context(base_url=url)
    sid, a, b = fixture.seed(seed.request, url, ROOT / "target/release")
    seed.close()
    path = f"/v1/sessions/{sid}/messages"
    context = browser.new_context(base_url=url, viewport={"width": 1640, "height": 960})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    api = context.request
    page.goto(f"/?session={sid}")
    button(page, f"打开预览 {cad.B}").click()
    cad.focus_model(page, cad.B)
    sliced, _ = fixture.freeze_slice(page, api, preview=b)
    assert sliced["job"]["approval"]["preview_id"] == b["id"]
    button(page, "关闭本机待打印队列").click()
    button(page, "关闭切片结果").click()
    button(page, "标注工具菜单").click()
    expect(button(page, "圈选")).to_be_disabled()
    expect(button(page, "画笔")).to_be_disabled()
    page.keyboard.press("Escape")

    draft = page.get_by_label("标注附件", exact=True)
    cad.focus_model(page, cad.B)
    button(cad.focused(page), "顶视图").click()
    text = page.get_by_role("textbox", name="对话草稿")
    layer = set_tool(page, "lasso")
    draw(page, layer, LOOP, cancel=True)
    expect(checkbox(draft, MODEL_LASSO)).to_have_count(0)
    expect(layer.locator("path")).to_have_count(0)
    before_model_ratio = draw(page, layer, LOOP)
    expect(checkbox(draft, MODEL_LASSO)).to_be_checked()
    expect(layer.locator("path")).to_have_attribute("data-kind", "lasso")

    draw(page, set_tool(page, "brush"), LINE)
    checkbox(draft, MODEL_BRUSH).uncheck()
    expect(checkbox(draft, MODEL_BRUSH)).not_to_be_checked()
    section = cad.open_cut(page, 1, "XZ", (0, 18, 0), source=cad.B)
    assert section["status"] == "intersected"
    button(cad.focused(page), "翻转剖面观察方向").click()
    draw(page, set_tool(page, "lasso"), LOOP)
    expect(checkbox(draft, SECTION_LASSO)).to_be_checked()
    button(draft, f"移除草稿附件 {SECTION_LASSO}").click()
    expect(checkbox(draft, SECTION_LASSO)).to_have_count(0)
    expect(cad.focused(page).locator(".ink-layer path")).to_have_count(0)

    cad.choose(page, "布局", "双行")
    before_section_ratio = draw(page, set_tool(page, "brush", double=True), LINE)
    expect(checkbox(draft, SECTION_BRUSH)).to_be_checked()
    expect(checkbox(draft, MODEL_BRUSH)).not_to_be_checked()
    expect(draft.get_by_role("checkbox")).to_have_count(3)
    cad.choose(page, "布局", "单行")
    text.fill("记录原模型圈选和原剖面笔迹")
    held = []

    def hold(route):
        held.append((route, route.fetch(timeout=30_000)))

    endpoint = lambda location: urlsplit(location).path == path
    page.route(endpoint, hold, times=1)
    with page.expect_request(lambda req: endpoint(req.url) and req.method == "POST") as incoming:
        button(page, "发送消息").click()
    payload = incoming.value.post_data_json
    sent = payload["attachments"]
    assert len(sent) == 2 and all(item["preview_id"] == b["id"] for item in sent)
    model_mark, section_mark = sent
    assert model_mark["source"]["frame"]["kind"] == "model"
    assert abs(model_mark["source"]["aspect"] - before_model_ratio) < 1e-6
    assert abs(section_mark["source"]["aspect"] - before_section_ratio) < 1e-6
    assert section_mark["source"]["frame"]["brep_sha256"] == section["brep"]["sha256"]
    assert section_mark["source"]["frame"]["view"]["flipped"] is True

    moved = cad.response_to(page, "section", lambda: cad.field(cad.focused(page), "法向偏移（mm）", 3))
    assert moved["revision"] > section["revision"] and moved["brep"]["sha256"] != section["brep"]["sha256"]
    cad.focus_model(page, cad.A)
    draw(page, set_tool(page, "brush"), LINE)
    expect(draft.get_by_role("checkbox")).to_have_count(4)
    text.fill("发送期间保留的新内容")
    checkbox(draft, MODEL_LASSO).uncheck()
    checkbox(draft, MODEL_LASSO).check()

    fixture.wait_for(page, "held message did not arrive", lambda: held)
    route, response = held[0]
    stored = fixture.reply(response, 201)
    mismatched = {**stored, "attachments": [{**stored["attachments"][0], "preview_id": a["id"]}, stored["attachments"][1]]}
    route.fulfill(status=201, json=mismatched)
    expect(page.get_by_text("发送失败。收到不匹配的消息回执")).to_be_visible()
    expect(draft.get_by_role("checkbox")).to_have_count(4)
    with page.expect_response(lambda res: endpoint(res.url) and res.request.method == "POST") as retried:
        button(page, "重试上次发送").click()
    assert fixture.reply(retried.value) == stored
    assert retried.value.request.post_data_json == payload
    expect(draft.get_by_role("checkbox")).to_have_count(3)
    expect(checkbox(draft, SECTION_BRUSH)).to_have_count(0)
    expect(checkbox(draft, MODEL_LASSO)).to_be_checked()
    expect(text).to_have_value("发送期间保留的新内容")
    assert stored["attachments"][1]["source"]["section"]["identity"] == b["cad_identity"]
    assert stored["attachments"][1]["source"]["section"]["brep"]["sha256"] == section["brep"]["sha256"]
    assert "data_base64" not in stored["attachments"][1]["source"]["section"]["brep"]
    assert all(item["source"]["kind"] == "view_ink" for item in stored["attachments"])
    assert fixture.reply(api.get(f"/v1/previews/{b['id']}/annotations")) == []

    original_paths = [replay(page, item, label) for item, label in zip(stored["attachments"], (MODEL_LASSO, SECTION_BRUSH))]
    splitter = page.get_by_role("separator", name="调整分屏宽度", exact=True)
    before_split = splitter.get_attribute("aria-valuenow")
    rect = splitter.bounding_box()
    x, y = rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 75, y, steps=12)
    page.mouse.up()
    expect(splitter).not_to_have_attribute("aria-valuenow", before_split)
    assert original_paths == [replay(page, item, label) for item, label in zip(stored["attachments"], (MODEL_LASSO, SECTION_BRUSH))]
    page.set_viewport_size({"width": 1220, "height": 810})
    assert original_paths == [replay(page, item, label) for item, label in zip(stored["attachments"], (MODEL_LASSO, SECTION_BRUSH))]
    page.screenshot(path=output / "original-section-resized.png", animations="disabled")

    def altered(item, **change):
        return {**item, "source": {**item["source"], **change}}

    bad_payloads = [
        {"attachments": [{**model_mark, "preview_id": a["id"]}]},
        {"attachments": [altered(model_mark, points=[[0.1, 0.2], [0.6, 2.0], [0.5, 0.5]])]},
        {"attachments": [altered(section_mark, frame={**section_mark["source"]["frame"], "brep_sha256": "0" * 64})]},
    ]
    for bad in bad_payloads:
        fixture.reply(api.post(path, data={**payload, **bad, "submission_id": str(uuid4())}), 422)
    assert fixture.reply(api.get(path)) == [stored]
    assert fixture.reply(api.get(f"/v1/previews/{b['id']}")) == b
    assert not errors, errors

    context.close()
    deploy.stop()
    url = deploy.start("restarted")
    fresh = browser.new_context(base_url=url, viewport={"width": 1530, "height": 920})
    page = fresh.new_page()
    cad_queries = []
    page.on("request", lambda req: cad_queries.append(req.url) if req.url.endswith("/cad-review") else None)
    page.goto(f"/?session={sid}")
    assert fixture.reply(fresh.request.get(path)) == [stored]
    assert original_paths == [replay(page, item, label) for item, label in zip(stored["attachments"], (MODEL_LASSO, SECTION_BRUSH))]
    assert not cad_queries, cad_queries
    page.screenshot(path=output / "history-after-restart.png", animations="disabled")
    return {"browser": browser.version, "public_fixture": "fan-seat-sample", "session": sid,
            "original_preview": b["id"], "switched_preview": a["id"], "messages": [stored["id"]],
            "ink": [item["id"] for item in stored["attachments"]], "section_revision": section["revision"],
            "section_digest": section["brep"]["sha256"], "model_aspect": before_model_ratio,
            "section_aspect": before_section_ratio, "slice": sliced["job"]["slice_id"],
            "same_paths_after_resize_and_restart": True, "splitter_dragged": True, "cad_queries_after_restart": len(cad_queries),
            "stale_or_mismatched_receipt_cleared_new_draft": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    args.output.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix="marker-ink-") as directory, sync_playwright() as pw:
        deploy = Deployment(Path(directory) / "data", args.output)
        browser = pw.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        try:
            report = scenario(browser, deploy, args.output)
            (args.output / "ue05-ink.json").write_text(json.dumps(report, indent=2) + "\n")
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

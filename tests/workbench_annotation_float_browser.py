#!/usr/bin/env python3
"""Check public A/B annotations and floating section controls in isolated Chromium.

Build marker-api and fake-agent in release mode and build the Web app. Run this
file with the same MARKER_CAD_PYTHON, BAMBU_STUDIO and BAMBU_PROFILES environment
as multipart_source_release_workbench.py. The test performs no slicing.
"""
from importlib import import_module
import argparse
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from multipart_source_release_workbench import LoopbackWorkbench, ROOT
from review_ink_browser import fixture

cad = import_module("check-cad-review")
review = import_module("check-review")
conversation = import_module("check-conversation")
button, choose = cad.button, cad.choose


def save_mark(page, preview, tool, position, text=None):
    choose(page, "标注", tool)
    if text is not None:
        cad.click_cad(page, *position)
        reply = review.annotate(page, text)
    else:
        with page.expect_response(lambda res: res.request.method == "POST" and res.url.endswith("/annotations")) as pending:
            cad.click_cad(page, *position)
        reply = fixture.reply(pending.value, 201)
    assert reply["reference"]["preview_id"] == preview["id"], reply
    return reply


def top(page, source):
    if source == review.B:
        conversation.open_b(page)
    else:
        cad.focus_model(page, source)
        button(cad.focused(page), "顶视图").click()


def attachment_draft(page, sid, a, b):
    path = f"/v1/sessions/{sid}/messages"

    def messages(url):
        return urlsplit(url).path == path

    draft = page.get_by_label("标注附件", exact=True)
    checks = draft.get_by_role("checkbox")
    textbox = page.get_by_role("textbox", name="对话草稿")

    def chip(text):
        return draft.get_by_role("checkbox", name=f"附带标注 {text}", exact=True)

    sent_text, newer_text = "检查公开样件的顶点与外边环", "发送尚未结束时的新标注"
    top(page, review.B)
    canvas = cad.focused(page).locator(".model-canvas")
    vertex = save_mark(page, b, "点", (-24, -24))
    assert vertex["reference"]["kind"] == "edge" and vertex["text"].startswith("顶点 · 边 "), vertex
    expect(chip(vertex["text"])).to_be_checked()
    edge = save_mark(page, b, "线", (-24, 0), "暂存待取消的直边")
    assert edge["reference"]["kind"] == "edge" and edge["reference"]["entity_id"] == "fan-seat/edge-0002", edge
    expect(chip(edge["text"])).to_be_checked()
    face = save_mark(page, b, "面", (10, 10), "随后移除的顶面")
    assert face["reference"]["kind"] == "face", face
    expect(chip(face["text"])).to_be_checked()
    edge_check = chip(edge["text"])
    edge_check.uncheck()
    button(draft, f"移除草稿附件 {face['text']}").click()
    expect(chip(face["text"])).to_have_count(0)
    expect(edge_check).not_to_be_checked()
    expect(checks).to_have_count(2)

    choose(page, "标注", "环选")
    ring_dialog = page.get_by_role("dialog", name="选择 CAD 边环")

    def ambiguous():
        return cad.response_to(page, "edge_loops", lambda: cad.click_cad(page, -24, 0))

    options = ambiguous()
    assert options["status"] == "ambiguous" and len(options["candidates"]) == 2
    all_loops = options["candidates"]
    for candidate in all_loops:
        assert len(candidate["edge_references"]) == 4
        assert any(ref["element_id"] == edge["reference"]["entity_id"].split("/")[-1] for ref in candidate["edge_references"])
    boundaries = {loop["loop_id"]: " / ".join(item["face_reference"]["element_id"] for item in loop["face_boundaries"]) for loop in all_loops}
    labels = {key: f"{value} · 4 条边" for key, value in boundaries.items()}
    choice = {key: button(ring_dialog, name) for key, name in labels.items()}
    picked, other = all_loops
    expect(ring_dialog.get_by_role("button", name=re.compile("条边"))).to_have_count(2)
    for loop in (picked, other):
        candidate = choice[loop["loop_id"]]
        candidate.hover()
        expect(candidate).to_have_attribute("aria-pressed", "true")
        expect(canvas).to_have_attribute("data-highlighted-edges", "4")
        expect(checks).to_have_count(2)
    button(ring_dialog, "关闭边环候选").click()
    expect(ring_dialog).to_have_count(0)
    expect(checks).to_have_count(2)
    reopened = ambiguous()
    assert {loop["loop_id"] for loop in reopened["candidates"]} == set(labels)
    choice[picked["loop_id"]].click()
    expect(ring_dialog).to_have_count(0)
    ring_label = "CAD 边环 · 4 条边"
    expect(chip(ring_label)).to_be_checked()
    expect(checks).to_have_count(3)
    expect(canvas).to_have_attribute("data-highlighted-edges", "4")
    assert page.request.get(path).json() == []

    delayed = []
    def hold(route):
        delayed.append((route, route.fetch(timeout=30000)))
    textbox.fill(sent_text)
    page.route(messages, hold, times=1)
    with page.expect_request(lambda req: messages(req.url) and req.method == "POST") as post:
        button(page, "发送消息").click()
    payload = post.value.post_data_json
    by_kind = {item["source"]["kind"]: item for item in payload["attachments"]}
    assert len(payload["attachments"]) == 2 and set(by_kind) == {"annotation", "edge_loop"}, payload
    assert all(item["preview_id"] == b["id"] for item in by_kind.values())
    assert by_kind["annotation"]["source"]["annotation_id"] == vertex["id"]
    point = by_kind["annotation"]["source"]["view"]["point"]
    assert math.dist(point, (-24, -24, 6)) < 1e-5, point

    top(page, review.A)
    latest = save_mark(page, a, "面", (10, 10), "发送期间在初版加的标注")
    assert latest["reference"]["kind"] == "face"
    textbox.fill(newer_text)
    expect(chip(latest["text"])).to_be_checked()
    expect(checks).to_have_count(4)
    route, response = fixture.wait_for(page, "真实回执未到达", lambda: delayed and delayed[0])
    record = fixture.reply(response, 201)
    actual_ring = next(item["source"]["ring"] for item in record["attachments"] if item["source"]["kind"] == "edge_loop")
    assert actual_ring["loop_id"] == picked["loop_id"]
    assert actual_ring["edge_references"] == picked["edge_references"]
    route.fulfill(response=response)
    expect(textbox).to_have_value(newer_text)
    expect(checks).to_have_count(2)
    expect(chip(latest["text"])).to_be_checked()
    expect(edge_check).not_to_be_checked()
    expect(chip(ring_label)).to_have_count(0)
    expect(chip(vertex["text"])).to_have_count(0)
    assert page.request.get(path).json() == [record]

    page.reload()
    top(page, review.A)
    history = page.get_by_role("article", name="已发送消息").filter(has_text=sent_text).get_by_label("已发送附件", exact=True)
    expect(history.get_by_role("button")).to_have_count(2)
    button(history, ring_label).click()
    expect(cad.focused(page).locator(".model-canvas")).to_have_attribute("data-preview-id", b["id"])
    expect(cad.focused(page).locator(".model-canvas")).to_have_attribute("data-highlighted-edges", "4")
    top(page, review.A)
    button(history, vertex["text"]).click()
    expect(cad.focused(page).locator(".model-canvas")).to_have_attribute("data-preview-id", b["id"])
    expect(cad.focused(page).locator("[data-selection=edge]")).to_contain_text(vertex["reference"]["entity_id"].split("/")[-1])
    expect(cad.focused(page).locator(".coordinates")).to_contain_text("X -24.00")
    expect(cad.focused(page).locator(".coordinates")).to_contain_text("Y -24.00")
    expect(cad.focused(page).locator(".coordinates")).to_contain_text("Z 6.00")
    expect(chip(latest["text"])).to_be_checked()
    expect(edge_check).not_to_be_checked()
    print("UE-05 passed: geometry annotations, shared-edge loops, draft send and original-version replay.", flush=True)


def rects(page):
    return page.evaluate("""() => {
        const rect = sel => {
            const el = document.querySelector(sel);
            if (!el) return null;
            const {top, bottom, left, right, height} = el.getBoundingClientRect();
            return {top, bottom, left, right, height};
        };
        return {window: innerHeight, center: rect('.dock-center'), fine: rect('.editor-pane[data-focused] .cut-fine'),
                stack: rect('.floating-stack'), header: rect('.floating-stack .tool-window-header')};
    }""")


def short_window(page):
    top(page, review.B)
    cut = cad.open_cut(page, 1, "XY", (2,-3,3), 8.10)
    assert cut["status"] == "intersected"
    top(page, review.B)
    choose(page, "剖面", "对齐参照 · 平行面")
    with page.expect_response(lambda res: res.ok and res.url.endswith("/cad-review") and res.request.method == "POST" and
                              res.request.post_data_json["operation"] == "section"):
        cad.response_to(page, "pick_direction", lambda: cad.click_cad(page, 10, 10))
    choose(page, "剖面", "打开剖面")
    angle = cad.focused(page).get_by_role("spinbutton", name="倾角（°）", exact=True)
    expect(angle).to_be_disabled()
    pin = button(page, "钉住导航器")
    unalign = button(cad.focused(page), "解除对齐")
    issues = []
    for width, height in [(1560, 990), (1180, 540), (1180, 519), (1180, 515), (1180, 500), (1180, 420), (1180, 360)]:
        page.set_viewport_size({"width": width, "height": height})
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        bounds = rects(page)
        pin.click(trial=True, timeout=4000)
        unalign.click(trial=True, timeout=4000)
        if bounds["stack"]["bottom"] > min(height, bounds["center"]["bottom"]) + 1:
            issues.append((width, height, bounds["stack"]["bottom"]))
    assert not issues, f"floating navigator exceeds its visible area: {issues}"
    floating = page.locator(".floating-stack")
    expect(floating).to_have_attribute("data-scrollable", "")
    center = floating.bounding_box()
    page.mouse.move(center["x"] + center["width"] / 2, center["y"] + center["height"] - 15)
    page.mouse.wheel(0, 600)
    fixture.wait_for(page, "floating navigator did not scroll", lambda: floating.evaluate("node => node.scrollTop > 0"))
    expect(floating.locator(".navigator-caption")).to_be_in_viewport()
    page.mouse.wheel(0, -600)
    fixture.wait_for(page, "floating navigator did not return to its header", lambda: floating.evaluate("node => node.scrollTop === 0"))
    unalign.click()
    expect(angle).to_be_enabled()
    button(page, "折叠导航器").click()
    assert floating.get_attribute("data-scrollable") is None
    button(page, "展开导航器").click()
    page.set_viewport_size({"width": 1560, "height": 990})
    expect(floating).not_to_have_attribute("data-scrollable", "")
    expect(floating.locator(".navigator-caption")).to_be_in_viewport()
    pin.click()
    expect(page.locator(".dock-right").get_by_role("region", name="导航器")).to_be_visible()
    print("UE-06 short workbench passed: alignment, navigation, scrolling and resize.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=ROOT / "target/release")
    parser.add_argument("--web-dir", type=Path, default=ROOT / "web/dist")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()

    with TemporaryDirectory(prefix="workbench-annotation-") as temporary:
        case = Path(temporary)
        output = case / "out"
        output.mkdir()
        bins = args.bin_dir.resolve()
        deploy = LoopbackWorkbench(case / "db", output, bins, args.web_dir.resolve())
        try:
            url = deploy.start("workbench-annotation")
            with sync_playwright() as playwright:
                expect.set_options(timeout=15000)
                browser = playwright.chromium.launch(executable_path=args.chromium, args=[
                    "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
                    "--no-proxy-server",
                ])
                try:
                    context = browser.new_context(base_url=url, viewport={"width": 1560, "height": 990})
                    session, initial, revised = fixture.seed(context.request, url, bins)
                    page = context.new_page()
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(f"/?session={session}")
                    attachment_draft(page, session, initial, revised)
                    short_window(page)
                    assert not errors, errors
                finally:
                    browser.close()
        finally:
            deploy.stop()


if __name__ == "__main__":
    main()

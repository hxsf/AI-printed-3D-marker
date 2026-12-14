#!/usr/bin/env python3
"""Check the public workbench with its real CAD service and a fresh browser profile."""
import argparse
from hashlib import sha256
from importlib import import_module
import json

from playwright.sync_api import Error, expect, sync_playwright

cad = import_module("check-cad-review")
conversation = import_module("check-conversation")
button, choose, focused = cad.button, cad.choose, cad.focused


def check(page, url):
    assets = set()

    def collect_assets(response):
        if response.url.endswith(("/model.glb", "/section.json")):
            assets.add(response.url)

    page.on("response", collect_assets)
    page.goto(url)
    cad.focus_model(page, cad.A)
    expect(page.get_by_text("归档 · 切面只读", exact=True)).to_be_visible()
    expect(page.locator(".cut-fine")).to_have_count(0)

    def hashes():
        result = {}
        for path in sorted(original):
            reply = page.request.get(path)
            assert reply.ok
            result[path] = sha256(reply.body()).hexdigest()
        return result

    original = set(assets)
    assert {path.split("/")[-1] for path in original} == {"model.glb", "section.json"}, original
    before = hashes()
    button(focused(page), "顶视图").click()
    selector = page.get_by_label("当前切面")
    model = focused(page).locator(".model-canvas")
    prompt = page.get_by_text("吸附法线外一点定面 · Esc 取消", exact=True)
    button(page, "剖面工具菜单").click()
    for label in ("对齐参照 · 平行面", "三维拖动", "坐标／角度"):
        expect(button(page, label)).to_be_disabled()
    page.keyboard.press("Escape")
    expect(selector).to_have_count(0)
    for kind, x, y, text in (("点", -24, 24, "顶点"), ("边", -24, 0, "边上落点"), ("表面", 10, 10, "面内落点")):
        choose(page, "选择", kind)
        cad.click_cad(page, x, y)
        cad.base.selected(page, text)

    def pick(x, y):
        return cad.response_to(page, "pick_direction", lambda: cad.click_cad(page, x, y))

    def first():
        button(focused(page), "顶视图").click()
        choose(page, "剖面", "法向 · 选面")
        planes = model.get_attribute("data-planes")
        p = pick(10, 10)
        expect(prompt).to_be_visible()
        expect(selector).to_have_count(0)
        expect(model).to_have_attribute("data-planes", planes)
        return p

    first()
    page.keyboard.press("Escape")
    expect(prompt).to_have_count(0)
    first()
    choose(page, "选择", "边")
    expect(prompt).to_have_count(0)
    # Delay a real response, never substitute geometry or application state.
    held = []

    def hold(route):
        held.append(route)

    def delayed_response():
        # Chromium sends the request event before dispatching the route handler.
        for _ in range(100):
            if held:
                return held[0].fetch()
            page.wait_for_timeout(20)
        raise AssertionError("CAD request was not intercepted")

    def release(response):
        route = held.pop()
        assert response.ok, (response.status, response.text())
        try:
            route.fulfill(response=response)
        except Error as error:
            if "abort" not in str(error).lower() and "cancel" not in str(error).lower():
                raise

    for switch_snapshot in (False, True):
        first()
        page.route(cad.CAD_ROUTE, hold, times=1)
        with page.expect_request("**/cad-review"):
            cad.click_cad(page, -10, 10)
        delayed = delayed_response()
        if switch_snapshot:
            button(page, "打开预览 " + cad.B).click()
            cad.focus_model(page)
            cad.focus_model(page, cad.A)
        else:
            page.keyboard.press("Escape")
        expect(prompt).to_have_count(0)
        release(delayed)
        expect(selector).to_have_count(0)

    top = first()
    pick(10, 10)
    expect(page.get_by_text("第二点太靠近法线，请重选法线外一点", exact=True)).to_be_visible()
    expect(selector).to_have_count(0)
    q = pick(-10, 10)
    expect(prompt).to_have_count(0)
    a = cad.response_to(page, "section", lambda: choose(page, "剖面", "打开剖面"))
    assert top["direction_kind"] == "face_normal" and abs(top["direction"][2]) > 0.999999
    assert abs(q["point_mm"][2] - top["point_mm"][2]) < 1e-8
    cad.assert_line_section(top, q, a)
    assert a["status"] == "intersected" and abs(a["plane"]["normal"][2]) < 1e-8
    expect(cad.drawing(focused(page))).to_be_visible()
    print("line and point", top["point_mm"], top["direction"], q["point_mm"], a["plane"], flush=True)

    b = cad.open_cut(page, 2, "XY", (0, 0, 3), source=cad.A)
    assert b["status"] == "intersected"
    cad.cut_tab(page, 1, cad.A).click()
    expect(selector).to_have_value(a["section_id"])
    expect(cad.drawing(focused(page))).to_have_attribute("data-section-digest", a["brep"]["sha256"])
    cad.field(focused(page), "剖面精调步进", 0.25)
    offset = focused(page).get_by_label("法向偏移（mm）", exact=True)
    moved = cad.response_to(page, "section", lambda: offset.press("ArrowUp"))
    assert moved["section_id"] == a["section_id"] and moved["revision"] > a["revision"]
    expect(offset).to_have_value("0.25")
    focused(page).get_by_label("精调旋转轴").select_option("0")
    turned = cad.response_to(page, "section", lambda: cad.field(focused(page), "倾角（°）", 5))
    assert turned["plane"]["normal"] != moved["plane"]["normal"]
    empty = cad.response_to(page, "section", lambda: offset.fill("80"))
    assert empty["status"] == "empty"
    expect(focused(page).get_by_text("空剖面", exact=True)).to_be_visible()
    restored = cad.response_to(page, "section", lambda: offset.fill("0"))
    assert restored["status"] == "intersected"
    expect(cad.drawing(focused(page))).to_be_visible()
    choose(page, "标注", "轮廓")
    edge = max(restored["edges"], key=lambda item: item["length_mm"])
    conversation.selected_path(page, edge["brep_edge_ordinal"])
    label = f"剖面轮廓 · 切面 1 · 修订 {restored['revision']}"
    attachment = button(page.get_by_label("标注附件", exact=True), label)
    expect(attachment).to_be_visible()
    button(page, "关闭标签 切面 1").click()
    expect(cad.cut_tab(page, 1, cad.A)).to_have_count(0)
    expect(selector.locator("option")).to_have_count(2)
    cad.focus_model(page, cad.A)
    choose(page, "标注", "面")
    selector.select_option(value=b["section_id"])
    selector.select_option(value=a["section_id"])
    expect(button(page, "拖动切面法向箭头")).to_be_visible()
    cad.click_cad(page, 10, 10)
    expect(page.get_by_role("dialog")).to_have_count(0)
    expect(selector).to_have_value(a["section_id"])
    reopened = cad.response_to(page, "section", lambda: choose(page, "剖面", "打开剖面"))
    assert reopened["brep"] == restored["brep"]
    button(page, "隐藏选中切面").click()
    expect(button(page, "显示选中切面")).to_be_visible()
    button(page, "移动选中切面").click()
    expect(button(page, "隐藏选中切面")).to_be_visible()
    arrow = button(page, "拖动切面法向箭头")
    adjusted = cad.response_to(page, "section", lambda: arrow.press("ArrowUp"))
    assert adjusted["section_id"] == a["section_id"] and adjusted["revision"] > restored["revision"]
    page.route(cad.CAD_ROUTE, hold, times=1)
    with page.expect_request("**/cad-review"):
        arrow.press("ArrowUp")
    delayed = delayed_response()
    button(page, "删除切面 1").click()
    release(delayed)
    expect(cad.cut_tab(page, 1, cad.A)).to_have_count(0)
    expect(selector).to_have_value(b["section_id"])
    expect(selector.locator("option")).to_have_count(1)

    def verify_remaining():
        cad.cut_tab(page, 2, cad.A).click()
        drawing = cad.drawing(focused(page))
        expect(drawing).to_have_attribute("data-section-digest", b["brep"]["sha256"], timeout=15000)
        expect(drawing).to_have_attribute("data-section-revision", str(b["revision"]))
        attachment.click()
        replay = focused(page).get_by_label("只读剖面回放", exact=True)
        expect(replay).to_have_attribute("data-section-digest", restored["brep"]["sha256"], timeout=15000)
        expect(replay.locator("[data-selected]")).to_have_count(1)
        expect(focused(page).locator(".cut-fine")).to_have_count(0)
        expect(focused(page).get_by_text("回放 · 切面只读", exact=True)).to_be_visible()
        expect(selector).to_have_value(b["section_id"])

    verify_remaining()
    page.reload()
    cad.focus_model(page, cad.A)
    expect(selector.locator("option")).to_have_count(1)
    expect(cad.cut_tab(page, 1, cad.A)).to_have_count(0)
    verify_remaining()
    cad.focus_model(page, cad.A)
    choose(page, "剖面", "打开剖面 归档")
    expect(focused(page).get_by_text("归档 · 切面只读", exact=True)).to_be_visible()
    expect(focused(page).locator(".cut-fine")).to_have_count(0)
    assert hashes() == before
    cad.focus_model(page, cad.A)
    choose(page, "剖面", "新建切面")
    button(page, "完成").click()
    expect(selector.locator("option")).to_have_count(2)
    assert len(set(selector.locator("option").all_text_contents())) == 2
    assert selector.input_value() not in (a["section_id"], b["section_id"])
    button(page, "删除切面 1").click()
    expect(selector).to_have_value(b["section_id"])
    print(json.dumps({"deleted": a["section_id"], "replay": restored["brep"]["sha256"],
                      "retained": b["section_id"], "retained_brep": b["brep"]["sha256"],
                      "immutable_assets": before}, indent=2))

def check_floating_navigator(page, url):
    page.goto(url)
    section = cad.open_cut(page, 1, "XZ", (0, 18, 0), source=cad.A)
    drawing = cad.drawing(focused(page))
    expect(drawing).to_have_attribute("data-section-digest", section["brep"]["sha256"])
    choose(page, "标注", "轮廓")
    floating = page.locator('.tool-floating[data-tool="navigator"]')
    expect(floating.locator(".model-mini")).to_have_attribute("data-state", "ready")
    body = floating.locator(".tool-window-content")
    points = drawing.locator(".section-edge-hit").evaluate_all("""paths => paths.map(path => {
        const p = path.getPointAtLength(path.getTotalLength() / 2).matrixTransform(path.getScreenCTM())
        return {x: p.x, y: p.y, name: path.getAttribute('aria-label')}
    })""")
    box = body.bounding_box()

    def covered(p):
        return (box["x"] < p["x"] < box["x"] + box["width"] and
                box["y"] < p["y"] < box["y"] + box["height"])

    # This is the previously blocked midpoint. Check actual hit, hover and
    # attachment creation, including an ordinary contour outside the overview.
    target = next(p for p in points if p["name"] == "标注剖面轮廓 5")
    assert covered(target), (box, target)
    other = next(p for p in points if p["x"] < box["x"] - 30)
    attachments = page.get_by_label("标注附件", exact=True).get_by_role("checkbox")
    for count, point in enumerate((target, other), start=1):
        page.mouse.move(point["x"], point["y"])
        ordinal = point["name"].split()[-1]
        expect(drawing).to_have_attribute("data-hover-reference", ordinal)
        expect(body).to_have_css("opacity", "0.12")
        page.mouse.click(point["x"], point["y"])
        expect(drawing).to_have_attribute("data-pick-reference", ordinal)
        expect(attachments).to_have_count(count)
        expect(floating).to_be_visible()
        print("picked", point, "attachments", count)

    button(floating, "折叠导航器").click()
    expect(body).to_be_hidden()
    button(floating, "展开导航器").click()
    expect(body).to_be_visible()
    expect(body).to_have_css("opacity", "1")
    button(floating, "关闭导航器").click()
    expect(floating).to_have_count(0)
    button(page, "导航器").click()
    expect(floating.locator(".model-mini")).to_have_attribute("data-state", "ready")
    button(floating, "钉住导航器").click()
    pinned = page.locator('.dock-right [data-tool="navigator"]')
    expect(pinned.locator(".model-mini")).to_have_attribute("data-state", "ready")
    expect(pinned).to_be_visible()
    expect(attachments).to_have_count(2)
    expect(drawing).to_have_attribute("data-section-digest", section["brep"]["sha256"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:3000/")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        page = browser.new_page(viewport={"width": 1540, "height": 960})
        page.set_default_timeout(12000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        check(page, args.url)
        page.close()
        page = browser.new_page(viewport={"width": 1280, "height": 820})
        page.on("pageerror", lambda error: errors.append(str(error)))
        check_floating_navigator(page, args.url)
        assert not errors, errors
        print("PASS", browser.version)
        browser.close()


if __name__ == "__main__":
    main()

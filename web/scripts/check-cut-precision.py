#!/usr/bin/env python3
"""Check fine and 3D edits on a face-normal cut in the public A/B workbench."""
import argparse
from importlib import import_module
import math
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

cad = import_module("check-cad-review")
button, choose, focused = cad.button, cad.choose, cad.focused


def scrub(page, name, pixels):
    slider = page.get_by_label(name + "滑块")
    step = float(page.get_by_label("剖面精调步进").input_value())
    box = slider.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    start = float(slider.input_value())
    requests = []

    def observe(request):
        if request.url.endswith("/cad-review"):
            requests.append(request.post_data_json)

    page.on("request", observe)
    page.mouse.move(x, y)
    page.mouse.down()
    try:
        for i in range(abs(pixels) + 1):
            delta = i if pixels > 0 else -i
            page.mouse.move(x + delta, y)
            assert abs(float(slider.input_value()) - (start + delta * step)) < 1e-8
        # Hold past the CAD debounce. Only the mesh should update before pointerup.
        expect(page.get_by_label("GLB 网格粗剖预览")).to_be_visible()
        page.wait_for_timeout(340)
        assert not requests, requests
    finally:
        page.remove_listener("request", observe)
        page.mouse.up()
    low, current, high = slider.evaluate("s => [+s.min, s.valueAsNumber, +s.max]")
    assert abs(low + high - 2 * current) < 1e-8
    print(name, box["width"], "px", start, "→", current, "step", step)


def check(page, url, output):
    def capture(name):
        if output:
            page.screenshot(path=output / f"{name}.png")

    page.goto(url)
    cad.focus_model(page, cad.A)
    button(focused(page), "顶视图").click()
    choose(page, "剖面", "法向 · 选面")
    selector = page.get_by_label("当前切面")
    model = focused(page).locator(".model-canvas")
    planes = model.get_attribute("data-planes")

    # At opposite orbit limits, mirrored screen coordinates hit the same XY
    # on the two faces. Whole-pixel offsets avoid rounding a click off the line.
    rect = model.bounding_box()
    cx, cy = rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] / 2
    scale = min(rect["width"], rect["height"]) / (48 * 1.55)
    dx, dy = round(14 * scale), round(10 * scale)

    def orbit(turns):
        half = turns * rect["height"] / 2
        cad.drag(page, cx, cy - half, cx, cy + half)

    def pick(x, y):
        return cad.response_to(page, "pick_direction", lambda: page.mouse.click(cx + x, cy + y))

    def rejected():
        expect(page.get_by_text("第二点太靠近法线，请重选法线外一点", exact=True)).to_be_visible()
        expect(model).to_have_attribute("data-planes", planes)
        expect(selector).to_have_count(0)

    orbit(0.05)
    p = pick(dx, -dy)
    expect(page.get_by_text("吸附法线外一点定面 · Esc 取消", exact=True)).to_be_visible()
    expect(selector).to_have_count(0)
    pick(dx, -dy)
    rejected()
    orbit(-0.12)
    capture("01-normal")
    orbit(-0.6)
    opposite = pick(dx, dy)
    distance = math.dist(p["point_mm"][:2], opposite["point_mm"][:2])
    assert distance <= 1e-6 and abs(p["point_mm"][2] - opposite["point_mm"][2] - 6) < 1e-8
    rejected()
    print("opposite face, distance to line (mm)", distance)
    capture("02-collinear")
    orbit(0.6)
    q = pick(-dx, -dy)
    cut = cad.response_to(page, "section", lambda: choose(page, "剖面", "打开剖面"))
    cad.assert_line_section(p, q, cut)
    assert math.dist(cut["plane"]["normal"], [0, -1, 0]) < 1e-8
    assert math.dist(cut["plane"]["origin"], p["point_mm"]) < 1e-8
    expect(selector.locator("option")).to_have_count(1)
    expect(cad.drawing(page)).to_be_visible()
    print("normal cut", p["point_mm"], q["point_mm"], cut["plane"]["normal"], flush=True)

    def axis(label):
        control = page.get_by_label(label)
        expect(control).to_have_value("0")
        expect(control.locator('option[value="1"]')).to_be_disabled()

    def edit(action, degrees):
        nonlocal cut
        result = cad.response_to(page, "section", action)
        assert result["section_id"] == cut["section_id"] and result["revision"] > cut["revision"]
        assert result["status"] == "intersected"
        expect(cad.drawing(page)).to_have_attribute("data-section-revision", str(result["revision"]))
        angle = math.radians(degrees)
        normal = [0, -math.cos(angle), -math.sin(angle)]
        assert math.dist(result["plane"]["normal"], normal) < 1e-8
        length = float(page.get_by_label("法向偏移（mm）", exact=True).input_value())
        origin = [x + length * n for x, n in zip(p["point_mm"], normal, strict=True)]
        assert math.dist(result["plane"]["origin"], origin) < 1e-8
        expect(page.get_by_label("倾角（°）", exact=True)).to_have_value(str(degrees))
        cut = result
        print("revision", cut["revision"], degrees, "deg", length, "mm", cut["plane"]["normal"], flush=True)
        return length

    axis("精调旋转轴")
    edit(lambda: cad.field(focused(page), "倾角（°）", 8.10), 8.1)
    edit(lambda: scrub(page, "倾角", 2), 8.12)
    other = cad.open_cut(page, 2, "XY", (0, 0, 3), source=cad.A)
    expect(selector).to_have_value(other["section_id"])
    selector.select_option(value=cut["section_id"])
    axis("三维旋转轴")
    cad.cut_tab(page, 1, cad.A).click()
    expect(cad.drawing(page)).to_have_attribute("data-section-digest", cut["brep"]["sha256"], timeout=15000)

    def drag_handle(label, dx, dy):
        box = button(page, label).bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        cad.drag(page, x, y, x + dx, y + dy)

    edit(lambda: drag_handle("拖动切面旋转手柄", 15, 0), 14.12)
    offset = edit(lambda: drag_handle("拖动切面法向箭头", 0, 8), 14.12)
    assert offset > 0
    cad.field(page, "剖面精调步进", 0.025)
    fine = edit(lambda: scrub(page, "法向偏移", -3), 14.12)
    assert abs(fine - (offset - 0.075)) < 1e-8
    if output:
        button(page, "折叠导航器").click()
        capture("03-edited")
    button(page, "删除切面 1").click()
    expect(cad.cut_tab(page, 1, cad.A)).to_have_count(0)
    expect(selector.locator("option")).to_have_count(1)
    expect(selector).to_have_value(other["section_id"])
    cad.cut_tab(page, 2, cad.A).click()
    expect(cad.drawing(page)).to_have_attribute("data-section-digest", other["brep"]["sha256"], timeout=15000)
    expect(cad.drawing(page)).to_have_attribute("data-section-revision", str(other["revision"]))
    capture("04-retained")
    print("removed", cut["section_id"], "retained", other["section_id"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:5173/")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--output", type=Path, help="Optional directory for interaction screenshots")
    args = parser.parse_args()
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        page = browser.new_page(viewport={"width": 1280, "height": 840})
        page.set_default_timeout(12000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        check(page, args.url, args.output)
        assert not errors, errors
        print("PASS", browser.version)
        browser.close()


if __name__ == "__main__":
    main()

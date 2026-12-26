#!/usr/bin/env python3
"""Exercise UE-01–04 with real pointer and keyboard events on the public A/B CAD snapshots."""
import argparse
from importlib import import_module
import json
import math
import struct
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

review = import_module("check-review")
cad = import_module("check-cad-review")
button, choose = review.button, review.choose
A, B = review.A, review.B
TOP = "fan-seat/edge-0014"
SHOULDER = "fan-seat/edge-0031"
FIXTURE_B = Path(__file__).resolve().parents[2] / "artifacts" / "cad-sample" / "b-counterbore"


def circle_sample_junction():
    archive = (FIXTURE_B / "model.glb").read_bytes()
    json_size = struct.unpack_from("<I", archive, 12)[0]
    metadata = json.loads(archive[20:20 + json_size])
    index = json.loads((FIXTURE_B / "geometry-index.json").read_bytes())
    edge = next(edge for edge in index["edges"] if edge["element_id"] == "edge-0014")
    node = metadata["nodes"][edge["glb_node"]]
    primitive = metadata["meshes"][node["mesh"]]["primitives"][0]
    accessor = metadata["accessors"][primitive["attributes"]["POSITION"]]
    view = metadata["bufferViews"][accessor["bufferView"]]
    origin = 28 + json_size + view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
    stride = view.get("byteStride", 12)
    assert accessor["count"] == 2 * edge["segment_count"] == 106
    i = edge["segment_count"] // 4 * 2 + 1
    x, y, z = struct.unpack_from("<3f", archive, origin + i * stride)
    assert (x, y, z) == struct.unpack_from("<3f", archive, origin + (i + 1) * stride)
    return 1000 * x, -1000 * z, 1000 * y


def model(page):
    return cad.focused(page).locator(".model-canvas")


def pose(page):
    view_id = model(page).evaluate("node => node.closest('[role=tabpanel]').id.slice('viewer-'.length)")
    return page.evaluate("""id => JSON.parse(localStorage.getItem('marker-workbench/views-v1'))[id].pose""", view_id)


def project(page, point, longest_mm=48):
    camera = pose(page)
    rect = model(page).bounding_box()

    def diff(a, b):
        return tuple(x - y for x, y in zip(a, b, strict=True))

    def unit(v):
        return tuple(x / math.hypot(*v) for x in v)

    def dot(a, b):
        return sum(x * y for x, y in zip(a, b, strict=True))

    def cross(a, b):
        return a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]

    forward = unit(diff(camera["position"], camera["target"]))
    right = unit(cross((0, 1, 0), forward))
    up = cross(forward, right)
    x, y, z = point
    sample = diff((x / 1000, z / 1000, -y / 1000), camera["target"])
    scale = min(rect["width"], rect["height"]) * camera["zoom"] / (longest_mm / 1000 * 1.55)
    return (rect["x"] + rect["width"] / 2 + dot(sample, right) * scale,
            rect["y"] + rect["height"] / 2 - dot(sample, up) * scale)


def hover_model(page, point, reference, z, snap=None):
    screen = project(page, point)
    page.mouse.move(*screen)
    canvas = model(page)
    expect(canvas).to_have_attribute("data-hover-reference", reference)
    if snap:
        expect(canvas).to_have_attribute("data-hover-kind", snap)
    anchor = tuple(map(float, canvas.get_attribute("data-hover-anchor").split(",")))
    assert math.isclose(anchor[2], z, abs_tol=0.02), (anchor, z)
    return screen, anchor


def assert_confirmed(page, reference, anchor):
    expect(model(page)).to_have_attribute("data-pick-reference", reference)
    confirmed = tuple(map(float, model(page).get_attribute("data-pick-anchor").split(",")))
    assert math.dist(confirmed, anchor) < 0.001


def select_circle(page, point, reference, z):
    screen, anchor = hover_model(page, point, reference, z, "edge")
    result = cad.response_to(page, "measure_circle", lambda: page.mouse.click(*screen))
    assert result["reference"]["element_id"] == reference.split("/")[-1]
    assert result["status"] == "measured" and math.isclose(result["diameter_mm"], 7)
    assert math.isclose(result["centre_mm"][2], z, abs_tol=1e-8)
    assert_confirmed(page, reference, anchor)
    expect(cad.focused(page).get_by_label("测量读数")).to_contain_text("Ø7.00 mm")
    return {"api_reference": result["reference"], "pick_mm": anchor, "diameter_mm": result["diameter_mm"]}


def activate_model(page, version):
    tab = page.get_by_role("tab", name=f"模型 · fan-seat · {version}", exact=True)
    if not tab.count():
        button(page, f"打开预览 {version}").click()
    cad.focus_model(page, version)
    button(cad.focused(page), "顶视图").click()


def section_xy(page, result, edge, fraction=0.48):
    drawing = cad.drawing(cad.focused(page))
    index = result["edges"].index(edge)
    return drawing.locator("polyline").nth(index).evaluate("""(node, fraction) => {
        const point = node.getPointAtLength(node.getTotalLength() * fraction).matrixTransform(node.getScreenCTM());
        return [point.x, point.y];
    }""", fraction)


def section_hole(result, geometry):
    return next(edge for edge in result["edges"] if edge["geometry_type"] == geometry and
                math.dist(edge["centre_mm"][:2], (18, 18)) < 1)


def drag(page, start, offset, button_name):
    page.mouse.move(*start)
    page.mouse.down(button=button_name)
    page.mouse.move(start[0] + offset[0], start[1] + offset[1], steps=8)
    page.mouse.up(button=button_name)


def section_check(page, result, diameter, output, tag):
    assert result["status"] == "intersected"
    edge = section_hole(result, "CIRCLE")
    choose(page, "测量", "孔径")
    screen = section_xy(page, result, edge)
    drawing = cad.drawing(cad.focused(page))
    page.mouse.move(*screen)
    expect(drawing).to_have_attribute("data-hover-reference", str(edge["brep_edge_ordinal"]))
    anchor = drawing.get_attribute("data-hover-anchor")
    page.mouse.click(*screen)
    expect(drawing).to_have_attribute("data-pick-reference", str(edge["brep_edge_ordinal"]))
    expect(drawing).to_have_attribute("data-pick-anchor", anchor)
    readout = cad.focused(page).get_by_label("测量读数")
    expect(readout).to_contain_text(f"Ø{diameter:.2f} mm")
    button(cad.focused(page), "翻转剖面观察方向").click()
    expect(readout).to_contain_text(f"Ø{diameter:.2f} mm")
    page.mouse.move(*section_xy(page, result, edge))
    page.mouse.wheel(0, -100)
    expect(readout).to_contain_text(f"Ø{diameter:.2f} mm")
    choose(page, "布局", "双行")
    expect(button(page.get_by_role("toolbar"), "旋转视图")).to_be_disabled()
    expect(button(page.get_by_role("toolbar"), "打开剖面 归档")).to_be_disabled()
    button(page.get_by_role("toolbar"), "移动 Auto").click()
    point_before = section_xy(page, result, edge)
    drag(page, point_before, (-22, 14), "left")
    point_after = section_xy(page, result, edge)
    assert math.dist(point_after, (point_before[0] - 22, point_before[1] + 14)) < 1
    expect(drawing).to_have_attribute("data-section-revision", str(result["revision"]))
    expect(readout).to_contain_text(f"Ø{diameter:.2f} mm")
    choose(page, "布局", "单行")
    page.screenshot(path=output / f"section-{tag}.png")
    # Distances use the kernel's two endpoints of a real straight section edge.
    line = next(edge for edge in result["edges"] if edge["geometry_type"] == "LINE")
    choose(page, "测量", "两点距离")
    button(cad.focused(page), "适合剖面窗口").click()
    page.mouse.click(*section_xy(page, result, line, 0))
    expect(readout).to_have_attribute("data-phase", "first")
    page.mouse.click(*section_xy(page, result, line, 1))
    expect(readout).to_contain_text(f"{line['length_mm']:.2f} mm")
    expect(drawing.locator(".measurement-line")).to_have_count(1)
    page.keyboard.press("Escape")
    expect(readout).to_have_count(0)
    choose(page, "测量", "孔径")
    page.mouse.click(*section_xy(page, result, line))
    expect(readout).to_have_attribute("data-phase", "error")
    assert "Ø" not in readout.inner_text()
    return {"ordinal": edge["brep_edge_ordinal"], "anchor_mm": list(map(float, anchor.split(","))),
            "diameter_mm": diameter, "endpoint_distance_mm": line["length_mm"],
            "section_revision": result["revision"], "section_brep": result["brep"]["sha256"]}


def run(page, output):
    page.goto(ARGS.url)
    review.model_ready(page)
    button(page, "关闭导航器").click()
    toolbar = page.get_by_role("toolbar", name="公共工具栏")
    expect(toolbar).to_have_attribute("data-density", "single")
    expect(toolbar).to_have_count(1)
    activate_model(page, A)
    button(toolbar, "选择").click()
    expect(toolbar.locator('[data-command="pick-auto"]')).to_have_attribute("aria-pressed", "true")
    button(toolbar, "选择工具菜单").click()
    expect(toolbar.locator(".menu-popover")).not_to_contain_text("Auto")
    page.keyboard.press("Escape")

    activate_model(page, B)
    button(toolbar, "选择").click()
    corner = hover_model(page, (24, 24, 6), "fan-seat/edge-0008", 6, "vertex")
    page.mouse.click(*corner[0])
    assert_confirmed(page, "fan-seat/edge-0008", corner[1])
    rim = (18, 14.5, 6)
    screen, anchor = hover_model(page, rim, TOP, 6, "edge")
    page.mouse.click(*screen)
    assert_confirmed(page, TOP, anchor)
    face = hover_model(page, (8, 18, 6), "fan-seat/face-0003", 6, "face")
    page.mouse.click(*face[0])
    assert_confirmed(page, "fan-seat/face-0003", face[1])
    choose(page, "选择", "点")
    sample = circle_sample_junction()
    screen, join = hover_model(page, sample, TOP, 6, "edge")
    assert math.dist(sample, join) < 0.005
    page.mouse.click(*screen)
    expect(model(page)).to_have_attribute("data-pick-kind", "edge")
    choose(page, "选择", "边")
    page.mouse.click(*project(page, (8, 18, 6)))
    assert model(page).get_attribute("data-pick-reference") is None
    choose(page, "选择", "表面")
    page.mouse.click(*project(page, (30, 0, 6)))
    assert model(page).get_attribute("data-pick-reference") is None

    # Width changes change the projected coordinates, never the selected CAD layer.
    choose(page, "测量", "孔径")
    b_top = select_circle(page, rim, TOP, 6)
    separator = page.get_by_role("separator", name="调整分屏宽度").first
    separator.focus()
    separator.press("ArrowLeft")
    separator.press("ArrowLeft")
    zoom_before = pose(page)["zoom"]
    page.mouse.move(*project(page, rim))
    page.mouse.wheel(0, -170)
    assert pose(page)["zoom"] > zoom_before
    expect(cad.focused(page).get_by_label("测量读数")).to_contain_text("Ø7.00 mm")
    resized = select_circle(page, rim, TOP, 6)
    assert b_top["api_reference"] == resized["api_reference"]
    page.screenshot(path=output / "model-top-light.png")

    # Auto has the same binding before and after layout/theme changes and refresh.
    draft = page.get_by_role("textbox", name="对话草稿")
    draft.fill("浏览器检查中的草稿")
    draft.press("v")
    expect(toolbar.locator('[data-command="measure-diameter"]')).to_have_count(0)
    expect(button(toolbar, "测量工具菜单")).to_have_attribute("data-current", "true")
    choose(page, "布局", "双行")
    expect(toolbar.get_by_role("button", name="孔径", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(toolbar.get_by_role("button", name="移动 Auto", exact=True)).to_have_attribute("aria-keyshortcuts", "H")
    assert toolbar.locator('[data-command$="-auto"]').count() == 5
    expect(button(toolbar, "剖面 Auto")).to_be_visible()
    for name in ("移动", "选择", "测量", "标注", "剖面"):
        expect(button(toolbar, f"{name} Auto")).to_have_count(1)
    button(page, "暗色主题").click()
    expect(page.locator(".workbench")).to_have_attribute("data-theme", "dark")
    expect(cad.focused(page).get_by_label("测量读数")).to_contain_text("Ø7.00 mm")
    draft.fill("浏览器检查中的草稿")
    page.set_viewport_size({"width": 980, "height": 840})
    strip = toolbar.locator(".tool-groups")
    assert strip.evaluate("(el) => el.scrollWidth > el.clientWidth")
    strip.evaluate("(el) => { el.scrollLeft = 0 }")
    expect(button(toolbar, "移动 Auto")).to_be_in_viewport()
    page.screenshot(path=output / "double-dark-narrow-start.png")
    strip.evaluate("(el) => { el.scrollLeft = el.scrollWidth }")
    expect(button(toolbar, "打开剖面 归档")).to_be_in_viewport()
    expect(button(toolbar, "打开剖面 归档")).to_be_enabled()
    page.screenshot(path=output / "double-dark-narrow.png")
    page.reload()
    cad.focus_model(page, B)
    expect(toolbar).to_have_attribute("data-density", "double")
    expect(button(toolbar, "孔径")).to_have_attribute("aria-pressed", "true")
    expect(draft).to_have_value("浏览器检查中的草稿")
    expect(cad.focused(page).get_by_label("测量读数")).to_have_count(0)
    choose(page, "布局", "恢复默认布局")
    expect(toolbar).to_have_attribute("data-density", "single")
    page.set_viewport_size({"width": 1440, "height": 900})
    if button(page, "关闭导航器").count():
        button(page, "关闭导航器").click()
    button(cad.focused(page), "顶视图").click()

    # Actual left/right drags prove pan and orbit change different camera quantities.
    page.evaluate("window.contextMenus = 0; document.addEventListener('contextmenu', e => { if (!e.defaultPrevented) window.contextMenus++ })")
    button(toolbar, "移动").click()
    at = project(page, (0, 0, 6))
    initial = pose(page)
    drag(page, at, (32, 18), "left")
    panned = pose(page)
    assert math.dist(initial["target"], panned["target"]) > 0.001
    assert math.dist([x - y for x, y in zip(initial["position"], initial["target"])],
                     [x - y for x, y in zip(panned["position"], panned["target"])]) < 1e-8
    button(cad.focused(page), "顶视图").click()
    initial = pose(page)
    drag(page, project(page, (0, 0, 6)), (0, -model(page).bounding_box()["height"] * 0.16), "right")
    tilted = pose(page)
    assert math.dist(tilted["target"], initial["target"]) < 1e-8
    assert math.dist(tilted["position"], initial["position"]) > 0.01
    assert page.evaluate("window.contextMenus") == 0

    choose(page, "测量", "孔径")
    lower_rim = (18, 21.5, 4.2)
    shoulder = select_circle(page, lower_rim, SHOULDER, 4.2)
    page.screenshot(path=output / "model-shoulder-dark.png")
    # Distance, mark, and cut submit the same shoulder as the diameter tool.
    button(toolbar, "测量").click()
    start, first = hover_model(page, lower_rim, SHOULDER, 4.2, "edge")
    page.mouse.click(*start)
    end, corner = hover_model(page, (24, 24, 6), "fan-seat/edge-0008", 6, "vertex")
    lower_distance = cad.response_to(page, "measure_distance", lambda: page.mouse.click(*end))
    measured = lower_distance["points"]
    assert measured[0]["reference"]["element_id"] == "edge-0031"
    assert math.isclose(measured[0]["point_mm"][2], 4.2, abs_tol=1e-8)
    assert math.isclose(lower_distance["distance_mm"], math.dist(first, corner), abs_tol=0.04)
    button(toolbar, "标注").click()
    mark_screen, mark_anchor = hover_model(page, lower_rim, SHOULDER, 4.2, "edge")
    with page.expect_response(lambda r: r.url.endswith("/annotations") and r.request.method == "POST") as saved:
        page.mouse.click(*mark_screen)
    assert saved.value.status == 201 and saved.value.json()["reference"]["entity_id"] == SHOULDER
    assert_confirmed(page, SHOULDER, mark_anchor)
    expect(page.get_by_role("checkbox", name="附带标注 边上落点 · 边 edge-0031")).to_be_checked()
    button(toolbar, "剖面").click()
    screen, cut_anchor = hover_model(page, lower_rim, SHOULDER, 4.2, "edge")
    direction = cad.response_to(page, "pick_direction", lambda: page.mouse.click(*screen))
    assert direction["reference"]["element_id"] == "edge-0031" and abs(direction["point_mm"][2] - 4.2) < 1e-8
    assert_confirmed(page, SHOULDER, cut_anchor)
    page.keyboard.press("Escape")

    # A first distance anchor stays in its own preview when the user switches versions.
    activate_model(page, B)
    choose(page, "测量", "两点距离")
    page.mouse.click(*project(page, rim))
    b_scope = cad.focused(page)
    expect(b_scope.get_by_label("测量读数")).to_have_attribute("data-phase", "first")
    b_id = model(page).get_attribute("data-preview-id")
    activate_model(page, A)
    a_id = model(page).get_attribute("data-preview-id")
    choose(page, "测量", "两点距离")
    page.mouse.click(*project(page, rim))
    expect(cad.focused(page).get_by_label("测量读数")).to_have_attribute("data-phase", "first")
    late = page.request.post(f"{ARGS.url.rstrip('/')}/v1/previews/{a_id}/cad-review", data={
        "operation": "measure_circle", "edge": {"preview_id": b_id, "entity_id": TOP, "kind": "edge"},
    })
    assert late.status == 422 and late.json()["error"]["code"] == "invalid_reference"
    page.keyboard.press("Escape")
    activate_model(page, B)
    expect(cad.focused(page).get_by_label("测量读数")).to_have_attribute("data-phase", "first")
    page.keyboard.press("Escape")
    choose(page, "测量", "孔径")
    straight = cad.response_to(page, "measure_circle", lambda: page.mouse.click(*project(page, (0, 24, 6))))
    assert straight["status"] == "unsupported" and straight["geometry_type"] == "LINE"
    expect(cad.focused(page).get_by_label("测量读数")).to_have_attribute("data-phase", "error")
    page.mouse.click(*project(page, (8, 18, 6)))
    expect(cad.focused(page).get_by_label("测量读数")).to_contain_text("请选择可见 CAD 圆边")
    assert model(page).get_attribute("data-pick-reference") is None
    page.keyboard.press("Escape")

    # A/B distance and concentric sections at the same Z using each snapshot's identity.
    measurements = {}
    for version, expected, tag in ((A, 5.2, "a"), (B, 7.0, "b")):
        activate_model(page, version)
        choose(page, "测量", "孔径")
        circle = select_circle(page, rim, TOP, 6)
        choose(page, "测量", "两点距离")
        page.mouse.click(*project(page, rim))
        result = cad.response_to(page, "measure_distance", lambda: page.mouse.click(*project(page, (18, 21.5, 6))))
        assert abs(result["distance_mm"] - 7) < 0.005
        assert all(item["reference"]["element_id"] == "edge-0014" and abs(item["point_mm"][2] - 6) < 1e-8
                   for item in result["points"])
        expect(cad.focused(page).get_by_label("测量读数")).to_contain_text("距离 7.00 mm")
        assert cad.focused(page).locator(".measurement-line").count() == 1
        cut = cad.open_cut(page, 1 if version == A else 2, "XY", (0, 0, 5.1), source=version)
        # The preceding model measurement stays on its own viewer while S has its own result.
        expect(cad.focused(page).get_by_label("测量读数")).to_have_count(0)
        measurements[tag] = {"circle": circle, "distance_mm": result["distance_mm"],
                             "section": section_check(page, cut, expected, output, tag)}
        cad.focus_model(page, version)
        expect(cad.focused(page).get_by_label("测量读数")).to_contain_text("距离 7.00 mm")
        page.keyboard.press("Escape")
        expect(cad.focused(page).get_by_label("测量读数")).to_have_count(0)

    cut = cad.open_cut(page, 3, "XY", (0, 0, 5.1), 1.0, source=B)
    ellipse = section_hole(cut, "ELLIPSE")
    choose(page, "测量", "孔径")
    page.mouse.click(*section_xy(page, cut, ellipse))
    expect(cad.focused(page).get_by_label("测量读数")).to_have_attribute("data-phase", "error")
    # A section revision invalidates a prior measurement instead of drawing on new geometry.
    choose(page, "测量", "两点距离")
    line = next(edge for edge in cut["edges"] if edge["geometry_type"] == "LINE")
    page.mouse.click(*section_xy(page, cut, line, 0))
    expect(cad.focused(page).get_by_label("测量读数")).to_have_attribute("data-phase", "first")
    cad.response_to(page, "section", lambda: cad.field(cad.focused(page), "法向偏移（mm）", 0.1))
    expect(cad.focused(page).get_by_label("测量读数")).to_have_count(0)
    # An explicit section point survives the actual conversation write and frozen replay as an endpoint.
    fresh_cut = cad.open_cut(page, 4, "XY", (0, 0, 5.1), source=B)
    line = next(edge for edge in fresh_cut["edges"] if edge["geometry_type"] == "LINE")
    choose(page, "标注", "点")
    page.mouse.click(*section_xy(page, fresh_cut, line, 0))
    label = f"剖面端点 · 切面 4 · 修订 {fresh_cut['revision']}"
    expect(page.get_by_role("checkbox", name=f"附带标注 {label}")).to_be_checked()
    page.get_by_role("checkbox", name="附带标注 边上落点 · 边 edge-0031").uncheck()
    draft.fill("浏览器回归：保存剖面端点")
    with page.expect_response(lambda r: r.url.endswith("/messages") and r.request.method == "POST") as sent:
        button(page, "发送消息").click()
    assert sent.value.status == 201, sent.value.text()
    attachments = sent.value.json()["attachments"]
    assert len(attachments) == 1
    attached = attachments[0]["source"]
    assert attached["kind"] == "section_contour" and attached["endpoint"] in ("start", "end")
    assert attached["brep_sha256"] == fresh_cut["brep"]["sha256"]
    button(page.get_by_label("已发送附件").last, label).click()
    replay = cad.focused(page).get_by_label("只读剖面回放")
    expect(replay.locator(".snap-point")).to_have_count(1)
    expect(replay.locator("polyline[data-selected]")).to_have_count(0)

    return {"UE-01": {"single_and_double": "passed", "focus_layout_theme_reload": "passed"},
            "UE-02": {"auto_model_pan_orbit_zoom": "passed", "auto_section_pan_zoom": "passed"},
            "UE-03": {"visible_model_vertex_edge_face": "passed", "polyline_junction": join,
                      "coincident_top": b_top, "after_split_and_zoom": resized, "exposed_shoulder": shoulder,
                      "shoulder_distance_mm": lower_distance["distance_mm"],
                      "shoulder_annotation": saved.value.json()["reference"],
                      "shoulder_plane_mm": direction["point_mm"]},
            "UE-04": {"ab": measurements, "ellipse_rejected": True, "cross_version_http": late.status,
                      "straight_and_empty_rejected": True, "revised_section_cleared": True},
            "section_endpoint_attachment": {"endpoint": attached["endpoint"], "ordinal": attached["edge_ordinal"],
                                             "brep_sha256": attached["brep_sha256"]}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:5173/")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--output", type=Path, required=True)
    ARGS = parser.parse_args()
    ARGS.output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=ARGS.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(15000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        evidence = run(page, ARGS.output)
        assert not errors, errors
        report = {"chromium": browser.version, "fixture": "fan-seat-sample (A/B)", **evidence}
        (ARGS.output / "measurement-toolbar-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(json.dumps(report, ensure_ascii=False))

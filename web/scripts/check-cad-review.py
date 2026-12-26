#!/usr/bin/env python3
"""Verify the second increment in Chromium using the public A/B snapshots at port 5173."""
import argparse
from importlib import import_module
import json
import math
import re
from pathlib import Path

from playwright.sync_api import Error, expect, sync_playwright

base = import_module("check-review")
button, choose = base.button, base.choose
A, B = base.A, base.B
CAD_ROUTE = "**/v1/previews/*/cad-review"


def cut_tab(page, index, source=B):
    return page.get_by_role("tab", name=f"剖面 · 切面 {index} · {source}", exact=True)


def focus_model(page, source=B):
    page.get_by_role("tab", name=f"模型 · fan-seat · {source}", exact=True).click()
    expect(page.locator(".editor-pane[data-focused] .model-stage")).to_have_attribute("data-state", "ready")


def click_cad(page, x, y):
    rect = focused(page).get_by_label("3D 模型画布", exact=True).bounding_box()
    pixels_per_mm = min(rect["width"], rect["height"]) / (48 * 1.55)
    page.mouse.click(rect["x"] + rect["width"] / 2 + x * pixels_per_mm,
                     rect["y"] + rect["height"] / 2 - y * pixels_per_mm)


def field(scope, label, value):
    scope.get_by_role("spinbutton", name=label, exact=True).fill(str(value))


def response_to(page, operation, action):
    def matches(response):
        return response.status != 503 and response.request.method == "POST" and response.url.endswith("/cad-review") and (
            response.request.post_data_json["operation"] == operation
        )
    with page.expect_response(matches, timeout=20000) as received:
        action()
    response = received.value
    assert response.ok, (response.status, response.text())
    return response.json()["result"]


def open_cut(page, index, axes, anchor, angle=None, source=B):
    focus_model(page, source)
    choose(page, "剖面", "新建切面")
    editor = page.get_by_label("坐标与角度")
    button(editor, axes).click()
    for axis, value in zip("XYZ", anchor, strict=True):
        field(editor, f"锚点 {axis}（mm）", value)
    if angle is not None:
        field(editor, "绕 Y（°）", angle)
    button(editor, "完成").click()
    result = response_to(page, "section", lambda: choose(page, "剖面", "打开剖面"))
    expect(cut_tab(page, index, source)).to_have_attribute("aria-selected", "true")
    return result


def focused(page):
    return page.locator(".editor-pane[data-focused]")


def drawing(scope):
    return scope.get_by_label("精确 CAD 剖面图", exact=True)


def line_endpoints(view, result):
    points = view.locator("polyline").evaluate_all(
        "(nodes) => nodes.map(node => node.getAttribute('points'))"
    )
    assert len(points) == len(result["edges"])
    ends = []
    for edge, path in zip(result["edges"], points, strict=True):
        if edge["geometry_type"] == "LINE":
            values = [tuple(map(float, point.split(","))) for point in path.split()]
            ends.extend((values[0], values[-1]))
    assert len(ends) >= 4
    return ends


def maximum_nearest_shift(before, after):
    return max(min(math.dist(p, q) for q in target) for source, target in (
        (before, after), (after, before),
    ) for p in source)


def assert_line_section(first, second, result):
    p, v, q = first["point_mm"], first["direction"], second["point_mm"]
    plane = result["plane"]
    normal, origin = plane["normal"], plane["origin"]
    assert math.isclose(math.hypot(*normal), 1.0, abs_tol=1e-9)
    for point in (p, q, [x + 10 * d for x, d in zip(p, v, strict=True)]):
        assert abs(sum(n * (x - o) for n, x, o in zip(normal, point, origin, strict=True))) < 1e-8
    assert abs(sum(n * d for n, d in zip(normal, v, strict=True))) < 1e-9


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
        page = browser.new_page(viewport={"width": 1560, "height": 990})
        page.set_default_timeout(12000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(args.url)
        focus_model(page, A)
        choose(page, "剖面", "贴合表面")
        button(focused(page), "顶视图").click()
        a_pick = response_to(page, "pick_direction", lambda: click_cad(page, 20.6, 18))
        assert abs(a_pick["direction"][2] - 2 ** -0.5) < 1e-6, a_pick
        expect(page.get_by_label("当前切面")).to_have_value(re.compile(".+"))
        choose(page, "剖面", "坐标／角度")
        field(page.get_by_label("坐标与角度"), "切面法向偏移（mm）", -0.2)
        button(page, "完成").click()
        a = response_to(page, "section", lambda: choose(page, "剖面", "打开剖面"))
        assert a["status"] == "intersected"
        expect(cut_tab(page, 1, A)).to_have_attribute("aria-selected", "true")
        expect(drawing(focused(page))).to_be_visible()

        focus_model(page, A)
        button(page, f"打开预览 {B}").click()
        focus_model(page)
        button(focused(page), "顶视图").click()
        choose(page, "剖面", "法向 · 选面")
        top = response_to(page, "pick_direction", lambda: click_cad(page, 10, 10))
        expect(page.get_by_text("吸附法线外一点定面 · Esc 取消")).to_be_visible()
        wall = response_to(page, "pick_direction", lambda: click_cad(page, 20.6, -18))
        assert abs(top["direction"][2] - 1) < 1e-6 and abs(wall["direction"][2]) < 0.99
        from_two_clicks = response_to(page, "section", lambda: choose(page, "剖面", "打开剖面"))
        assert_line_section(top, wall, from_two_clicks)

        one = open_cut(page, 2, "XY", (2, -3, 3), 8.10)
        assert one["status"] == "intersected"
        view = drawing(focused(page))
        expect(view).to_have_attribute("data-section-revision", str(one["revision"]))
        before = line_endpoints(view, one)
        fixed = open_cut(page, 3, "XZ", (0, 18, 0))
        assert fixed["status"] == "intersected"
        choose(focused(page), "拆分视图", "上下分屏")
        fixed_pane = focused(page)
        expect(drawing(fixed_pane)).to_be_visible()
        fixed_svg = page.locator(f"#viewer-{fixed['section_id']}").get_by_label("精确 CAD 剖面图")
        fixed_html = fixed_svg.inner_html()
        cut_tab(page, 2).click()
        two = response_to(page, "section", lambda: field(focused(page), "倾角（°）", 8.12))
        assert two["section_id"] == one["section_id"] and two["revision"] > one["revision"]
        view = drawing(focused(page))
        expect(view).to_have_attribute("data-section-revision", str(two["revision"]))
        after = line_endpoints(view, two)
        dot = sum(x * y for x, y in zip(one["plane"]["horizontal_axis"], two["plane"]["horizontal_axis"], strict=True))
        shift = maximum_nearest_shift(before, after)
        assert abs(dot) < 1e-9 and shift < 0.1, (dot, shift)
        assert fixed_svg.inner_html() == fixed_html
        expect(page.locator(".navigator-caption")).to_contain_text("切面 2")
        expect(page.locator(".navigator-caption")).to_contain_text("X 2.00 · Y -3.00 · Z 3.00")
        expect(page.locator(".navigator-content").get_by_role("spinbutton")).to_have_count(0)
        button(page, "钉住导航器").click()
        page.screenshot(path=args.output / "independent-sections.png")

        # Retain a real response until after the following revision has rendered.
        delayed = []
        def hold_one(route):
            payload = route.request.post_data_json
            assert payload["section_id"] == one["section_id"]
            delayed.append((route, route.fetch()))
        page.route(CAD_ROUTE, hold_one, times=1)
        with page.expect_request(lambda request: request.url.endswith("/cad-review")):
            field(focused(page), "倾角（°）", 9)
        latest = response_to(page, "section", lambda: field(focused(page), "倾角（°）", 10))
        expect(drawing(focused(page))).to_have_attribute("data-section-revision", str(latest["revision"]))
        assert len(delayed) == 1
        held_route, held_response = delayed[0]
        held = held_response.json()["result"]
        assert held["status"] == "intersected" and held["revision"] < latest["revision"]
        try:
            held_route.fulfill(response=held_response)
        except Error:
            # The browser can cancel the old fetch before Playwright delivers it.
            pass
        expect(drawing(focused(page))).to_have_attribute("data-section-revision", str(latest["revision"]))
        assert fixed_svg.inner_html() == fixed_html

        focus_model(page)
        expect(page.get_by_label("当前切面")).to_have_value(one["section_id"])
        page.get_by_label("当前切面").select_option(value=fixed["section_id"])
        choose(page, "剖面", "三维拖动")
        arrow = button(page, "拖动切面法向箭头")
        expect(arrow).to_be_visible()
        rect = arrow.bounding_box()
        mx, my = rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] / 2
        moved = response_to(page, "section", lambda: drag(page, mx, my, mx, my - 9))
        assert moved["section_id"] == fixed["section_id"] and moved["plane"]["origin"] != fixed["plane"]["origin"]
        rotate = button(page, "拖动切面旋转手柄")
        rect = rotate.bounding_box()
        mx, my = rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] / 2
        page.get_by_label("三维旋转轴").select_option("0")
        turned = response_to(page, "section", lambda: drag(page, mx, my, mx + 15, my))
        assert turned["plane"]["normal"] != moved["plane"]["normal"]
        expect(page.locator(".navigator-caption")).to_contain_text("模型总览")

        over = open_cut(page, 4, "XY", (0, 0, 6))
        assert over["status"] == "coincident"
        expect(focused(page).get_by_text("切面与 CAD 表面重合")).to_be_visible()
        empty = response_to(page, "section", lambda: field(focused(page), "法向偏移（mm）", 0.5))
        assert empty["status"] == "empty"
        expect(focused(page).get_by_text("空剖面", exact=True)).to_be_visible()
        page.route(CAD_ROUTE, lambda route: route.fulfill(status=504, json={
            "error": {"code": "cad_timeout", "message": "CAD query exceeded its deadline"},
        }), times=1)
        field(focused(page), "法向偏移（mm）", -0.5)
        expect(focused(page).get_by_text("CAD 剖切超时", exact=True)).to_be_visible()
        retry = response_to(page, "section", lambda: button(focused(page), "重试").click())
        assert retry["status"] == "intersected"
        expect(drawing(focused(page))).to_be_visible()

        focus_model(page)
        button(focused(page), "顶视图").click()
        choose(page, "标注", "环选")
        hole = response_to(page, "edge_loops", lambda: click_cad(page, 18, 14.5))
        assert hole["status"] == "resolved" and len(hole["candidates"]) == 1
        draft = page.get_by_label("标注附件", exact=True)
        expect(draft.get_by_role("checkbox")).to_have_count(1)
        expect(draft.get_by_role("checkbox")).to_be_checked()
        model = focused(page).locator(".model-canvas")
        expect(model).to_have_attribute("data-highlighted-edges", "1")
        shared = response_to(page, "edge_loops", lambda: click_cad(page, -24, 0))
        assert shared["status"] == "ambiguous" and len(shared["candidates"]) == 2
        choices = page.get_by_role("dialog", name="选择 CAD 边环")
        expect(choices).to_be_visible()
        expect(draft.get_by_role("checkbox")).to_have_count(1)
        top_loop = choices.get_by_role("button", name=re.compile("face-0003"))
        top_loop.hover()
        expect(model).to_have_attribute("data-highlighted-edges", "4")
        page.screenshot(path=args.output / "shared-edge-choice.png")
        top_loop.click()
        expect(choices).to_have_count(0)
        expect(draft.get_by_role("checkbox")).to_have_count(2)
        expect(model).to_have_attribute("data-highlighted-edges", "4")
        page.reload()
        focus_model(page)
        expect(draft.get_by_role("checkbox")).to_have_count(2)
        expect(model).to_have_attribute("data-highlighted-edges", "4")
        # One straight edge defines a plane. Its typed CAD reference and pick point stay bound to B.
        choose(page, "剖面", "法向 · 选线")
        button(focused(page), "顶视图").click()
        straight = response_to(page, "pick_direction", lambda: click_cad(page, -24, 0))
        assert straight["reference"]["element_id"] == "edge-0002" and straight["direction_kind"] == "edge_tangent"
        edge_cut = response_to(page, "section", lambda: choose(page, "剖面", "打开剖面"))
        assert math.dist(edge_cut["plane"]["normal"], straight["direction"]) < 1e-8
        assert math.dist(edge_cut["plane"]["origin"], straight["point_mm"]) < 1e-8

        focus_model(page)
        page.get_by_label("当前切面").select_option(label="切面 3")
        choose(page, "剖面", "对齐参照 · 平行面")
        with page.expect_response(lambda response: response.status == 200 and response.url.endswith("/cad-review")
                                  and response.request.post_data_json["operation"] == "section") as aligned_reply:
            reference = response_to(page, "pick_direction", lambda: click_cad(page, 10, 10))
        aligned = aligned_reply.value.json()["result"]
        assert aligned["section_id"] == turned["section_id"]
        assert math.dist(aligned["plane"]["origin"], turned["plane"]["origin"]) < 1e-8
        assert abs(sum(a * b for a, b in zip(aligned["plane"]["normal"], reference["direction"], strict=True))) > 0.999999

        assert not errors, errors
        report = {
            "public_fixture": "fan-seat-sample", "chromium": browser.version,
            "transport_u_axis_dot": dot, "max_nearest_display_line_endpoint_shift_mm": shift,
            "split_neighbor_unchanged": True, "navigator_follows_focus": True,
            "pick_direction_a_and_b": True, "section_contains_picked_line_and_point": True,
            "model_drag_updates_exact_section": True, "late_real_response_ignored": True,
            "straight_edge_sets_plane": True, "parallel_face_alignment_preserves_origin": True,
            "coincident_empty_and_retry_verified": True, "timeout_http_504_injected": True,
            "hole_loop_edges": len(hole["candidates"][0]["edge_references"]),
            "shared_edge_candidates": len(shared["candidates"]),
            "one_attachment_per_selected_ring": True, "draft_ring_highlight_restored_after_reload": True,
        }
        (args.output / "cad-review-report.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report))
        browser.close()


def drag(page, x, y, to_x, to_y):
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(to_x, to_y, steps=4)
    page.mouse.up()


if __name__ == "__main__":
    main()

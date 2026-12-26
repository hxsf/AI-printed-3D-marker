#!/usr/bin/env python3
"""Exercise the Vite entry with public A/B fixtures and the live Rust API."""
import argparse
import json
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import Page, expect, sync_playwright

A = "修订 1 · a-countersink"
B = "修订 2 · b-counterbore"
FACE = "face-0011"
EDGE = "edge-0014"


def button(page, name):
    return page.get_by_role("button", name=name, exact=True)


def choose(page, menu, item):
    trigger = f"{menu}工具菜单" if menu in {"移动", "选择", "测量", "标注", "剖面"} else menu
    button(page, trigger).click()
    button(page, item).click()


def model_ready(page):
    expect(page.locator(".viewer .model-stage")).to_have_attribute("data-state", "ready", timeout=15000)
    return page.get_by_label("3D 模型画布", exact=True)


def click_cad(page: Page, x, y):
    # The fit of this specific public 48 mm square sample uses a 1.55 model frame.
    rect = model_ready(page).bounding_box()
    pixels_per_mm = min(rect["width"], rect["height"]) / (48 * 1.55)
    page.mouse.click(rect["x"] + rect["width"] / 2 + x * pixels_per_mm,
                     rect["y"] + rect["height"] / 2 - y * pixels_per_mm)


def selected(page, element):
    return expect(page.locator(".editor-pane[data-focused] .viewer-status [data-selection]")).to_contain_text(element)


def annotate(page, text):
    page.get_by_role("textbox", name="标注文字").fill(text)
    with page.expect_response(lambda response:
        response.request.method == "POST" and response.url.endswith("/annotations")) as result:
        button(page, "保存标注").click()
    assert result.value.status == 201, result.value.text()
    record = result.value.json()
    expect(page.get_by_role("checkbox", name=f"附带标注 {text}")).to_be_checked()
    return record


def pane(page, name):
    return page.get_by_role("region", name=name, exact=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:5173/")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    prefix = uuid4().hex[:6]
    face_text = f"检查沉头过渡 · {prefix}"
    edge_text = f"检查孔口圆边 · {prefix}"
    failed_text = f"失效引用 · {prefix}"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(9000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(args.url)
        model_ready(page)
        expect(page.get_by_label("已归档 CAD 剖面图")).to_be_visible()
        expect(button(page, "钉住导航器")).to_be_visible()
        expect(page.locator(".viewer-status").first).to_contain_text("48 × 48 × 6 mm")
        page.screenshot(path=args.output / "workbench-light.png")

        choose(page, "标注", "文字")
        expect(page.get_by_text("请先在当前模型上选择表面、边或零件")).to_be_visible()

        button(page, "顶视图").click()
        click_cad(page, 20.6, 18)
        selected(page, FACE)
        expect(page.locator(".coordinates")).to_contain_text("Z 5.10 mm")
        choose(page, "标注", "文字")
        face = annotate(page, face_text)
        assert face["reference"]["entity_id"] == f"fan-seat/{FACE}"

        choose(page, "标注", "线")
        click_cad(page, 18, 14.5)
        selected(page, EDGE)
        edge = annotate(page, edge_text)
        assert edge["reference"]["entity_id"] == f"fan-seat/{EDGE}"
        assert edge["reference"]["preview_id"] == face["reference"]["preview_id"]

        choose(page, "标注", "文字")
        page.get_by_role("textbox", name="标注文字").fill(failed_text)

        def invalid_reference(route):
            body = route.request.post_data_json
            body["entity_id"] = "fan-seat/edge-missing"
            route.continue_(post_data=json.dumps(body))

        page.route("**/resolve", invalid_reference, times=1)
        with page.expect_response(lambda response: response.url.endswith("/resolve")) as fault:
            button(page, "保存标注").click()
        assert fault.value.status == 422
        assert fault.value.json()["error"]["code"] == "invalid_reference"
        expect(page.get_by_role("alert")).to_contain_text("Geometry reference")
        expect(page.get_by_role("textbox", name="标注文字")).to_have_value(failed_text)
        button(page, "取消").click()

        button(page, "暗色主题").click()
        expect(page.locator(".workbench")).to_have_attribute("data-theme", "dark")
        selected(page, EDGE)
        choose(page, "添加控件", "已保存标注")
        expect(pane(page, "已保存标注").get_by_text(edge_text)).to_be_visible()
        page.screenshot(path=args.output / "workbench-dark-annotation.png")
        button(page, "关闭已保存标注").click()

        page.get_by_role("textbox", name="对话草稿").fill("保留我尚未发送的修改建议")
        page.get_by_role("checkbox", name=f"附带标注 {face_text}").uncheck()
        choose(page, "布局", "仅前缀")
        expect(page.get_by_role("tab", name=f"模型 · fan-seat · {A}")).to_contain_text("模型：fan-seat")
        choose(page, "布局", "两者都显示")
        expect(page.get_by_role("tab", name=f"模型 · fan-seat · {A}").locator("svg")).to_be_visible()

        handle = page.get_by_role("separator", name="调整左侧工具窗尺寸")
        x = handle.bounding_box()["x"]
        page.mouse.move(x, 450)
        page.mouse.down()
        page.mouse.move(x + 45, 450, steps=8)
        page.mouse.up()
        expect(handle).to_have_attribute("aria-valuenow", "335")
        button(page, "关闭导航器").click()
        expect(pane(page, "导航器")).to_have_count(0)
        page.get_by_label("右侧工具栏").get_by_role("button", name="导航器", exact=True).click()
        button(page, "钉住导航器").click()
        expect(page.locator(".dock-right").get_by_role("region", name="导航器")).to_be_visible()
        selected(page, EDGE)

        title = pane(page, "对话").locator(".tool-window-header").bounding_box()
        center = page.locator(".dock-center").bounding_box()
        page.mouse.move(title["x"] + 40, title["y"] + title["height"] / 2)
        page.mouse.down()
        page.mouse.move(center["x"] + center["width"] / 2, center["y"] + center["height"] - 25, steps=18)
        expect(page.locator(".target-bottom")).to_be_visible()
        # Native HTML drag-and-drop needs a second move over the live target on Chromium.
        page.mouse.move(center["x"] + center["width"] / 2 + 2, center["y"] + center["height"] - 24)
        page.mouse.up()
        expect(page.locator(".dock-bottom").get_by_role("region", name="对话")).to_be_visible()
        page.reload()
        model_ready(page)
        expect(page.locator(".dock-bottom").get_by_role("region", name="对话")).to_be_visible()
        expect(page.locator(".workbench")).to_have_attribute("data-theme", "dark")
        expect(page.get_by_role("textbox", name="对话草稿")).to_have_value("保留我尚未发送的修改建议")
        expect(page.get_by_role("checkbox", name=f"附带标注 {face_text}")).not_to_be_checked()
        expect(page.get_by_role("tab", name=f"模型 · fan-seat · {A}")).to_contain_text("模型：fan-seat")
        selected(page, EDGE)
        choose(page, "布局", "恢复默认布局")
        expect(page.locator(".dock-left").get_by_role("region", name="对话")).to_be_visible()
        selected(page, EDGE)

        # Opening B uses only B's index and API annotation list, even though the CAD edge ID is shared.
        button(page, f"打开预览 {B}").click()
        model_ready(page)
        expect(page.locator(".viewer-status").first).to_contain_text("未选中几何")
        choose(page, "添加控件", "已保存标注")
        expect(pane(page, "已保存标注")).to_contain_text("此预览暂无已保存标注")
        button(page, "顶视图").click()
        choose(page, "选择", "边")
        click_cad(page, 18, 14.5)
        selected(page, EDGE)
        expect(pane(page, "已保存标注")).not_to_contain_text(edge_text)
        choose(page, "选择", "零件")
        click_cad(page, 12, 12)
        selected(page, "fan-seat")
        button(page, "关闭已保存标注").click()

        # A and B sections remain distinct read-only archives. Adjusting the view is local.
        page.get_by_role("tab", name=f"剖面 · 归档剖面 · {A}").click()
        flipped = button(page, "翻转剖面观察方向")
        flipped.click()
        expect(flipped).to_have_attribute("aria-pressed", "true")
        expect(page.locator(".navigator-caption")).to_contain_text("Y = 18 mm")
        page.get_by_role("tab", name=f"模型 · fan-seat · {B}").click()
        choose(page, "剖面", "打开剖面 归档")
        expect(page.get_by_role("tab", name=f"剖面 · 归档剖面 · {B}")).to_have_attribute("aria-selected", "true")
        expect(flipped).to_have_attribute("aria-pressed", "false")
        page.get_by_role("tab", name=f"剖面 · 归档剖面 · {A}").click()
        expect(flipped).to_have_attribute("aria-pressed", "true")
        page.get_by_role("tab", name=f"模型 · fan-seat · {B}").click()
        button(page.locator(".editor-pane[data-focused]"), "拆分视图").click()
        button(page, "上下分屏").click()
        expect(page.locator(".split-vertical")).to_be_visible()
        selected(page, "fan-seat")

        # Merge the model tabs again by dragging A onto B in the new nested split.
        tab_a = page.get_by_role("tab", name=f"模型 · fan-seat · {A}")
        tab_b = page.get_by_role("tab", name=f"模型 · fan-seat · {B}")
        tab_a.locator("..").drag_to(tab_b)
        expect(tab_a).to_have_attribute("aria-selected", "true")
        selected(page, EDGE)
        expect(page.locator(".split-vertical")).to_have_count(0)

        # Interrupt one real GLB request and confirm the product's retry UI.
        page.route(f"**/previews/{face['reference']['preview_id']}/artifacts/model.glb",
                   lambda route: route.abort(), times=1)
        page.reload()
        failed_canvas = page.locator(".viewer .model-stage").filter(has_text="无法加载模型")
        expect(failed_canvas).to_be_visible()
        button(failed_canvas, "重试").click()
        model_ready(page)

        browser_context = browser.new_context(viewport={"width": 1440, "height": 900})
        fresh = browser_context.new_page()
        fresh.goto(args.url)
        model_ready(fresh)
        choose(fresh, "添加控件", "已保存标注")
        annotations = pane(fresh, "已保存标注")
        expect(annotations.get_by_text(face_text)).to_be_visible()
        expect(annotations.get_by_text(edge_text)).to_be_visible()
        expect(annotations.get_by_text(failed_text)).to_have_count(0)
        annotations.get_by_role("button", name=f"{face_text} 表面 {FACE}").click()
        selected(fresh, FACE)
        fresh.reload()
        model_ready(fresh)
        expect(pane(fresh, "已保存标注").get_by_text(face_text)).to_be_visible()
        selected(fresh, FACE)
        fresh.screenshot(path=args.output / "workbench-reopened.png")
        assert not errors, errors
        report = {"chromium": browser.version, "public_fixture": "fan-seat-sample",
                  "face": FACE, "edge": EDGE, "a_annotations": 2, "b_inherited_annotations": 0,
                  "invalid_reference_status": 422, "browser_context_readback": True,
                  "themes": ["light", "dark"], "drag_dock": True, "tab_drag": True, "split": "vertical",
                  "archived_sections": ["A Y=18", "B Y=18"]}
        (args.output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, ensure_ascii=False))
        browser.close()


if __name__ == "__main__":
    main()

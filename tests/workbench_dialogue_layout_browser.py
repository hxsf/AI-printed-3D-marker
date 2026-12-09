#!/usr/bin/env python3
"""Test the dock and dialogue layout on the isolated public A/B workbench."""

import argparse
from importlib import import_module
import json
from pathlib import Path
import tempfile

from playwright.sync_api import expect, sync_playwright

from scripted_replay_workbench import INSPECTED, REPLY, SECTION, button, gate, m2, supp
from single_host_deployment import Deployment, result

measure = import_module("check-measurement-toolbar")


def layout(page, item):
    button(page, "布局").click()
    button(page, item).click()


def send(page, prompt):
    page.get_by_role("textbox", name="对话草稿").fill(prompt)
    return m2.request_from_click(page, "/messages", lambda: button(page, "发送消息").click())


def check_dock(page, chat, history, splitter):
    def box(element):
        return element.evaluate("""node => {
          const {top, bottom, height} = node.getBoundingClientRect();
          const style = getComputedStyle(node);
          return {top, bottom, height, edges: ['Top', 'Right', 'Bottom', 'Left'].map(
            side => parseFloat(style[`border${side}Width`]))};
        }""")

    upper, lower = box(chat), box(history)
    assert upper["edges"] == lower["edges"] == [1] * 4
    gap = lower["top"] - upper["bottom"]
    assert 3 <= gap <= 5, gap
    assert box(splitter)["height"] == gap
    headings = chat.locator(".tool-window-header")
    assert len(set(headings.get_by_role("button").evaluate_all(
        "nodes => nodes.map(node => Math.round(node.getBoundingClientRect().top))"))) <= 2
    for side, name in (("left", "项目版本历史"), ("right", "导航器")):
        rail = page.locator(f".rail-{side}")
        assert rail.bounding_box()["width"] <= 32
        item = button(rail, name)
        expect(item).to_have_attribute("title", name)
        label = item.locator("span")
        expect(label).to_have_css("writing-mode", "vertical-rl")
        expect(label).to_have_css("text-orientation", "upright")
        label_box, icon_box = label.bounding_box(), item.locator("svg").bounding_box()
        assert label_box["height"] >= 2 * label_box["width"]
        assert label_box["y"] >= icon_box["y"] + icon_box["height"]
    return gap


def scenario(page, deployment, output):
    api = page.request
    sid = result(api.get("/workbench-sessions.json"))["sessions"][0]["id"]
    root = f"/v1/sessions/{sid}"
    page.goto(f"/?session={sid}")
    chat = page.get_by_role("region", name="对话", exact=True)
    history = page.get_by_role("region", name="项目版本历史", exact=True)
    splitter = page.get_by_role("separator", name="调整对话与项目版本历史分隔")
    draft = chat.get_by_role("textbox", name="对话草稿")
    toolbar = page.get_by_role("toolbar", name="公共工具栏")
    expect(toolbar).to_have_attribute("data-placement", "top")
    button(page.locator(".rail-left"), "项目版本历史").click()
    gap = check_dock(page, chat, history, splitter)

    draft.fill("保留未发送的草稿")
    draft.press("ArrowLeft")
    caret = draft.evaluate("node => node.selectionStart")
    before = chat.bounding_box()["height"]
    grip = splitter.bounding_box()
    # Begin outside the visible gap but within the enlarged central grip.
    x, y = grip["x"] + grip["width"] / 2, grip["y"] - 3
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x, y + 45, steps=6)
    page.mouse.up()
    assert chat.bounding_box()["height"] > before + 30
    expect(draft).to_be_focused()
    expect(draft).to_have_value("保留未发送的草稿")
    assert draft.evaluate("node => node.selectionStart") == caret
    expect(chat.get_by_role("article", name="已发送消息")).to_have_count(0)
    ratio = splitter.get_attribute("aria-valuenow")
    splitter.press("ArrowUp")
    assert int(splitter.get_attribute("aria-valuenow")) < int(ratio)

    b_id = next(item["id"] for item in result(api.get(root + "/previews")) if item.get("sample_recess_wall"))
    expect(page.get_by_role("tab").first).to_be_visible()
    expect(page.locator(".tab-version")).to_have_count(0)
    b_tab = page.locator(f"#tab-model-{b_id}")
    if not b_tab.count():
        button(history, f"打开预览 {m2.review.B}").click()
    m2.cad.focus_model(page, m2.review.B)
    m2.choose(page, "选择", "表面")
    m2.click_counterbore_wall(page)
    picked = measure.model(page).get_attribute("data-pick-reference")
    assert picked
    pose = measure.pose(page)
    tabs = page.get_by_role("tab").evaluate_all("nodes => nodes.map(node => node.id)")
    top_nav_y = page.get_by_role("region", name="导航器").bounding_box()["y"]
    layout(page, "中央区下方")
    expect(toolbar).to_have_count(1)
    expect(toolbar).to_have_attribute("data-placement", "bottom")
    assert page.locator(".editors").bounding_box()["y"] < toolbar.bounding_box()["y"]
    assert page.get_by_role("region", name="导航器").bounding_box()["y"] < top_nav_y
    assert page.get_by_role("tab").evaluate_all("nodes => nodes.map(node => node.id)") == tabs
    assert measure.pose(page) == pose
    expect(measure.model(page)).to_have_attribute("data-pick-reference", picked)
    expect(draft).to_have_value("保留未发送的草稿")
    layout(page, "双行")
    expect(toolbar).to_have_attribute("data-density", "double")
    layout(page, "单行")
    expect(toolbar).to_have_attribute("data-placement", "bottom")

    first = "先记录需求。后续还会补充。"
    send(page, first)
    m2.choose(page, "标注", "面")
    m2.click_counterbore_wall(page)
    m2.review.annotate(page, "公开 B 样件孔壁")
    prompt = "孔深改为 2.60 mm"
    send(page, prompt)
    turn = chat.get_by_role("article", name="已发送消息").filter(has_text=prompt)
    turn.get_by_text("样件演示 · 修改孔深", exact=True).click()
    accepted = m2.request_from_click(page, "/sample-recess-edits", lambda: button(turn, "构建候选").click())
    expect(turn.get_by_text("已接收 · 启动中", exact=True)).to_be_visible()
    reply = turn.locator(".conversation-reply").filter(has_text=REPLY)
    expect(reply).to_be_visible(timeout=95_000)
    expect(turn.get_by_text(INSPECTED, exact=True)).to_be_visible()
    expect(turn.get_by_text("将按 2.60 mm 构建", exact=False)).to_be_visible()
    attempt_dir = gate(deployment, lambda aid: result(api.get(f"/v1/attempts/{aid}")), accepted)
    (attempt_dir / "release-cad").touch()
    candidate = button(turn, "打开预览 候选 · 孔深 2.6 mm")
    expect(candidate).to_be_visible(timeout=95_000)
    archived_id = result(api.get(root))["current_preview_id"]

    ticks = chat.get_by_role("navigation", name="用户消息刻度")
    expect(ticks.get_by_role("button")).to_have_count(2)
    first_tick = button(ticks, "跳到消息：先记录需求。")
    first_tick.hover()
    expect(chat.get_by_role("tooltip")).to_have_text("先记录需求。")
    first_tick.click()
    expect(chat.get_by_role("article", name="已发送消息").filter(has_text=first)).to_be_focused()
    button(ticks, f"跳到消息：{prompt}").click()
    expect(turn).to_be_focused()

    log = turn.locator(".operation-log")
    heading = chat.get_by_role("group", name="对话操作详情")
    button(heading, "简洁").click()
    expect(log.locator("li").first).to_be_hidden()
    log.locator("summary").click()
    expect(log.locator("li").first).to_be_visible()
    log.locator("summary").click()
    expect(log.locator("li").first).to_be_hidden()
    expect(reply).to_be_visible()
    expect(candidate).to_be_visible()
    button(turn.locator(f'[data-preview-id="{archived_id}"]'), SECTION).click(timeout=95_000)
    preview = result(api.get(f"/v1/previews/{archived_id}"))
    material = next(e for e in result(api.get(root + "/events")) if e["kind"] == "supplement" and e["preview_id"] == archived_id)
    supp.check_section(page, preview, json.loads(supp.asset(api, material, "application/json")))
    button(heading, "要点").click()
    expect(log.locator("li").first).to_be_visible()
    highlights = log.locator("li").count()
    button(heading, "详尽").click()
    expect(log.locator("li small").first).to_be_visible()
    assert log.locator("li").count() > highlights
    candidate.click()

    chips = page.locator(".tab-version")
    expect(chips.first).to_be_visible()
    archived = chips.locator(f"xpath=self::*[@title='{archived_id}']")
    assert archived.count() == 2
    assert len(set(archived.evaluate_all("nodes => nodes.map(node => [node.textContent, node.style.cssText].join())"))) == 1
    assert len(set(chips.evaluate_all("nodes => nodes.map(node => node.style.cssText)"))) > 1
    layout(page, "关闭版本标记")
    expect(chips).to_have_count(0)
    layout(page, "版本标记 Auto")
    expect(chips.first).to_be_visible()
    button(heading, "要点").click()
    button(page.locator(f"#viewer-model-{b_id}"), "顶视图").click()
    button(turn.locator(f'[data-preview-id="{archived_id}"]'), SECTION).click()
    supp.check_section(page, preview, json.loads(supp.asset(api, material, "application/json")))
    page.screenshot(path=output / "desktop-light.png", animations="disabled")

    page.set_viewport_size({"width": 480, "height": 470})
    button(page, "暗色主题").click()
    expect(page.locator(".workbench")).to_have_attribute("data-theme", "dark")
    assert check_dock(page, chat, history, splitter) == gap
    draft.fill("短窗草稿")
    m2.choose(page, "移动", "缩放视图")
    expect(draft).to_have_value("短窗草稿")
    expect(toolbar).to_have_count(1)
    page.screenshot(path=output / "compact-dark.png", animations="disabled")
    button(chat, "关闭对话").click()
    expect(chat).to_have_count(0)
    button(page.locator(".rail-left"), "对话").click()
    expect(draft).to_have_value("短窗草稿")
    page.reload()
    expect(page.locator(".workbench")).to_have_attribute("data-theme", "dark")
    expect(toolbar).to_have_attribute("data-placement", "bottom")
    expect(chips.first).to_be_visible()
    return {"splitter_gap_px": gap, "public_messages": 2, "folding": ["brief", "summary", "detail"],
            "section_opened": True, "archive_badges": "single, multiple, and off",
            "toolbar": "top and bottom; single and double", "viewports": [[1540, 960], [480, 470]]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch-parent", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hxui-", dir=args.scratch_parent) as temp, sync_playwright() as pw:
        deployment = Deployment(Path(temp) / "data", args.output)
        deployment.env["MARKER_SCRIPTED_REPLAY"] = "1"
        try:
            url = deployment.start("production")
            deployment.seed(url)
            browser = pw.chromium.launch(executable_path="/usr/bin/chromium", args=[
                "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            ])
            page = browser.new_page(base_url=url, viewport={"width": 1540, "height": 960})
            try:
                report = scenario(page, deployment, args.output)
                (args.output / "layout.json").write_text(json.dumps(report, indent=2) + "\n")
            except Exception:
                page.screenshot(path=args.output / "failure.png")
                raise
            finally:
                browser.close()
        finally:
            deployment.stop()


if __name__ == "__main__":
    main()

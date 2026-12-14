#!/usr/bin/env python3
"""Exercise real A/B picks and message receipts on a disposable public workbench."""
import argparse
from importlib import import_module
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

cad = import_module("check-cad-review")
button, choose = cad.button, cad.choose


def change_while_pressed(page):
    # Keep the cursor at the position of the previous successful pick.
    page.mouse.down()
    page.keyboard.press("a")
    expect(button(page, "标注")).to_have_attribute("aria-pressed", "true")
    page.mouse.up()


def edge_point(drawing, ordinal, fraction):
    return drawing.locator("polyline").nth(ordinal - 1).evaluate("""(line, fraction) => {
        const p = line.getPointAtLength(line.getTotalLength() * fraction).matrixTransform(line.getScreenCTM())
        return [p.x, p.y]
    }""", fraction)


def check(page, url):
    annotations = []
    page.on("request", lambda r: annotations.append(r.post_data_json)
            if r.method == "POST" and r.url.endswith("/annotations") else None)
    page.goto(url)
    cad.focus_model(page, cad.A)
    pane = cad.focused(page)
    draft = page.get_by_label("标注附件", exact=True)
    checks = draft.get_by_role("checkbox")
    preview_a = pane.locator(".model-canvas").get_attribute("data-preview-id")
    button(pane, "顶视图").click()
    choose(page, "选择", "表面")
    cad.click_cad(page, 10, 10)
    cad.base.selected(page, "face-0003")
    change_while_pressed(page)
    choose(page, "标注", "面")
    cad.click_cad(page, 10, 10)
    page.get_by_label("标注文字").fill("取消这次标注")
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog")).to_have_count(0)
    expect(checks).to_have_count(0)
    assert not annotations, annotations

    cad.click_cad(page, 10, 10)
    key = uuid4().hex[:8]
    face = cad.base.annotate(page, f"A 面 {key}")
    assert face["reference"] == {"preview_id": preview_a, "kind": "face", "entity_id": "fan-seat/face-0003"}
    checks.uncheck()
    history = page.get_by_role("region", name="项目版本历史", exact=True)
    if not history.count():
        button(page, "项目版本历史").click()
    button(history, "打开预览 " + cad.B).click()
    button(page, "项目版本历史").click()
    cad.focus_model(page, cad.B)
    # The message uses the archive UUID. The CAD identity carries a separate manifest ID.
    preview_b = pane.locator(".model-canvas").get_attribute("data-preview-id")
    section = cad.open_cut(page, 1, "XZ", (0, 18, 0))
    assert preview_b and preview_b != preview_a
    assert section["identity"]["version"] == "b-counterbore" and section["identity"]["part_id"] == "fan-seat"
    drawing = cad.drawing(pane)
    expect(drawing).to_have_attribute("data-section-digest", section["brep"]["sha256"])
    choose(page, "选择", "边")
    first = edge_point(drawing, 1, 0.5)
    page.mouse.click(*first)
    expect(drawing).to_have_attribute("data-pick-reference", "1")
    change_while_pressed(page)
    expect(checks).to_have_count(1)
    expect(checks).not_to_be_checked()

    # The former extra help row shifted edge 11 onto edge 4 at this screen position.
    choose(page, "选择", "边")
    target = edge_point(drawing, 11, 0.75)
    page.mouse.click(*target)
    expect(drawing).to_have_attribute("data-pick-reference", "11")
    choose(page, "标注", "轮廓")
    page.mouse.click(*target)
    expect(drawing).to_have_attribute("data-pick-reference", "11")
    expect(checks).to_have_count(2)
    expect(checks.last).to_be_checked()
    expect(button(drawing, "标注剖面轮廓 11")).to_have_css("outline-style", "none")
    page.keyboard.press("Tab")
    adjacent = button(drawing, "标注剖面轮廓 12")
    expect(adjacent).to_be_focused()
    expect(adjacent).to_have_css("vector-effect", "non-scaling-stroke")
    expect(adjacent).not_to_have_css("stroke-dasharray", "none")
    page.keyboard.press("Enter")
    expect(drawing).to_have_attribute("data-pick-reference", "12")
    expect(checks).to_have_count(3)
    page.keyboard.press("Escape")
    expect(drawing.locator("polyline[data-selected]")).to_have_count(0)
    expect(checks).to_have_count(3)
    draft.get_by_role("button", name="移除草稿附件").last.click()
    expect(checks).to_have_count(2)
    choose(page, "选择", "边")
    page.mouse.click(*first)
    expect(drawing).to_have_attribute("data-pick-reference", "1")
    selected = drawing.locator("polyline[data-selected]")
    expect(selected).to_have_count(1)
    page.keyboard.press("Escape")
    expect(selected).to_have_count(0)
    expect(checks.last).to_be_checked()

    message = f"B 截线 {key}"
    page.get_by_label("对话草稿").fill(message)
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/messages")) as sent:
        button(page, "发送消息").click()
    response = sent.value
    assert response.status == 201, response.text()
    assert len(annotations) == 1
    receipt = response.json()
    assert receipt["text"] == message
    for payload in (response.request.post_data_json, receipt):
        [attachment] = payload["attachments"]
        source = attachment["source"]
        assert attachment["preview_id"] == preview_b and source["kind"] == "section_contour"
        assert source["section_id"] == section["section_id"] and source["revision"] == section["revision"]
        assert source["brep_sha256"] == section["brep"]["sha256"] and source["edge_ordinal"] == 11
    assert receipt["attachments"][0]["source"]["section"]["identity"] == section["identity"]
    page.reload()
    article = page.get_by_role("article", name="已发送消息").filter(has_text=message)
    article.get_by_label("已发送附件", exact=True).get_by_role("button").click()
    replay = pane.get_by_label("只读剖面回放", exact=True)
    expect(replay).to_have_attribute("data-section-digest", section["brep"]["sha256"])
    expect(replay.locator("polyline[data-selected]")).to_have_count(1)
    expect(replay.locator("polyline").nth(10)).to_have_attribute("data-selected", "true")
    expect(checks).to_have_count(1)
    expect(checks).not_to_be_checked()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:3000/")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        page = browser.new_page(viewport={"width": 1640, "height": 1000})
        page.set_default_timeout(12000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        check(page, args.url)
        assert not errors, errors
        print("PASS", browser.version)
        browser.close()


if __name__ == "__main__":
    main()

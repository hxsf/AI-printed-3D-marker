#!/usr/bin/env python3
"""UE-08 in real Chromium against a disposable API configured with Bambu Studio."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re

from playwright.sync_api import Error, expect, sync_playwright


def archive_expectations(api, ready, *, require_support=True):
    result = ready["result"]
    slice_id = ready["job"]["slice_id"]
    plates = []
    for number, digest in enumerate(ready["confirm_with"]["plate_gcode_sha256"], 1):
        response = api.get(f"/v1/slices/{slice_id}/artifacts/plate_{number}.gcode")
        assert response.ok
        body = response.body()
        assert sha256(body).hexdigest() == digest
        assert digest == result["artifacts"][f"plate_{number}.gcode"]["sha256"]
        command_arcs = re.findall(rb"^G[23] [^;\r\n]* E([.0-9]+)", body, re.MULTILINE)
        heights = [float(z) for z in re.findall(rb"^; Z_HEIGHT: ([.0-9]+)", body, re.MULTILINE)]
        plates.append({"sha256": digest, "heights": heights, "extruding_arcs": len(command_arcs),
                       "support": b"; FEATURE: Support\n" in body})
    assert len(plates) == 2 and plates[0]["sha256"] != plates[1]["sha256"]
    if require_support:
        assert plates[1]["extruding_arcs"] > 0 and plates[1]["support"]
    return plates


def path_locator(pane):
    return pane.locator(".slice-view")


def check_path(pane, plate, expected, layer=None):
    view = path_locator(pane)
    expect(view).to_have_attribute("data-plate", str(plate))
    expect(view).to_have_attribute("data-gcode-sha256", expected["sha256"])
    expect(view.locator("canvas")).to_be_visible(timeout=20_000)
    expect(view.locator(".slice-canvas")).to_have_attribute("data-arc-moves", str(expected["extruding_arcs"]))
    if expected["support"]:
        expect(view.locator(".slice-canvas")).not_to_have_attribute("data-support-segments", "0")
        expect(view.get_by_text("支撑", exact=True)).to_be_visible()
    else:
        expect(view.locator(".slice-canvas")).to_have_attribute("data-support-segments", "0")
    heights = expected["heights"]
    layer = layer or len(heights)
    expect(view.get_by_role("slider")).to_have_value(str(layer))
    expect(view.locator(".slice-layer-readout")).to_have_text(
        f"层 {layer} / {len(heights)}Z {heights[layer - 1]:.2f} / {heights[-1]:.2f} mm")
    return view


def scenario(browser, url, output):
    context = browser.new_context(viewport={"width": 1440, "height": 940}, base_url=url)
    page = context.new_page()
    try:
        page.goto(url)
        return exercise(page, output)
    finally:
        context.close()


def exercise(page, output, prepare=None, *, preview_id=None, open_source=None):
    # Make the original HTTP request finish even if the Viewer aborts its consumer.
    keep_fetch = r"""{
      const fetch = window.fetch.bind(window);
      window.fetch = (url, options) =>
        /\/plate_[12]\.gcode$/.test(String(url))
          ? fetch(url, {...options, signal: undefined}) : fetch(url, options);
    }"""
    page.add_init_script(keep_fetch)
    page.evaluate(keep_fetch)
    writes = []
    errors = []
    page.on("request", lambda request: writes.append((request.url, request.post_data_json))
            if request.method == "POST" and re.search(r"/(?:approve|slices|confirm|print-queue)$", request.url) else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    api = page.request
    before_queue = api.get("/v1/print-queue?limit=20").json()["items"]

    chat = page.get_by_role("region", name="对话", exact=True)
    if prepare is None:
        chat.get_by_text("准备切片", exact=True).click()
        chat.get_by_label("归档模型").select_option(label="修订版 · 平底沉孔")
    else:
        prepare()
        expect(chat.get_by_label("归档模型")).to_have_value(preview_id)
        assert writes == []  # The handoff only prepares the form.
    expect(chat.get_by_role("checkbox", name="启用支撑")).to_be_checked()
    with page.expect_response(lambda response: "/model-approvals/" in response.url and response.request.method == "POST") as started:
        chat.get_by_role("button", name="审批模型并切片").click()
    assert started.value.status == 202, started.value.text()
    slice_id = started.value.json()["job"]["slice_id"]
    chat.get_by_role("button", name="打开切片结果 1").click()
    panel = page.get_by_role("region", name="切片结果", exact=True)
    expect(panel.get_by_role("button", name="确认此切片结果")).to_be_enabled(timeout=90_000)
    expect(panel.get_by_role("button", name="加入本机待打印队列")).to_be_disabled()
    assert len(writes) == 2 and writes[1][1]["plates"][1]["orientation"] == "flipped_x"
    assert api.get("/v1/print-queue?limit=20").json()["items"] == before_queue
    ready = api.get(f"/v1/slices/{slice_id}").json()
    plates = archive_expectations(api, ready)
    left = page.get_by_role("tabpanel").filter(has=page.locator(".slice-view")).first
    check_path(left, 1, plates[0])
    if preview_id:
        assert ready["job"]["approval"]["preview_id"] == preview_id
        expect(path_locator(left)).to_have_attribute("data-preview-id", preview_id)
    if open_source:
        open_source(panel)
        chat.get_by_role("button", name="打开切片结果 1").click()
        check_path(left, 1, plates[0])
    plate2 = panel.get_by_role("region", name="盘 2 切片数据")
    expect(plate2.get_by_text("有支撑", exact=True)).to_be_visible()
    expect(plate2.get_by_text("不可用", exact=True)).to_be_visible()
    expect(plate2.get_by_text("Bambu Lab H2C 0.4 nozzle", exact=True)).to_be_visible()

    panel.get_by_role("button", name="盘 2", exact=True).click()
    view = check_path(left, 2, plates[1])
    initial_segments = int(view.locator(".slice-canvas").get_attribute("data-wall-segments"))
    readout = view.locator(".slice-layer-readout")
    rail = view.get_by_role("slider")
    box = rail.bounding_box()
    view_box = view.bounding_box()
    readout_box = readout.bounding_box()
    assert view_box["x"] + view_box["width"] - 10 <= box["x"] + box["width"] <= view_box["x"] + view_box["width"]
    assert readout_box["y"] + readout_box["height"] <= box["y"]
    assert 20 <= box["width"] <= 30
    x = box["x"] + box["width"] / 2
    page.mouse.move(x, box["y"] + 5)
    page.mouse.down()
    page.mouse.move(x, box["y"] + box["height"] * 0.43, steps=12)
    page.mouse.up()
    dragged = int(rail.input_value())
    assert 1 < dragged < len(plates[1]["heights"])
    check_path(left, 2, plates[1], dragged)
    assert 0 < int(view.locator(".slice-canvas").get_attribute("data-wall-segments")) < initial_segments
    assert readout.bounding_box() == readout_box
    rail.press("Home")
    check_path(left, 2, plates[1], 1)
    rail.press("ArrowUp")
    check_path(left, 2, plates[1], 2)
    for _ in range(16):
        rail.press("ArrowUp")
    check_path(left, 2, plates[1], 18)
    panel.get_by_role("button", name="盘 1", exact=True).click()
    check_path(left, 1, plates[0])
    panel.get_by_role("button", name="盘 2", exact=True).click()
    check_path(left, 2, plates[1], 18)

    panel.get_by_role("button", name="并排查看切片").click()
    panes = page.get_by_role("tabpanel").filter(has=page.locator(".slice-view"))
    expect(panes).to_have_count(2)
    right = panes.nth(1)
    check_path(right, 1, plates[0])
    check_path(left, 2, plates[1], 18)
    panel.get_by_role("button", name="盘 2", exact=True).click()
    right_view = check_path(right, 2, plates[1])
    right_view.get_by_role("slider").press("Home")
    check_path(right, 2, plates[1], 1)
    check_path(left, 2, plates[1], 18)
    panel.get_by_role("button", name="盘 1", exact=True).click()
    check_path(right, 1, plates[0])
    page.screenshot(path=str(output / "ue08-split.png"))
    page.get_by_role("button", name="暗色主题").click()
    expect(page.locator(".workbench")).to_have_attribute("data-theme", "dark")
    check_path(left, 2, plates[1], 18)
    check_path(right, 1, plates[0])
    # The toolbar controls only the focused Viewer, including a slice on either side.
    toolbar = page.get_by_role("toolbar", name="公共工具栏")
    left.get_by_role("slider").focus()
    expect(toolbar.get_by_role("button", name="选择", exact=True)).to_be_disabled()
    expect(toolbar.get_by_role("button", name="测量", exact=True)).to_be_disabled()
    toolbar.get_by_role("button", name="移动工具菜单").click()
    toolbar.get_by_role("button", name="旋转视图", exact=True).click()
    expect(left.locator(".slice-canvas")).to_have_attribute("data-motion", "orbit")
    expect(right.locator(".slice-canvas")).to_have_attribute("data-motion", "auto")
    page.get_by_role("button", name="布局", exact=True).click()
    page.get_by_role("button", name="双行", exact=True).click()
    expect(toolbar.get_by_role("button", name="旋转视图", exact=True)).to_have_attribute("aria-pressed", "true")
    toolbar.get_by_role("button", name="移动 Auto", exact=True).click()
    expect(left.locator(".slice-canvas")).to_have_attribute("data-motion", "auto")
    page.get_by_role("button", name="布局", exact=True).click()
    page.get_by_role("button", name="单行", exact=True).click()
    canvas_box = left.locator("canvas").bounding_box()
    canvas_center = (canvas_box["x"] + canvas_box["width"] * 0.4, canvas_box["y"] + canvas_box["height"] / 2)
    page.mouse.move(*canvas_center)
    page.mouse.down(button="right")
    page.mouse.move(canvas_center[0] + 38, canvas_center[1] - 15, steps=10)
    page.mouse.up(button="right")
    check_path(left, 2, plates[1], 18)
    pane_id = left.get_attribute("id").removeprefix("viewer-")
    def camera_pose():
        return page.evaluate("""id => JSON.parse(localStorage.getItem('marker-workbench/slice-view-state-v1'))
            [id].views['2'].pose""", pane_id)

    pose = camera_pose()
    assert len(pose["position"]) == 3
    page.mouse.move(*canvas_center)
    page.mouse.down(button="right")
    page.mouse.move(canvas_center[0] - 70, canvas_center[1] + 25, steps=10)
    page.keyboard.press("Escape")
    page.mouse.up(button="right")
    assert camera_pose() == pose
    check_path(left, 2, plates[1], 18)
    check_path(right, 1, plates[0])
    page.screenshot(path=str(output / "ue08-dark.png"))
    page.get_by_role("button", name="亮色主题").click()
    right.get_by_role("slider").focus()

    # Hold a real plate 2 reply, return to plate 1, and only then deliver the old bytes.
    waiting = []
    pattern = f"**/v1/slices/{slice_id}/artifacts/plate_2.gcode"
    page.route(pattern, lambda route: waiting.append(route), times=1)
    panel.get_by_role("button", name="盘 2", exact=True).click()
    expect(path_locator(right)).to_have_attribute("data-plate", "2")
    expect(right.get_by_text("正在校验并读取刀路…")).to_be_visible()
    # HTTP interception is asynchronous with respect to the selection update.
    for _ in range(40):
        if waiting:
            break
        page.wait_for_timeout(25)
    assert len(waiting) == 1
    panel.get_by_role("button", name="盘 1", exact=True).click()
    check_path(right, 1, plates[0])
    waiting[0].fulfill(response=waiting[0].fetch())
    expect(path_locator(right)).to_have_attribute("data-plate", "1")
    # A following same-plate read exercises the parser again after the held route finishes.
    page.wait_for_timeout(200)
    check_path(right, 1, plates[0])
    check_path(left, 2, plates[1], 18)

    def corrupt(route):
        response = route.fetch()
        data = response.body()
        route.fulfill(response=response, body=data[:-1] + bytes([data[-1] ^ 1]))

    page.route(pattern, corrupt, times=1)
    panel.get_by_role("button", name="盘 2", exact=True).click()
    expect(right.get_by_text("无法读取该盘刀路", exact=True)).to_be_visible()
    expect(right.get_by_text("下载内容与归档摘要不符", exact=True)).to_be_visible()
    expect(path_locator(right).locator("canvas")).to_have_count(0)
    expect(panel.get_by_role("button", name="确认此切片结果")).to_be_disabled()
    right.get_by_role("button", name="重试").click()
    check_path(right, 2, plates[1], 1)
    with page.expect_response(f"**/v1/slices/{slice_id}/confirm") as confirmed:
        panel.get_by_role("button", name="确认此切片结果").click()
    confirmation = confirmed.value.json()
    assert confirmed.value.ok
    assert writes[-1][1] == ready["confirm_with"]
    assert api.get("/v1/print-queue?limit=20").json()["items"] == before_queue
    expect(panel.get_by_role("button", name="切片结果已确认")).to_be_disabled()

    # Lose the response after the real server commits. A later explicit retry must
    # use the same confirmation and return the original item.
    accepted = []

    def lose_enqueue_reply(route):
        response = route.fetch()
        assert response.status == 201
        accepted.append(response.json())
        route.abort("failed")

    page.route("**/v1/print-queue", lose_enqueue_reply, times=1)
    panel.get_by_role("button", name="加入本机待打印队列").click()
    expect(panel.get_by_role("alert")).to_be_visible()
    assert len(accepted) == 1
    selection = {"slice_id": slice_id, "receipt_sha256": confirmation["receipt_sha256"],
                 "confirmation_id": confirmation["id"]}
    assert writes[-1][1] == selection
    page.reload()
    check_path(left, 2, plates[1], 18)
    check_path(right, 2, plates[1], 1)
    expect(panel.get_by_role("button", name="切片结果已确认")).to_be_visible()
    with page.expect_response(lambda response: response.url.endswith("/v1/print-queue") and
                              response.request.method == "POST") as queued:
        panel.get_by_role("button", name="加入本机待打印队列").click()
    assert queued.value.status == 200
    item = queued.value.json()
    assert item["id"] == accepted[0]["id"] and writes[-1][1] == selection
    queue = page.get_by_role("region", name="本机待打印队列", exact=True)
    row = queue.locator(f'[data-queue-id="{item["id"]}"]')
    expect(row).to_be_visible()
    expected_source = preview_id or ready["job"]["approval"]["preview_id"]
    expect(row.locator("small").first).to_have_attribute("title", expected_source)
    matching = [entry for entry in api.get("/v1/print-queue?limit=20").json()["items"]
                if entry["binding"]["selection"]["slice_id"] == slice_id]
    assert matching == [item]
    downloaded = api.get(item["artifact_base_url"] + "plate_2.gcode")
    assert downloaded.ok and sha256(downloaded.body()).hexdigest() == plates[1]["sha256"]
    assert len(writes) == 5 and not errors, errors
    page.screenshot(path=str(output / "ue08-queue.png"))

    result = {"case": "UE-08", "status": "passed", "chromium": page.context.browser.version,
              "slice_id": slice_id, "confirmation_id": confirmation["id"], "queue_id": item["id"],
              "receipt_sha256": confirmation["receipt_sha256"], "plates": plates,
              "pointer_drag_layer": dragged, "split_layers_restored_on_reload": [18, 1],
              "old_reply_delivered_after_plate_change": True, "corrupt_bytes_rejected_and_retried": True,
              "queue_empty_for_slice_until_explicit_enqueue": True, "lost_reply_retried_after_reload": True,
              "queue_retry_http_status": queued.value.status, "queue_plate_2_sha256_verified": True,
              "theme_and_right_drag_preserved_layers": True, "shared_toolbar_follows_slice_focus": True}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:5173/")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        try:
            result = scenario(browser, args.url, args.output)
            (args.output / "ue08.json").write_text(json.dumps(result, indent=2) + "\n")
        except Error:
            for context in browser.contexts:
                for page in context.pages:
                    page.screenshot(path=str(args.output / "ue08-failure.png"))
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Verify multipart review through Chromium against an isolated production launcher."""

import argparse
from hashlib import sha256
from importlib import import_module
from io import BytesIO
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
from uuid import uuid4
from xml.etree import ElementTree
from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright

from review_ink_browser import LOOP, MODEL_LASSO, draw, replay, set_tool
from single_host_deployment import Deployment, ROOT, cad_ui as cad, measure_ui

workbench = import_module("check-parameter-workbench")
multipart = import_module("seed-multipart")
button = cad.button


def visibility(scope, preview, visible):
    canvas = scope.locator(".model-canvas")
    expect(canvas).to_have_attribute("data-preview-id", preview)
    expect(canvas).to_have_attribute("data-visible-part-ids", json.dumps(visible, separators=(",", ":")))
    return canvas


def top_point(page, x, y):
    rect = cad.focused(page).locator(".model-canvas").bounding_box()
    scale = min(rect["width"], rect["height"]) / (39 * 1.55)
    return (rect["x"] + rect["width"] / 2 + (x + 2.5) * scale,
            rect["y"] + rect["height"] / 2 - y * scale)


def both_parts_on_each_plate(api, queued, stl):
    source = {row[i:i + 3] for row in struct.iter_unpack("<12fH", stl[84:]) for i in (3, 6, 9)}
    response = api.get(queued["artifact_base_url"] + "input.3mf")
    assert response.ok
    with ZipFile(BytesIO(response.body())) as archive:
        project = ElementTree.fromstring(archive.read("3D/3dmodel.model"))
    objects = project.findall("./{*}resources/{*}object")
    assert len(objects) == 2
    part_bounds = []
    for model in objects:
        vertices = {tuple(float(vertex.attrib[axis]) for axis in "xyz")
                    for vertex in model.findall(".//{*}vertex")}
        assert vertices == source
        xs = [point[0] for point in vertices]
        base, pin = [x for x in xs if x < 0], [x for x in xs if x > 0]
        assert min(base) == -22 and max(base) == -4
        assert abs(min(pin) - 9) < 0.015 and abs(max(pin) - 17) < 0.015
        assert len(base) + len(pin) == len(xs)
        part_bounds.append([[min(base), max(base)], [min(pin), max(pin)]])
    return part_bounds


def scenario(browser, deploy, output, fixture_dir):
    url = deploy.start("original")
    sid, (a, b) = multipart.seed(url, fixture_dir)
    context = browser.new_context(base_url=url, viewport={"width": 1660, "height": 980})
    page, api = context.new_page(), context.request
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    path = f"/v1/sessions/{sid}/messages"
    artifact = f"/v1/previews/{b['id']}/artifacts/model.stl"
    stl = api.get(artifact)
    assert stl.ok and stl.body() == (fixture_dir / "fixture-v2/model.stl").read_bytes()
    stl_digest = sha256(stl.body()).hexdigest()

    page.goto(f"/?session={sid}")
    button(page, "打开预览 fixture-v1").click()
    button(page, "打开预览 fixture-v2").click()
    cad.choose(cad.focused(page), "拆分视图", "左右分屏")
    model_a = page.get_by_role("tabpanel").filter(has=page.locator(f'.model-canvas[data-preview-id="{a["id"]}"]'))
    model_b = page.get_by_role("tabpanel").filter(has=page.locator(f'.model-canvas[data-preview-id="{b["id"]}"]'))
    a_tab = page.get_by_role("tab", name=re.compile(r"^模型 .*fixture-v1$"))
    b_tab = page.get_by_role("tab", name=re.compile(r"^模型 .*fixture-v2$"))
    b_tab.click()
    canvas_b = visibility(model_b, b["id"], ["base", "pin"])
    visibility(model_a, a["id"], ["base", "pin"])
    cad.choose(page, "添加控件", "零件树")
    parts = page.get_by_role("region", name="零件树", exact=True)
    navigator = page.get_by_role("region", name="导航器", exact=True)

    button(parts, "pin").click()
    expect(button(parts, "pin")).to_have_attribute("aria-pressed", "true")
    expect(canvas_b).to_have_attribute("data-selected-part", "pin")
    expect(canvas_b).to_have_attribute("data-selected-faces", re.compile(r"^[1-9][0-9]*$"))
    expect(model_a.locator(".model-canvas")).not_to_have_attribute("data-selected-part", "pin")

    button(parts, "隐藏 base").click()
    visibility(model_b, b["id"], ["pin"])
    visibility(navigator, b["id"], ["pin"])
    visibility(model_a, a["id"], ["base", "pin"])
    button(parts, "独看 base").click()
    visibility(model_b, b["id"], ["base"])
    visibility(navigator, b["id"], ["base"])
    visibility(model_a, a["id"], ["base", "pin"])
    expect(button(parts, "pin")).to_be_disabled()
    page.screenshot(path=output / "multipart-viewers.png", animations="disabled")

    a_tab.click()
    visibility(navigator, a["id"], ["base", "pin"])
    b_tab.click()
    button(model_b, "顶视图").click()
    pose = measure_ui.pose(page)
    mini = visibility(navigator, b["id"], ["base"])
    mini_box = mini.bounding_box()
    x, y = mini_box["x"] + mini_box["width"] / 2, mini_box["y"] + mini_box["height"] / 2
    before_navigation = mini.screenshot()
    page.mouse.move(x, y)
    page.mouse.wheel(0, -200)
    page.mouse.down()
    page.mouse.move(x + 25, y + 16, steps=6)
    page.mouse.up()
    page.mouse.move(3, 64)
    assert mini.screenshot() == before_navigation and measure_ui.pose(page) == pose

    cad.choose(page, "选择", "表面")
    page.mouse.move(*top_point(page, 13, 0))
    page.mouse.click(*top_point(page, 13, 0))
    expect(canvas_b).not_to_have_attribute("data-pick-reference", re.compile(r"^pin/"))
    button(parts, "恢复显隐 base").click()
    visibility(model_b, b["id"], ["pin"])
    page.mouse.move(*top_point(page, 13, 0))
    expect(canvas_b).to_have_attribute("data-hover-reference", re.compile(r"^pin/face-"))
    page.mouse.click(*top_point(page, 13, 0))
    native_id = canvas_b.get_attribute("data-pick-reference")
    assert native_id and native_id.startswith("pin/face-"), native_id

    reference = {"preview_id": b["id"], "kind": "face", "entity_id": native_id}
    resolve = f"/v1/previews/{b['id']}/resolve"
    verified = workbench.reply(api.post(resolve, data=reference))["cad_reference"]
    assert verified["part_id"] == "pin" and verified["preview_id"] == b["cad_identity"]["preview_id"]
    workbench.reply(api.post(resolve, data={**reference, "entity_id": native_id.replace("pin/", "base/")}), 422)

    cad.choose(page, "测量", "孔径")
    result = cad.response_to(page, "measure_circle", lambda: page.mouse.click(*top_point(page, 17, 0)))
    assert result["status"] == "measured" and abs(result["diameter_mm"] - 8) < 1e-7, result
    assert result["reference"]["part_id"] == "pin"
    assert result["reference"]["preview_id"] == b["cad_identity"]["preview_id"]
    expect(model_b.get_by_label("测量读数")).to_contain_text("Ø8.00 mm")

    cad.choose(page, "标注", "面")
    page.mouse.click(*top_point(page, 13, 0))
    face_caption = "pin 圆柱顶面"
    annotation = cad.base.annotate(page, face_caption)
    assert annotation["reference"] == reference

    layer = set_tool(page, "lasso")
    draw(page, layer, LOOP)
    page.get_by_role("textbox", name="对话草稿").fill("公开多工件样件的只显示 pin 审查")
    with page.expect_response(lambda response: response.url.endswith(path) and response.request.method == "POST") as sent:
        button(page, "发送消息").click()
    stored = workbench.reply(sent.value, 201)
    face, ink = stored["attachments"]
    assert face["source"]["annotation"]["id"] == annotation["id"]
    assert ink["preview_id"] == b["id"] and ink["source"]["frame"]["hidden_parts"] == ["base"]
    payload = sent.value.request.post_data_json
    forged = payload["attachments"][1]
    forged["source"]["frame"]["hidden_parts"] = ["unknown-part"]
    workbench.reply(api.post(path, data={**payload, "submission_id": str(uuid4())}), 422)

    visibility(model_b, b["id"], ["pin"])
    cad.choose(page, "剖面", "新建切面")
    editor = page.get_by_label("坐标与角度")
    button(editor, "XZ").click()
    for axis in "XYZ":
        cad.field(editor, f"锚点 {axis}（mm）", 0)
    button(editor, "完成").click()
    section = cad.response_to(page, "section", lambda: cad.choose(page, "剖面", "打开剖面"))
    assert section["status"] == "intersected" and section["identity"] == b["cad_identity"]
    section_xs = [point[0] for edge in section["edges"] for point in (edge["start_mm"], edge["end_mm"])]
    assert {round(x, 4) for x in section_xs} == {-22, -4, 9, 17}

    b_tab.click()
    button(parts, "显示 base").click()
    button(parts, "隐藏 pin").click()
    visibility(model_b, b["id"], ["base"])
    sliced, queued = workbench.freeze_slice(page, api, preview=b, require_support=False)
    placement = sliced["result"]["slicer_observations"]["plates"][1]
    assert all(abs(a - b) < 0.001 for a, b in zip(placement["observed_model_bbox_mm"], placement["bbox_mm"]))
    if b["parameters"]["base_height_mm"] == 4:
        assert placement["support_used"] is True
        assert placement["observed_bbox_mm"][0] < placement["bbox_mm"][0] - 2
    plate_bounds = both_parts_on_each_plate(api, queued, stl.body())
    archives = workbench.archive_digests(api, queued)
    assert sha256(api.get(artifact).body()).hexdigest() == stl_digest
    assert workbench.reply(api.get(f"/v1/previews/{a['id']}")) == a
    assert workbench.reply(api.get(f"/v1/previews/{b['id']}")) == b
    button(page, "关闭本机待打印队列").click()
    button(page, "关闭切片结果").click()
    history_message = page.get_by_role("article", name="已发送消息", exact=True)
    button(history_message, face_caption).click()
    live = visibility(cad.focused(page), b["id"], ["base", "pin"])
    expect(live).to_have_attribute("data-pick-reference", native_id)
    expect(live).to_have_attribute("data-selected-faces", "1")
    visibility(model_a, a["id"], ["base", "pin"])
    original_path = replay(page, ink, MODEL_LASSO)
    history = page.locator(f'#viewer-ink-{ink["id"]}')
    visibility(history, b["id"], ["pin"])
    assert workbench.reply(api.get(path)) == [stored]
    assert not errors, errors

    context.close()
    deploy.stop()
    url = deploy.start("restarted")
    fresh = browser.new_context(base_url=url, viewport={"width": 1430, "height": 880})
    page = fresh.new_page()
    page.goto(f"/?session={sid}")
    assert replay(page, ink, MODEL_LASSO) == original_path
    visibility(page.locator(f'#viewer-ink-{ink["id"]}'), b["id"], ["pin"])
    assert workbench.reply(fresh.request.get(path)) == [stored]
    assert workbench.archive_digests(fresh.request, queued) == archives
    page.screenshot(path=output / "multipart-history.png", animations="disabled")
    fresh.close()
    return {
        "browser": browser.version, "public_fixture": "base and pin", "session": sid,
        "base_height_mm": b["parameters"]["base_height_mm"], "flipped_placement": placement,
        "preview_ids": [a["id"], b["id"]], "selected_face": native_id, "native_circle": result["reference"],
        "diameter_mm": result["diameter_mm"], "section_x_coordinates_mm": sorted(set(section_xs)),
        "section_sha256": section["brep"]["sha256"], "independent_viewers": True, "navigator_read_only": True,
        "ink_mask_after_restart": ["base"], "original_stl_sha256": stl_digest,
        "slice_id": sliced["job"]["slice_id"], "queue_id": queued["id"],
        "input_3mf_x_bounds_mm_by_plate": plate_bounds, "queue_archives": archives,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--base-height", type=int, choices=(4, 6), default=6)
    parser.add_argument("--scratch-parent", type=Path, help="Scratch parent visible to rootless Docker")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    expect.set_options(timeout=20_000)
    args.output.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(prefix="marker-multipart-", dir=args.scratch_parent) as directory, sync_playwright() as pw:
        workspace = Path(directory)
        fixture_dir = workspace / "fixture"
        subprocess.run([sys.executable, "-m", "cad_samples.multipart_fixture", "--output", fixture_dir,
                        "--base-height", str(args.base_height)],
                       cwd=ROOT, check=True)
        deploy = Deployment(workspace / "data", args.output)
        browser = pw.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        try:
            report = scenario(browser, deploy, args.output, fixture_dir)
            summary = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
            (args.output / "result.json").write_text(summary)
            print(summary, end="")
        finally:
            browser.close()
            deploy.stop()


if __name__ == "__main__":
    main()

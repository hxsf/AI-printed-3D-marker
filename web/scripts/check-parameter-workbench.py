#!/usr/bin/env python3
"""UE-07 using Chromium, the public A/B fixture and the repo's gated CAD Agent image."""

import argparse
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import re
import subprocess
import time

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[2]
WRITE = re.compile(r"/(?:parameter-edits|correct-parameters)$")
cad = import_module("check-cad-review")
measure = import_module("check-measurement-toolbar")
slice_ui = import_module("check-slice-workbench")


def reply(response, status=200):
    assert response.status == status, (response.status, response.text())
    return response.json()


def seed(api, url, bin_dir):
    session = reply(api.post("/v1/sessions", data={}), 201)
    path = f"/v1/sessions/{session['id']}"
    base = None
    previews = []
    for variant, goal in [("v1", "载入公开 A 风扇座"), ("v2", "载入公开 B 风扇座")]:
        status = reply(api.get(path))
        attempt = reply(api.post(path + "/attempts", data={"base_preview_id": base,
                        "expected_input_revision": status["input_revision"], "goal": goal}), 201)
        run = subprocess.run([str(bin_dir / "fake-agent"), "--api", url, "--attempt", attempt["id"],
                              "--variant", variant], cwd=ROOT, check=True, capture_output=True, text=True)
        candidate = json.loads(run.stdout)["body"]
        base = candidate["id"]
        previews.append(candidate)
        reply(api.post(f"/v1/attempts/{attempt['id']}/finish", data={
            "input_revision": attempt["input_revision"], "outcome": "completed"}))
    return session["id"], *previews


def wait_for(page, note, predicate, seconds=40):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if result := predicate():
            return result
        page.wait_for_timeout(80)
    raise AssertionError(note)


def wait_for_cad(page, attempt, data_dir):
    workspace = Path(attempt["workspace_path"]).resolve()
    assert workspace.is_relative_to(data_dir.resolve()) and workspace.name == attempt["id"]
    wait_for(page, "CAD STEP was not exported", lambda: (workspace / "cad-gate.json").exists())
    assert json.loads((workspace / "cad-gate.json").read_text())["phase"] == "step_exported"
    assert (workspace / "candidate/b-counterbore/model.brep").stat().st_size
    return workspace


def assert_model(pane, preview):
    expect(pane.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=20_000)
    expect(pane.locator(".model-canvas")).to_have_attribute("data-preview-id", preview)


def assert_depth(pane, depth):
    expect(pane.get_by_text(f"实测孔深 {depth:.2f} mm", exact=True)).to_be_visible(timeout=30_000)


def freeze_slice(page, api, *, preview, index=1, prepare=None, require_support=True):
    chat = page.get_by_role("region", name="对话", exact=True)
    if prepare:
        prepare()
        expect(chat.get_by_label("归档模型")).to_have_value(preview["id"])
    else:
        chat.get_by_text("准备切片", exact=True).click()
        chat.get_by_label("归档模型").select_option(preview["id"])
    before = reply(api.get("/v1/print-queue"))["items"]
    with page.expect_response(lambda response: "/model-approvals/" in response.url and response.request.method == "POST") as response:
        chat.get_by_role("button", name="审批模型并切片").click()
    job = reply(response.value, 202)["job"]
    approval = job["approval"]
    expected = {asset["name"]: asset["sha256"] for asset in preview["snapshot"]["artifacts"]}
    assert approval["preview_id"] == preview["id"]
    assert approval["manifest_sha256"] == expected["manifest.json"]
    assert approval["model_stl_sha256"] == expected["model.stl"]

    sid = job["slice_id"]
    chat.get_by_role("button", name=f"打开切片结果 {index}", exact=True).click()
    panel = page.get_by_role("region", name="切片结果", exact=True)
    confirm = panel.get_by_role("button", name="确认此切片结果")
    expect(confirm).to_be_enabled(timeout=90_000)
    ready = reply(api.get(f"/v1/slices/{sid}"))
    view = page.locator(f'.slice-view[data-slice-id="{sid}"]')
    expect(view).to_have_attribute("data-preview-id", preview["id"])
    plates = slice_ui.archive_expectations(api, ready, require_support=require_support)
    for number, plate in enumerate(plates, 1):
        panel.get_by_role("button", name=f"盘 {number}", exact=True).click()
        slice_ui.check_path(view.locator("xpath=ancestor::*[@role='tabpanel']"), number, plate)

    enqueue = panel.get_by_role("button", name="加入本机待打印队列")
    expect(enqueue).to_be_disabled()
    with page.expect_response(f"**/v1/slices/{sid}/confirm") as confirmed:
        confirm.click()
    confirmation = reply(confirmed.value)
    assert reply(api.get("/v1/print-queue"))["items"] == before
    assert confirmation["receipt_sha256"] == ready["confirm_with"]["receipt_sha256"]
    expect(enqueue).to_be_enabled()
    with page.expect_response(lambda response: response.url.endswith("/v1/print-queue") and
                              response.request.method == "POST") as queued:
        enqueue.click()
    item = reply(queued.value, 201)
    assert item["binding"]["cad_identity"] == preview["cad_identity"]
    assert item["binding"]["approval"] == approval
    assert item["binding"]["selection"] == {
        "slice_id": sid, "confirmation_id": confirmation["id"], "receipt_sha256": confirmation["receipt_sha256"],
    }
    assert item["binding"]["artifacts"]["sliced.3mf"]["sha256"] == ready["confirm_with"]["sliced_3mf_sha256"]
    for number, plate in enumerate(plates, 1):
        assert item["binding"]["artifacts"][f"plate_{number}.gcode"]["sha256"] == plate["sha256"]

    frozen = reply(api.get(f"/v1/slices/{sid}"))
    row = page.locator(f'[data-queue-id="{item["id"]}"]')
    expect(row).to_be_visible()
    expect(row.locator("small").first).to_have_attribute("title", preview["id"])
    return frozen, item


def archive_digests(api, item):
    archives = {}
    for name, record in item["binding"]["artifacts"].items():
        response = api.get(item["artifact_base_url"] + name)
        assert response.ok
        data = response.body()
        archives[name] = sha256(data).hexdigest()
        assert len(data) == record["byte_length"] and archives[name] == record["sha256"]
    return archives


def scenario(page, args):
    api = page.context.request
    session, a, b = seed(api, args.url, args.bin_dir)
    root = f"/v1/sessions/{session}"
    annotation_path = f"/v1/previews/{b['id']}/annotations"
    annotation = reply(api.post(annotation_path, data={"reference": {
        "preview_id": b["id"], "kind": "face", "entity_id": b["sample_recess_wall"],
    }, "text": "公开样件原版孔壁"}), 201)
    page.goto(f"{args.url.rstrip('/')}/?session={session}")
    write_requests, sections, errors = [], [], []

    def observe(request):
        if request.method != "POST":
            return
        if WRITE.search(request.url):
            write_requests.append((request.url, request.post_data_json))
        if request.url.endswith("/cad-review") and request.post_data_json.get("operation") == "section":
            sections.append((request.url.split("/")[-2], request.post_data_json))

    page.on("request", observe)
    page.on("pageerror", lambda error: errors.append(str(error)))
    frozen, item = freeze_slice(page, api, preview=b)
    page.get_by_role("button", name="关闭本机待打印队列", exact=True).click()
    page.get_by_role("button", name="关闭切片结果", exact=True).click()
    slice_id = frozen["job"]["slice_id"]
    archived = archive_digests(api, item)

    chat = page.get_by_role("region", name="对话", exact=True)
    open_a = chat.get_by_role("button", name="打开预览 初版 · 沉头孔")
    open_b = chat.get_by_role("button", name="打开预览 修订版 · 平底沉孔")
    open_a.click()
    page.get_by_role("button", name="添加控件", exact=True).click()
    page.get_by_role("button", name="参数", exact=True).click()
    panel = page.get_by_role("region", name="参数", exact=True)
    expect(panel.get_by_text("此版本没有可编辑参数")).to_be_visible()
    expect(panel.get_by_role("textbox")).to_have_count(0)

    open_b.click()
    cad.choose(page, "剖面", "打开剖面 归档")
    expect(page.locator(f"#viewer-section-{b['id']}").get_by_role("img", name="已归档 CAD 剖面图")).to_be_visible()
    open_b.click()
    expect(panel.get_by_text("1.80 mm", exact=True)).to_be_visible()
    panel.get_by_role("button", name="打开参数草稿", exact=True).click()
    draft_id = f"parameters-{b['id']}"
    model = page.locator(f"#viewer-{draft_id}")
    cut_id = draft_id + "-archive-cut"
    section = page.locator(f"#viewer-{cut_id}")
    assert_model(model, b["id"])
    assert_depth(section, 1.8)
    model.get_by_role("button", name="顶视图", exact=True).click()
    section.get_by_role("button", name="翻转剖面观察方向", exact=True).click()
    expect(section.locator(".section-canvas")).to_have_attribute("data-observation-flipped", "true")

    # Keep the frozen B model visible in a separate editor group.
    open_b.click()
    frozen_tab = page.get_by_role("tab", name=re.compile(r"^模型 · 风扇座 · 修订版"))
    history_group = frozen_tab.locator("xpath=ancestor::section[contains(@class,'editor-pane')]")
    history_group.get_by_role("button", name="拆分视图").click()
    history_group.get_by_role("button", name="左右分屏").click()
    history = page.locator(f"#viewer-model-{b['id']}")
    assert_model(history, b["id"])
    expect(panel.get_by_role("textbox")).to_have_count(0)
    page.get_by_role("tab", name=re.compile(r"^模型 · 参数草稿")).click()
    nav = page.get_by_role("region", name="导航器", exact=True)
    assert_model(nav, b["id"])
    field = panel.get_by_role("textbox", name="孔深")
    expect(field).to_have_value("1.8")
    pose = page.evaluate("""id => JSON.parse(localStorage.getItem('marker-workbench/views-v1'))[id].pose""", draft_id)
    assert pose and len(pose["position"]) == 3

    cad.choose(page, "测量", "孔径")
    target = (18, 14.5, 6)
    circle = lambda: page.mouse.click(*measure.project(page, target))
    before_circle = cad.response_to(page, "measure_circle", circle)
    assert before_circle["identity"] == b["cad_identity"] and before_circle["diameter_mm"] == 7
    expect(model.get_by_label("测量读数")).to_contain_text("Ø7.00 mm")
    held_circle = []

    def hold_circle(route):
        if route.request.post_data_json.get("operation") != "measure_circle" or held_circle:
            route.continue_()
            return
        held_circle.append((route, route.fetch()))

    old_circle_url = f"**/v1/previews/{b['id']}/cad-review"
    page.route(old_circle_url, hold_circle)
    circle()
    wait_for(page, "original circle reply did not arrive", lambda: held_circle)
    expect(model.get_by_label("测量读数")).to_have_attribute("data-phase", "pending")

    waits = []

    def hold_old(route):
        if waits or route.request.method != "GET":
            route.continue_()
            return
        captured = route.fetch()
        if captured.ok and captured.json().get("parameter_edit", {}).get("value") == 2.1:
            waits.append((route, captured))
        else:
            route.fulfill(response=captured)

    page.route("**/v1/attempts/*", hold_old)
    with page.expect_response(lambda response: response.url.endswith("/parameter-edits") and response.request.method == "POST") as start:
        field.fill("2.20")
        field.fill("2.10")
    old = reply(start.value, 201)
    assert old["parameter_edit"]["value"] == 2.1
    wait_for_cad(page, old, args.data_dir)
    expect(panel.get_by_text("已接收 · 启动中", exact=True)).to_be_visible()
    assert_model(model, b["id"])
    assert_depth(section, 1.8)
    wait_for(page, "missing old status response", lambda: waits)
    with page.expect_response(lambda response: response.url.endswith("/correct-parameters") and response.request.method == "POST") as correct:
        field.fill("2.40")
    newest = reply(correct.value, 201)
    assert newest["input_revision"] == old["input_revision"] + 1 and newest["base_preview_id"] == b["id"]
    assert reply(api.get(f"/v1/attempts/{old['id']}"))["state"] == "superseded"
    latest_workspace = wait_for_cad(page, newest, args.data_dir)
    assert_model(model, b["id"])
    assert_model(nav, b["id"])
    assert_depth(section, 1.8)
    (latest_workspace / "release-cad").touch()
    attempt_path = f"/v1/attempts/{newest['id']}"
    complete = wait_for(page, "winning CAD did not publish", lambda: (
        record if (record := reply(api.get(attempt_path)))["state"] == "completed" else None))
    winner = complete["parameter_edit"]["result_preview_id"]
    assert winner and reply(api.get(root))["current_preview_id"] == winner
    assert_model(model, winner)
    assert_model(nav, winner)
    assert_model(history, b["id"])
    assert_depth(section, 2.4)
    expect(section.locator(".section-canvas")).to_have_attribute("data-observation-flipped", "true")
    expect(panel.get_by_text("已应用 2.40 mm", exact=True)).to_be_visible()
    assert page.evaluate("""id => JSON.parse(localStorage.getItem('marker-workbench/views-v1'))[id].pose""", draft_id) == pose
    initial_cut = next(body for preview, body in sections if preview == b["id"] and body["section_id"] == cut_id)
    winner_cut = next(body for preview, body in sections if preview == winner and body["section_id"] == cut_id)
    assert winner_cut == initial_cut and initial_cut["origin_mm"][1] == 18
    old_route, real_old_reply = waits[0]
    assert reply(real_old_reply)["state"] == "running"
    old_route.fulfill(response=real_old_reply)
    page.wait_for_timeout(300)
    assert_model(model, winner)
    assert_depth(section, 2.4)
    expect(model.get_by_label("测量读数")).to_have_count(0)
    circle_route, circle_reply = held_circle[0]
    assert reply(circle_reply)["result"]["identity"] == b["cad_identity"]
    circle_route.fulfill(response=circle_reply)
    page.unroute(old_circle_url, hold_circle)
    expect(model.get_by_label("测量读数")).to_have_count(0)

    winner_preview = reply(api.get(f"/v1/previews/{winner}"))
    measured_circle = cad.response_to(page, "measure_circle", circle)
    assert measured_circle["identity"] == winner_preview["cad_identity"]
    assert measured_circle["diameter_mm"] == 7
    expect(model.get_by_label("测量读数")).to_contain_text("Ø7.00 mm")

    exact = reply(api.post(f"/v1/previews/{winner}/cad-review", data=winner_cut))["result"]
    assert exact["identity"] == winner_preview["cad_identity"]
    expect(section.locator(".section-canvas")).to_have_attribute("data-section-digest", exact["brep"]["sha256"])
    wall, = (edge for edge in exact["edges"] if edge["geometry_type"] == "LINE"
             and all(abs(point[0] - 21.5) < 1e-7 and abs(point[1] - 18) < 1e-7
                     for point in (edge["start_mm"], edge["end_mm"])))
    assert abs(wall["length_mm"] - 2.4) < 1e-7
    page.get_by_role("tab", name=re.compile(r"^剖面 · 草稿")).click()
    cad.choose(page, "测量", "两点距离")
    for fraction in (0, 1):
        page.mouse.click(*measure.section_xy(page, exact, wall, fraction))
    expect(section.get_by_label("测量读数")).to_contain_text("距离 2.40 mm")
    page.get_by_role("tab", name=re.compile(r"^模型 · 参数草稿")).click()
    expect(model.get_by_label("测量读数")).to_contain_text("Ø7.00 mm")
    page.screenshot(path=str(args.output / "ue07-draft.png"))

    field.fill("6.10")
    expect(panel.get_by_role("alert")).to_contain_text("0.1–5.9 mm")
    page.wait_for_timeout(600)
    assert len(write_requests) == 2
    assert_model(model, winner)
    assert_depth(section, 2.4)

    with page.expect_response(lambda response: response.url.endswith("/parameter-edits") and response.request.method == "POST") as failed_start:
        field.fill("2.70")
    failed = reply(failed_start.value, 201)
    wait_for_cad(page, failed, args.data_dir)

    def kill(attempt):
        subprocess.run([str(args.docker), "kill", f"marker-agent-{attempt['id']}"], check=True, capture_output=True)

    kill(failed)
    replacement = wait_for(page, "supervisor did not resume the checkpoint", lambda: (
        record["current_attempt_id"] if (record := reply(api.get(root)))["current_attempt_id"] != failed["id"] else None))
    resumed = reply(api.get(f"/v1/attempts/{replacement}"))
    wait_for_cad(page, resumed, args.data_dir)
    kill(resumed)
    expect(panel.get_by_role("alert")).to_contain_text("CAD 重建失败，已保留上次成功版本", timeout=40_000)
    assert reply(api.get(root))["current_preview_id"] == winner
    assert_model(model, winner)
    assert_model(nav, winner)
    assert_model(history, b["id"])
    assert_depth(section, 2.4)
    assert reply(api.get(annotation_path)) == [annotation]

    candidate_frozen, candidate_item = freeze_slice(page, api, preview=winner_preview, index=2,
        prepare=lambda: panel.get_by_role("button", name="准备已应用版本切片").click())
    candidate_archives = archive_digests(api, candidate_item)
    candidate_slice = candidate_frozen["job"]["slice_id"]
    assert candidate_slice != slice_id and candidate_item["id"] != item["id"]
    assert candidate_item["binding"]["approval"]["model_stl_sha256"] != item["binding"]["approval"]["model_stl_sha256"]
    page.screenshot(path=str(args.output / "ue07-winner-queue.png"))
    slice_panel = page.get_by_role("region", name="切片结果", exact=True)
    slice_panel.get_by_role("button", name="打开来源模型").click()
    assert_model(cad.focused(page), winner)
    assert_model(history, b["id"])

    # The previously confirmed slice still opens the same plate bytes from the chat.
    chat.get_by_role("button", name="打开切片结果 1", exact=True).click()
    slice_panel = page.get_by_role("region", name="切片结果", exact=True)
    expect(slice_panel.get_by_role("button", name="切片结果已确认")).to_be_visible(timeout=25_000)
    slice_panel.get_by_role("button", name="盘 1", exact=True).click()
    expect(page.locator(f'.slice-view[data-slice-id="{slice_id}"]')).to_have_attribute(
        "data-gcode-sha256", frozen["confirm_with"]["plate_gcode_sha256"][0])
    assert reply(api.get(f"/v1/slices/{slice_id}")) == frozen
    assert reply(api.get(f"/v1/print-queue/{item['id']}")) == item
    assert archive_digests(api, item) == archived
    assert len(write_requests) == 3 and not errors, errors
    return {"case": "UE-07", "status": "passed", "session_id": session, "base_preview": b["id"],
            "winner_preview": winner, "old_attempt": old["id"], "winner_attempt": newest["id"],
            "failed_retry": resumed["id"], "before_mm": 1.8, "winner_mm": 2.4,
            "plane_request": winner_cut, "model_camera_preserved": True, "section_flip_preserved": True,
            "late_running_reply_released_after_success": True, "invalid_input_sent_no_request": True,
            "failed_worker_and_recovery_kept_last_success": True, "historical_model_kept_original_preview": True,
            "original_annotation_preserved": True,
            "late_old_measurement_discarded": True, "candidate_circle_mm": measured_circle["diameter_mm"],
            "candidate_section_distance_mm": wall["length_mm"], "candidate_cad_identity": exact["identity"],
            "candidate_section_brep_sha256": exact["brep"]["sha256"],
            "candidate_approval": candidate_item["binding"]["approval"], "candidate_slice_id": candidate_slice,
            "candidate_confirmation": candidate_frozen["confirmation"], "candidate_queue_id": candidate_item["id"],
            "candidate_archive_digests": candidate_archives,
            "frozen_slice_id": slice_id, "queue_id": item["id"], "frozen_archive_digests": archived}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:5174")
    parser.add_argument("--bin-dir", type=Path, default=ROOT / "target/debug")
    parser.add_argument("--data-dir", type=Path, required=True, help="Isolated data directory of the running API")
    parser.add_argument("--docker", type=Path, default=Path("/usr/bin/docker"))
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        context = browser.new_context(base_url=args.url, viewport={"width": 1620, "height": 940})
        context.add_init_script(r"""{
            const fetch = window.fetch.bind(window);
            window.fetch = (url, init) => (/\/v1\/attempts\/[^/]+$/.test(String(url)) ||
                (/\/cad-review$/.test(String(url)) && init?.body?.includes('"operation":"measure_circle"')))
                ? fetch(url, {...init, signal: undefined}) : fetch(url, init);
        }""")
        page = context.new_page()
        try:
            result = scenario(page, args)
            result["chromium"] = browser.version
            (args.output / "ue07.json").write_text(json.dumps(result, indent=2) + "\n")
        except Exception:
            page.screenshot(path=str(args.output / "ue07-failure.png"))
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main()

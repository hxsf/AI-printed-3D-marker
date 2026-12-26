#!/usr/bin/env python3
"""Shared geometry archive, slicing and review helpers for browser checks."""

from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import subprocess
import time

from playwright.sync_api import expect


ROOT = Path(__file__).resolve().parents[2]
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


def assert_model(pane, preview):
    expect(pane.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=20_000)
    expect(pane.locator(".model-canvas")).to_have_attribute("data-preview-id", preview)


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

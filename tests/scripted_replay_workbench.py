#!/usr/bin/env python3
"""Drive the isolated production workbench through local scripted CAD dialogue."""

import argparse
from importlib import import_module
import json
import math
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from playwright.sync_api import expect, sync_playwright

from cad_snapshot_contract import bundle
from single_host_deployment import (
    Deployment, agent_mounts, context_status, record_web_crypto, result, secure_model, wait_for,
)

m2 = import_module("check-m2-workbench")
supp = import_module("check-preview-supplements")
button = m2.button
REPLY = "收到。我会先核对原模型和标注，再按指定孔深构建候选。"
INSPECTED = "已读取原模型的冻结清单，后续构建会核对同一份归档。"
RESUMED = "已从 API 检查点继续，保留此前完成的工具结果。"
SECTION = "Y = 18 mm · 本地回放精确剖面"
FOLLOW_UP = "我先补充一条评审记录，保留其他孔位。"


def gate(deploy, get_attempt, attempt):
    path = Path(attempt["workspace_path"])
    assert path.is_relative_to(deploy.data.resolve())

    def reached():
        latest = get_attempt(attempt["id"])
        assert latest["state"] == "running", latest
        record = path / "cad-gate.json"
        return json.loads(record.read_text()) if record.exists() else None

    point = wait_for(f"CAD worker did not reach STEP export for {attempt['id']}", reached, timeout=100)
    assert point["phase"] == "step_exported" and not (path / "release-cad").exists()
    return path


def reject(response):
    body = result(response, 409)
    assert body["error"]["code"] == "stale_attempt", body
    return {"status": response.status, "code": body["error"]["code"]}


def scenario(page, deploy, output, *, smoke_only=False):
    api = page.request
    sid = result(api.get("/workbench-sessions.json"))["sessions"][0]["id"]
    root = f"/v1/sessions/{sid}"

    def state():
        return result(api.get(root))

    def session_events():
        return result(api.get(root + "/events"))

    def events(attempt):
        return [event for event in session_events() if event["attempt_id"] == attempt["id"]]

    def get_attempt(attempt_id):
        return result(api.get(f"/v1/attempts/{attempt_id}"))

    original = state()
    assert original["scripted_replay"] is True
    base = next(item for item in result(api.get(root + "/previews")) if item.get("sample_recess_wall"))
    assert base["cad_identity"]["version"] == "b-counterbore"
    page.goto(f"/?session={sid}")
    assert context_status(page) == {"isSecureContext": True, "crypto_subtle": True}
    b_tab = page.get_by_role("tab", name=f"模型 · 风扇座 · {m2.review.B}", exact=True)
    if not b_tab.count():
        button(page, f"打开预览 {m2.review.B}").click()
    m2.cad.focus_model(page, m2.review.B)
    m2.choose(page, "标注", "面")
    m2.click_counterbore_wall(page)
    annotation_text = "B 版沉孔壁 · Rust 对话回放验收"
    annotation = m2.review.annotate(page, annotation_text)
    assert annotation["reference"] == {"preview_id": base["id"], "kind": "face", "entity_id": base["sample_recess_wall"]}
    composer = page.get_by_role("textbox", name="对话草稿")
    composer.fill("加深标注的沉孔，保留其他孔位。")
    original_message = m2.request_from_click(page, "/messages", lambda: button(page, "发送消息").click())
    turn = page.get_by_role("article", name="已发送消息").filter(has_text=annotation_text)
    turn.get_by_text("样件演示 · 修改孔深", exact=True).click()
    depth = turn.get_by_role("spinbutton", name="孔深（mm）")
    reports = turn.locator(".sample-edit-attempt")

    def submit(value, corrected=False):
        depth.fill(str(value))
        label = "提交纠偏" if corrected else "构建候选"
        endpoint = "/correct-sample-recess" if corrected else "/sample-recess-edits"
        return m2.request_from_click(page, endpoint, lambda: button(turn, label).click())

    def archived(attempt, value, screenshot=None):
        label = f"候选 · 孔深 {value} mm"
        open_model = button(turn, f"打开预览 {label}")
        expect(open_model).to_contain_text("当前候选", timeout=100_000)
        preview = result(api.get(f"/v1/previews/{state()['current_preview_id']}"))
        assert preview["attempt_id"] == attempt["id"] and preview["base_preview_id"] == base["id"]
        assert preview["parameters"]["edited_recess_depth_mm"] == value and preview["source_commit_id"]
        model = supp.verify_model_assets(api, preview)
        open_model.click()
        secure_model(page, page.locator(f"#viewer-model-{preview['id']}"), preview["id"], model["model.glb"])
        supplement = turn.locator(f'.preview-materials[data-preview-id="{preview["id"]}"]')
        button(supplement, SECTION).click(timeout=100_000)
        material, = [event for event in events(attempt) if event["kind"] == "supplement"]
        assert material["preview_id"] == preview["id"]
        section = json.loads(supp.asset(api, material, "application/json"))
        supp.check_section(page, preview, section)
        digests = material["payload"]["material"]["asset"]
        page.wait_for_function("hash => window.archiveDigests.includes(hash)", arg=digests["sha256"])
        geometry = section["result"]
        assert geometry["status"] == "intersected" and geometry["identity"] == preview["cad_identity"]
        assert geometry["plane"]["origin"] == [0, 18, 0] and geometry["plane"]["normal"] == [0, -1, 0]
        wall, = (edge for edge in geometry["edges"] if edge["geometry_type"] == "LINE"
                 and all(math.isclose(x, 21.5, abs_tol=1e-7) and math.isclose(y, 18, abs_tol=1e-7)
                         for x, y, _ in (edge["start_mm"], edge["end_mm"])))
        assert math.isclose(wall["length_mm"], value, abs_tol=1e-7)
        if screenshot:
            page.screenshot(path=output / screenshot, animations="disabled")
        wait_for("Completed Agent did not exit", lambda: deploy.inspect_agent(attempt["id"]) is None)
        return preview, {"preview_id": preview["id"], "source_commit_id": preview["source_commit_id"],
                         "model_glb_sha256": model["model.glb"], "section_json_sha256": digests["sha256"],
                         "section_brep_sha256": geometry["brep"]["sha256"], "exact_depth_mm": wall["length_mm"]}

    began_at = time.monotonic()
    first = submit(2.1)
    if smoke_only:
        receipt = first["acceptance_event"]
        assert receipt["kind"] == "attempt_started" and receipt["attempt_id"] == first["id"]
        row = reports.locator(f'[data-acceptance-event-id="{receipt["id"]}"]')
        expect(row.get_by_text("已接收 · 启动中", exact=True)).to_be_visible(timeout=2500)
        expect(reports.first.get_by_text("本地脚本回放 · 未接入真实 LLM", exact=True)).to_be_visible()
    expect(reports.first.get_by_text(REPLY, exact=True)).to_be_visible(timeout=100_000)
    reply_seconds = round(time.monotonic() - began_at, 2)
    expect(reports.first.get_by_text(INSPECTED, exact=True)).to_be_visible()
    expect(reports.first.get_by_text("已解析原模型的 CAD 孔壁", exact=False)).to_be_visible()
    first_path = gate(deploy, get_attempt, first)
    assert state()["current_preview_id"] == original["current_preview_id"]
    assert [event["kind"] for event in events(first)] == ["attempt_started", "checkpoint", "checkpoint",
                                                        "checkpoint", "progress"]
    saved = get_attempt(first["id"])["checkpoint"]
    assert saved["schema"] == "scripted-cad-dialogue/v1" and saved["completed"]["step"] == "resolved"
    assert saved["completed"]["manifest_sha256"] == base["snapshot"]["manifest_sha256"]
    native = saved["completed"]["cad_reference"]
    resolved = result(api.post(f"/v1/previews/{base['id']}/resolve", data=annotation["reference"]))
    assert native == resolved["cad_reference"] and native["element_id"] == base["sample_recess_wall"].split("/")[-1]
    if smoke_only:
        (first_path / "release-cad").touch()
        _, archive = archived(first, 2.1, "replay-section.png")
        return {"receipt_event": first["acceptance_event"]["id"],
                "stages_before_archive": [event["payload"].get("stage") for event in events(first)
                                          if event["kind"] == "checkpoint"],
                "first_reply_seconds": reply_seconds, "archive": archive}
    reports.first.get_by_text("已解析原模型的 CAD 孔壁", exact=False).scroll_into_view_if_needed()
    page.screenshot(path=output / "before-candidate.png", animations="disabled")
    composer.fill(FOLLOW_UP)
    follow_up = m2.request_from_click(page, "/messages", lambda: button(page, "发送消息").click())
    expect(page.get_by_role("article", name="已发送消息").filter(has_text=FOLLOW_UP)).to_be_visible()
    assert [message["id"] for message in result(api.get(root + "/messages"))][-2:] == [original_message["id"], follow_up["id"]]
    assert state()["current_attempt_id"] == first["id"] and state()["input_revision"] == first["input_revision"]

    mounts = agent_mounts(deploy, first)
    runtime = deploy.inspect_agent(first["id"])
    docker = ["docker", "--host", f"unix://{deploy.socket}"]
    image_id = subprocess.check_output([*docker, "image", "inspect", "--format", "{{.Id}}",
                                        deploy.env["MARKER_AGENT_IMAGE"]], text=True, timeout=15).strip()
    assert runtime["Image"] == image_id
    subprocess.run([*docker, "kill", "--signal", signal.SIGKILL.name, runtime["Id"]],
                   check=True, capture_output=True, timeout=35)

    def active_replacement():
        current = state()["current_attempt_id"]
        return get_attempt(current) if current and current != first["id"] else None

    resumed = wait_for("API did not resume a killed Agent", active_replacement, timeout=100)
    assert resumed["input_revision"] == first["input_revision"] + 1
    assert resumed["checkpoint"] == saved and resumed["workspace_path"] != str(first_path)
    assert events(resumed)[0]["kind"] == "attempt_resumed"
    assert events(resumed)[0]["payload"]["previous_attempt_id"] == first["id"]
    expect(reports.get_by_text(RESUMED, exact=True)).to_be_visible(timeout=100_000)
    resumed_path = gate(deploy, get_attempt, resumed)
    assert not any(event["payload"].get("stage") == "scripted_tool" for event in events(resumed))
    (resumed_path / "release-cad").touch()
    earlier_preview, earlier = archived(resumed, 2.1)

    obsolete = submit(2.3)
    gate(deploy, get_attempt, obsolete)
    corrected = submit(2.6, corrected=True)
    assert corrected["input_revision"] == obsolete["input_revision"] + 1 and corrected["checkpoint"] is None
    assert events(corrected)[0]["kind"] == "attempt_corrected"
    assert events(corrected)[0]["payload"]["previous_attempt_id"] == obsolete["id"]
    corrected_path = gate(deploy, get_attempt, corrected)
    assert state()["current_preview_id"] == earlier_preview["id"]
    attempt_path = f"/v1/attempts/{obsolete['id']}"
    late = {"input_revision": obsolete["input_revision"]}
    stale_event = reject(api.post(attempt_path + "/events", data={
        **late, "stage": "scripted_reply", "message": "已失效的尝试不应写入新的回复。",
    }))
    stale_snapshot = reject(api.post(attempt_path + "/previews", data={**late, "snapshot": bundle("v2"), "complete": True}))
    (corrected_path / "release-cad").touch()
    final_preview, final = archived(corrected, 2.6, "corrected-candidate-section.png")
    assert get_attempt(obsolete["id"])["state"] == get_attempt(first["id"])["state"] == "superseded"
    candidates = result(api.get(root + "/previews"))
    assert not {first["id"], obsolete["id"]}.intersection(item["attempt_id"] for item in candidates)
    assert earlier_preview == result(api.get(f"/v1/previews/{earlier_preview['id']}"))
    assert result(api.get("/v1/print-queue"))["items"] == result(api.get("/v1/releases"))["items"] == []
    page.reload()
    expect(button(turn, "打开预览 候选 · 孔深 2.6 mm")).to_contain_text("当前候选")
    expect(button(turn, "打开预览 候选 · 孔深 2.1 mm")).to_contain_text("历史候选")
    expect(turn.locator(f'.preview-materials[data-preview-id="{final_preview["id"]}"]').get_by_role("button", name=SECTION)).to_be_visible()
    return {
        "status": "passed", "execution": "local scripted replay", "real_llm": False,
        "secure_context": context_status(page), "mounted_agent": mounts, "first_reply_seconds_after_submit": reply_seconds,
        "before_first_candidate": {"reply": REPLY, "base_read": INSPECTED, "cad_checkpoint": saved,
                                   "native_face": native["element_id"], "attempt_id": first["id"]},
        "additional_message_during_build": {"id": follow_up["id"], "content": FOLLOW_UP, "interpreted_by_script": False},
        "stopped_agent": {"attempt_id": first["id"], "replacement_attempt_id": resumed["id"], "signal": "SIGKILL",
                          "saved_step_reused": True, "inspect_or_resolve_repeated": False, "result": earlier},
        "correction": {"from_mm": 2.3, "to_mm": 2.6, "superseded_attempt_id": obsolete["id"],
                       "new_attempt_id": corrected["id"], "late_reply": stale_event, "late_snapshot": stale_snapshot,
                       "result": final},
        "historical_preview_unchanged": True, "release_and_print_queue_empty": True,
        "attempt_events": {attempt["id"]: [{"id": e["id"], "kind": e["kind"], "stage": e["payload"].get("stage")}
                                          for e in events(attempt)] for attempt in (first, resumed, obsolete, corrected)},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch-parent", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="marker-replay-", dir=args.scratch_parent) as scratch:
        deploy = Deployment(Path(scratch) / "data", args.output)
        deploy.env["MARKER_SCRIPTED_REPLAY"] = "1"
        try:
            url = deploy.start("scripted-production")
            deploy.seed(url)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=args.chromium, args=[
                    "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
                ])
                context = browser.new_context(base_url=url, viewport={"width": 1540, "height": 960})
                record_web_crypto(context)
                page = context.new_page()
                page.set_default_timeout(25_000)
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                try:
                    report = scenario(page, deploy, args.output)
                    assert not errors, errors
                except Exception:
                    page.screenshot(path=args.output / "browser-failure.png", animations="disabled")
                    raise
                report["browser"] = browser.version
                (args.output / "scripted-replay.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        finally:
            deploy.stop()


if __name__ == "__main__":
    main()

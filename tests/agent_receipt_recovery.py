#!/usr/bin/env python3
"""Verify the workbench receipt and replay's post-archive interruption boundary."""

import argparse
import json
import math
from pathlib import Path
import subprocess
import tempfile
import time

from playwright.sync_api import expect, sync_playwright

from cad_snapshot_contract import bundle
from scripted_replay_workbench import REPLY, RESUMED, SECTION, button, gate, m2, reject, supp
from single_host_deployment import Deployment, record_web_crypto, result, secure_model, wait_for


SECTION_GATE = '''
import json
import os
from pathlib import Path
import sys
import time
from uuid import UUID

parent = Path(os.environ["MARKER_TEST_SECTION_GATE"])
section = next((arg.split("=", 1)[1] for arg in sys.argv if arg.startswith("--section-id=")), "")
if section and (parent / "arm").is_file():
    try:
        UUID(section)
        (parent / "arm").rename(parent / "consumed")
    except (ValueError, FileNotFoundError):
        pass
    else:
        pending = parent / "entered.tmp"
        pending.write_text(json.dumps({"id": section, "pid": os.getpid()}))
        pending.replace(parent / "entered.json")
        deadline = time.monotonic() + 75
        while not (parent / "release").exists():
            if time.monotonic() > deadline:
                raise RuntimeError("section acceptance gate timed out")
            time.sleep(0.04)
os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
'''


def deferred_section(deploy):
    scratch = deploy.data.parent
    wrapper = scratch / "cad-python-test"
    wrapper.write_text(f'#!{deploy.env["MARKER_CAD_PYTHON"]}\n' + SECTION_GATE)
    wrapper.chmod(0o700)
    path = scratch / "section-gate"
    path.mkdir()
    deploy.env.update(MARKER_CAD_PYTHON=str(wrapper), MARKER_TEST_SECTION_GATE=str(path))
    return path


def scenario(page, deploy, output, section_gate):
    api = page.request
    sid = result(api.get("/workbench-sessions.json"))["sessions"][0]["id"]
    root = f"/v1/sessions/{sid}"
    start = root + "/sample-recess-edits"

    def state():
        return result(api.get(root))

    def attempt(aid):
        return result(api.get(f"/v1/attempts/{aid}"))

    def events():
        return result(api.get(root + "/events"))

    def materials(preview_id):
        return [row for row in events() if row["kind"] == "supplement" and row["preview_id"] == preview_id]

    def candidate(known):
        return result(api.get(f"/v1/previews/{known}"))

    base = next(item for item in result(api.get(root + "/previews")) if item.get("sample_recess_wall"))
    original = state()
    page.goto(f"/?session={sid}")
    button(page, f"打开预览 {m2.review.B}").click()
    m2.cad.focus_model(page, m2.review.B)
    m2.choose(page, "标注", "面")
    m2.click_counterbore_wall(page)
    note = "原沉孔壁 · 接收与补充验收"
    annotation = m2.review.annotate(page, note)
    assert annotation["reference"]["entity_id"] == base["sample_recess_wall"]
    composer = page.get_by_role("textbox", name="对话草稿")
    composer.fill("加深这个沉孔，并保留其它孔位。")
    sent = m2.request_from_click(page, "/messages", lambda: button(page, "发送消息").click())
    turn = page.get_by_role("article", name="已发送消息").filter(has_text=note)
    turn.get_by_text("样件演示 · 修改孔深", exact=True).click()
    depth = turn.get_by_role("spinbutton", name="孔深（mm）")
    reports = turn.locator(".sample-edit-attempt")

    def submit(value, active=None):
        depth.fill(str(value))
        suffix = f"/v1/attempts/{active['id']}/correct-sample-recess" if active else start
        return m2.request_from_click(page, suffix, lambda: button(turn, "提交纠偏" if active else "构建候选").click())

    def accepted(receipt):
        event = receipt["acceptance_event"]
        assert (event["kind"], event["attempt_id"], event["payload"]["input_revision"]) in (
            ("attempt_started", receipt["id"], receipt["input_revision"]),
            ("attempt_corrected", receipt["id"], receipt["input_revision"]),
        )
        row = turn.locator(f'[data-acceptance-event-id="{event["id"]}"]')
        expect(row).to_have_count(1)
        expect(row.get_by_text("已接收 · 启动中", exact=True)).to_be_visible(timeout=2500)
        return row

    def invalid_depth(route):
        body = route.request.post_data_json
        route.continue_(post_data=json.dumps({**body, "depth_mm": 1.8}))

    page.route(f"**{start}", invalid_depth, times=1)
    depth.fill("2.1")
    with page.expect_response(lambda r: r.url.endswith(start) and r.request.method == "POST") as rejected:
        button(turn, "构建候选").click()
    assert result(rejected.value, 422)["error"]["code"] == "bad_input"
    expect(turn.get_by_role("alert")).to_be_visible()
    expect(reports).to_have_count(0)
    assert state() == original

    frozen = original

    def session_reads(route):
        if frozen is None:
            route.fallback()
        else:
            route.fulfill(json=frozen)

    def event_reads(route):
        if frozen is None:
            route.fallback()
        else:
            route.fulfill(json=[])

    page.route(f"**{root}", session_reads)
    page.route(f"**{root}/events?after=*", event_reads)
    began = time.monotonic()
    first = submit(2.1)
    confirmed = time.monotonic()
    row = accepted(first)
    expect(row.locator("..").get_by_text("本地脚本回放 · 未接入真实 LLM", exact=True)).to_be_visible()
    acceptance_seconds = round(time.monotonic() - began, 3)
    receipt_to_dom = round(time.monotonic() - confirmed, 3)
    expect(reports).to_have_count(1)
    expect(turn.get_by_text(REPLY, exact=True)).to_have_count(0)
    row.scroll_into_view_if_needed()
    page.screenshot(path=output / "immediate-receipt.png", animations="disabled")
    assert first["sample_recess_edit"]["message_id"] == sent["id"]
    frozen = None
    page.reload()
    accepted(first)
    assert [r for r in events() if r["id"] == first["acceptance_event"]["id"]] == [first["acceptance_event"]]
    expect(turn.get_by_text(REPLY, exact=True)).to_be_visible(timeout=95_000)
    agent_reply_seconds = round(time.monotonic() - began, 3)
    composer.fill("补充一条评审记录，保留其他孔位。")
    followup = m2.request_from_click(page, "/messages", lambda: button(page, "发送消息").click())
    assert state()["current_attempt_id"] == first["id"] and followup["id"] != sent["id"]

    def hold_after_archive(active, value):
        workspace = gate(deploy, attempt, active)
        for name in ("release", "entered.json", "consumed"):
            (section_gate / name).unlink(missing_ok=True)
        (section_gate / "arm").touch()
        (workspace / "release-cad").touch()
        entered_file = section_gate / "entered.json"
        entered = wait_for("No real CAD worker reached the promised section",
                           lambda: json.loads(entered_file.read_text()) if entered_file.exists() else None)
        saved = attempt(active["id"])["checkpoint"]
        preview_id = entered["id"]
        assert saved["completed"] == {"step": "archived", "preview_id": preview_id}
        assert state()["current_preview_id"] == preview_id and state()["state"] == "running"
        preview = candidate(preview_id)
        assert preview["attempt_id"] == active["id"] and preview["parameters"]["edited_recess_depth_mm"] == value
        card = button(turn, f"打开预览 候选 · 孔深 {value} mm")
        expect(card).to_contain_text("当前候选")
        expect(turn.get_by_text("已归档 · 补充剖面中", exact=True)).to_be_visible()
        assert not materials(preview_id)
        return preview, saved

    def section_request(active, preview, *, submission=None):
        return api.post(f"/v1/attempts/{active['id']}/previews/{preview}/supplements", data={
            "input_revision": active["input_revision"], "submission_id": submission or preview,
            "material": {"kind": "section", "title": SECTION, "origin_mm": [0, 18, 0], "normal": [0, -1, 0]},
        })

    def section_in_browser(preview, active, value):
        group = turn.locator(f'.preview-materials[data-preview-id="{preview["id"]}"]')
        button(group, SECTION).click(timeout=90_000)
        material, = materials(preview["id"])
        assert material["attempt_id"] == active["id"]
        assert material["payload"]["material"]["id"] == preview["id"]
        drawing = json.loads(supp.asset(api, material, "application/json"))
        supp.check_section(page, preview, drawing)
        geometry = drawing["result"]
        assert geometry["identity"] == preview["cad_identity"]
        wall, = (edge for edge in geometry["edges"] if edge["geometry_type"] == "LINE"
                 and all(math.isclose(x, 21.5, abs_tol=1e-7) and math.isclose(y, 18, abs_tol=1e-7)
                         for x, y, _ in (edge["start_mm"], edge["end_mm"])))
        assert math.isclose(wall["length_mm"], value, abs_tol=1e-7)
        sha256 = material["payload"]["material"]["asset"]["sha256"]
        page.wait_for_function("hash => window.archiveDigests.includes(hash)", arg=sha256)
        assert attempt(active["id"])["state"] == "completed"
        wait_for("Agent container did not exit", lambda: deploy.inspect_agent(active["id"]) is None)
        return {"event": material, "depth_mm": wall["length_mm"], "brep_sha256": geometry["brep"]["sha256"]}

    archived, checkpoint = hold_after_archive(first, 2.1)
    frozen_bytes = supp.verify_model_assets(api, archived)
    button(turn, "打开预览 候选 · 孔深 2.1 mm").click()
    secure_model(page, page.locator(f'#viewer-model-{archived["id"]}'), archived["id"], frozen_bytes["model.glb"])
    assert not materials(archived["id"])
    page.screenshot(path=output / "preview-before-section.png", animations="disabled")
    runtime = deploy.inspect_agent(first["id"])
    assert runtime["State"]["Running"]
    subprocess.run(["docker", "--host", f"unix://{deploy.socket}", "kill", "--signal", "SIGKILL", runtime["Id"]],
                   check=True, capture_output=True, timeout=35)

    def replacement():
        current = state()["current_attempt_id"]
        return attempt(current) if current and current != first["id"] else None

    resumed = wait_for("API did not resume the interrupted post-archive Agent", replacement)
    assert resumed["checkpoint"] == checkpoint and resumed["input_revision"] == first["input_revision"] + 1
    assert resumed["sample_recess_edit"]["archived_preview_id"] == archived["id"]
    assert state()["current_preview_id"] == archived["id"] and not materials(archived["id"])
    old_material = reject(section_request(first, archived["id"]))
    wrong_preview = section_request(resumed, base["id"])
    assert result(wrong_preview, 422)["error"]["code"] == "invalid_reference"
    (section_gate / "release").touch()
    expect(turn.get_by_text(RESUMED, exact=True)).to_be_visible(timeout=95_000)
    recovered = section_in_browser(archived, resumed, 2.1)
    replayed = result(section_request(resumed, archived["id"]))
    assert replayed == recovered["event"] and materials(archived["id"]) == [replayed]
    assert candidate(archived["id"]) == archived and supp.verify_model_assets(api, archived) == frozen_bytes
    assert not any(row["kind"] == "preview" for row in events() if row["attempt_id"] == resumed["id"])
    page.screenshot(path=output / "recovered-section.png", animations="disabled")

    obsolete = submit(2.3)
    obsolete_preview, _ = hold_after_archive(obsolete, 2.3)
    frozen = state()
    middle = submit(2.4, obsolete)
    accepted(middle)
    assert middle["acceptance_event"]["payload"]["previous_attempt_id"] == obsolete["id"]
    final = submit(2.6, middle)
    accepted(final)
    assert final["checkpoint"] is None and final["input_revision"] == middle["input_revision"] + 1
    assert final["acceptance_event"]["payload"]["previous_attempt_id"] == middle["id"]
    expect(turn.get_by_role("status").filter(has_text="2.6 mm")).to_have_count(1)
    assert not materials(obsolete_preview["id"])
    obsolete_material = reject(section_request(obsolete, obsolete_preview["id"]))
    access = f"/v1/attempts/{obsolete['id']}"
    late_reply = reject(api.post(access + "/events", data={"input_revision": obsolete["input_revision"],
                                                          "message": "旧执行晚到回复。", "stage": "scripted_reply"}))
    late_bytes = reject(api.post(access + "/previews", data={"input_revision": obsolete["input_revision"],
                                                            "complete": False, "snapshot": bundle("v2")}))
    (section_gate / "release").touch()
    frozen = None
    page.reload()
    expect(turn.locator(f'[data-acceptance-event-id="{final["acceptance_event"]["id"]}"]')).to_have_count(1)
    final_path = gate(deploy, attempt, final)
    (final_path / "release-cad").touch()
    expect(button(turn, "打开预览 候选 · 孔深 2.6 mm")).to_contain_text("当前候选", timeout=90_000)
    latest = candidate(state()["current_preview_id"])
    assert latest["attempt_id"] == final["id"]
    corrected = section_in_browser(latest, final, 2.6)
    assert not materials(obsolete_preview["id"]) and candidate(obsolete_preview["id"]) == obsolete_preview
    assert materials(archived["id"]) == [replayed] and candidate(archived["id"]) == archived
    assert result(api.get("/v1/print-queue"))["items"] == result(api.get("/v1/releases"))["items"] == []
    return {
        "status": "passed", "real_llm": False, "rejected_request": 422,
        "receipt_seconds_after_submit": acceptance_seconds, "receipt_seconds_after_post": receipt_to_dom,
        "agent_first_reply_seconds_after_submit": agent_reply_seconds, "receipt_event": first["acceptance_event"],
        "refresh_reused_event": True, "review_msg_while_running": followup["id"],
        "saved_checkpoint": checkpoint, "original_attempt_id": first["id"], "resumed_attempt_id": resumed["id"],
        "recovered": recovered, "frozen_assets": frozen_bytes, "idempotent_retry": 200,
        "wrong_preview": 422, "stopped_agent_late_material": old_material,
        "correction": {"superseded_preview": obsolete_preview["id"],
                       "revisions": [item["acceptance_event"] for item in (obsolete, middle, final)],
                       "late_material": obsolete_material, "late_reply": late_reply, "late_snapshot": late_bytes,
                       "final": corrected},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch-parent", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="marker-receipt-", dir=args.scratch_parent) as scratch:
        deploy = Deployment(Path(scratch) / "data", args.output)
        deploy.env["MARKER_SCRIPTED_REPLAY"] = "1"
        section_gate = deferred_section(deploy)
        try:
            url = deploy.start("production")
            deploy.seed(url)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=args.chromium, args=[
                    "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
                ])
                context = browser.new_context(base_url=url, viewport={"width": 1540, "height": 960})
                record_web_crypto(context)
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                try:
                    report = scenario(page, deploy, args.output, section_gate)
                    assert not errors, errors
                except Exception:
                    page.screenshot(path=args.output / "browser-failure.png", animations="disabled")
                    raise
                report["browser"] = browser.version
                (args.output / "receipt-recovery.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        finally:
            deploy.stop()


if __name__ == "__main__":
    main()

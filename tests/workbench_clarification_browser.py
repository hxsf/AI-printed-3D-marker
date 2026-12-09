#!/usr/bin/env python3
"""Answer a local B-sample clarification through the ordinary workbench."""

import argparse
import json
import math
from pathlib import Path
import shutil
import sys
import tempfile
import time

from playwright.sync_api import expect, sync_playwright

from scripted_replay_workbench import SECTION, button, gate, m2, supp
from single_host_deployment import Deployment, record_web_crypto, result, secure_model, wait_for
from workbench_dialogue_layout_browser import send


class QuestionCleanup:
    """Hold the first Agent removal in the isolated deployment, then run real Docker."""

    def __init__(self, deployment, scratch):
        docker = shutil.which("docker")
        assert docker
        self.reached = scratch / "cleanup-reached"
        self.release = scratch / "cleanup-release"
        wrapper = scratch / "docker"
        wrapper.write_text(f"""#!{sys.executable}
import os
from pathlib import Path
import re
import sys
import time

args = sys.argv[1:]
reached = Path({str(self.reached)!r})
release = Path({str(self.release)!r})
if (len(args) == 5 and args[2:4] == ['rm', '--force']
    and re.fullmatch(r'marker-agent-[0-9a-f-]{{36}}', args[4]) and not reached.exists()):
    reached.write_text(args[4])
    deadline = time.monotonic() + 24
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.04)
os.execv({docker!r}, [{docker!r}, *args])
""")
        wrapper.chmod(0o700)
        deployment.env["PATH"] = f'{scratch}:{deployment.env["PATH"]}'


def post_to(page, path, action):
    with page.expect_response(lambda response: response.url.endswith(path) and response.request.method == "POST") as received:
        action()
    return received.value


def scenario(page, deployment, output, cleanup=None, *, release_cad=False):
    api = page.request
    sid = result(api.get("/workbench-sessions.json"))["sessions"][0]["id"]
    root = f"/v1/sessions/{sid}"
    message_path, submit_path = root + "/messages", root + "/sample-recess-edits"
    posts = []
    page.on("request", lambda request: posts.append(request.url) if request.method == "POST" and
            request.url.endswith((message_path, submit_path)) else None)
    originals = result(api.get(root + "/previews"))
    base = next(preview for preview in originals if preview.get("sample_recess_wall"))
    wall = {"preview_id": base["id"], "kind": "face", "entity_id": base["sample_recess_wall"]}
    page.goto(f"/?session={sid}")
    chat = page.get_by_role("region", name="对话", exact=True)
    heading = chat.get_by_role("group", name="对话操作详情")
    button(heading, "简洁").click()
    if not page.locator(f'#tab-model-{base["id"]}').count():
        button(chat, f"打开预览 {m2.review.B}").click()
    m2.cad.focus_model(page, m2.review.B)
    m2.choose(page, "标注", "面")
    m2.click_counterbore_wall(page)
    annotation = m2.review.annotate(page, "B 样件沉孔孔壁")
    assert annotation["reference"] == wall

    prompt = "请把孔加深"
    original = send(page, prompt)
    turn = chat.get_by_role("article", name="已发送消息").filter(has_text=prompt)
    turn.get_by_text("样件演示 · 修改孔深", exact=True).click()
    started_at = time.monotonic()
    asking = m2.request_from_click(page, "/sample-recess-edits", lambda: button(turn, "构建候选").click())
    receipt_id = asking["acceptance_event"]["id"]
    expect(turn.locator(f'[data-acceptance-event-id="{receipt_id}"]')).to_be_visible(timeout=2500)
    receipt_ms = round(1000 * (time.monotonic() - started_at))

    reply = turn.locator(".conversation-reply").filter(has_text="已标注孔壁的目标孔深是多少？")
    expect(reply).to_be_visible(timeout=30_000)
    expect(reply).to_be_in_viewport()
    expect(turn.get_by_text("等待补答", exact=True)).to_be_visible()
    expect(turn.locator(".operation-log > ul")).to_be_hidden()
    assert not reply.evaluate("node => node.closest('.operation-log')")
    questioned = result(api.get(f'/v1/attempts/{asking["id"]}'))
    assert questioned["state"] == "awaiting_input"
    assert questioned["sample_recess_edit"]["clarification"]["need"] == "depth"
    assert reply.inner_text() == questioned["sample_recess_edit"]["clarification"]["message"]
    assert questioned["sample_recess_edit"].get("archived_preview_id") is None
    assert result(api.get(root + "/previews")) == originals
    assert result(api.get(root))["current_preview_id"] == base["id"]
    assert not (Path(asking["workspace_path"]) / "cad-gate.json").exists()
    page.screenshot(path=output / "question-brief.png", animations="disabled")

    if cleanup:
        stopped = wait_for("question Agent did not enter cleanup",
                           lambda: cleanup.reached.read_text() if cleanup.reached.is_file() else None, timeout=10)
        assert stopped == f'marker-agent-{asking["id"]}'
        assert deployment.inspect_agent(asking["id"])["State"]["Status"] == "exited"
    else:
        # The question and its original attachment must survive a clean read of API state.
        page.reload()
        expect(reply).to_be_visible()
        expect(button(heading, "简洁")).to_have_attribute("aria-pressed", "true")
        expect(button(turn, "构建候选")).to_be_disabled()
    draft = chat.get_by_role("textbox", name="对话草稿")
    button(turn, "补答").click(timeout=3500)
    expect(draft).to_be_focused()
    attached = chat.locator('[aria-label="标注附件"]')
    expect(button(attached, annotation["text"])).to_have_count(1)
    expect(attached.get_by_role("checkbox")).to_be_checked()
    draft.fill("2.60 mm")
    if not cleanup:
        button(attached, f'移除草稿附件 {annotation["text"]}').click()
        expect(attached).to_have_count(0)
        expect(draft).to_have_value("2.60 mm")
        button(turn, "补答").click()
        expect(attached.get_by_role("checkbox")).to_be_checked()
        page.screenshot(path=output / "answer-target.png", animations="disabled")
    answer = m2.request_from_click(page, "/messages", lambda: button(chat, "发送消息").click())
    assert answer["id"] > original["id"] and answer["attachments"] == original["attachments"]
    row = chat.locator(f'#user-message-{sid}-{answer["id"]}')
    submit = button(row, "提交补答")
    if cleanup:
        events_before = result(api.get(root + "/events"))
        blocked = post_to(page, submit_path, submit.click)
        assert result(blocked, 409)["error"]["code"] == "agent_busy"
        assert blocked.request.post_data_json == {"expected_input_revision": asking["input_revision"],
                                                  "message_id": answer["id"], "attachment_id": answer["attachments"][0]["id"],
                                                  "depth_mm": None}
        expect(row.get_by_role("alert")).to_have_text('补答已保存。Agent 正忙，稍后再点「提交补答」。')
        expect(submit).to_be_enabled()
        expect(button(row, annotation["text"])).to_be_visible()
        current = result(api.get(root))
        assert current["input_revision"] == asking["input_revision"] and current["current_attempt_id"] == asking["id"]
        assert result(api.get(root + "/events")) == events_before
        assert result(api.get(message_path)) == [original, answer]
        assert result(api.get(root + "/previews")) == originals
        page.screenshot(path=output / "answer-busy.png", animations="disabled")
        cleanup.release.touch()
        wait_for("question Agent did not leave cleanup", lambda: deployment.inspect_agent(asking["id"]) is None, timeout=12)
        with page.expect_response(lambda response: "/events?after=" in response.url, timeout=6000):
            expect(submit).to_be_enabled()
        assert len([url for url in posts if url.endswith(submit_path)]) == 2
        retried = post_to(page, submit_path, submit.click)
        assert retried.request.post_data_json == blocked.request.post_data_json
        accepted = result(retried, 201)
        expect(row.get_by_role("alert")).to_have_count(0)
    else:
        accepted = m2.request_from_click(page, "/sample-recess-edits", submit.click)
    assert accepted["input_revision"] == asking["input_revision"] + 1
    assert accepted["sample_recess_edit"]["clarification_of"] == asking["id"]
    assert json.loads(accepted["goal"])["dialogue"]["reference"] == wall
    attempt_path = f'/v1/attempts/{accepted["id"]}'
    if not release_cad:
        gated = gate(deployment, lambda aid: result(api.get(f"/v1/attempts/{aid}")), accepted)
        checkpoint = result(api.get(attempt_path))["checkpoint"]
        assert checkpoint["depth_mm"] == 2.6
        assert checkpoint["completed"]["manifest_sha256"] == base["snapshot"]["manifest_sha256"]
        (gated / "release-cad").touch()

    model = button(row, "打开预览 候选 · 孔深 2.6 mm")
    expect(model).to_be_visible(timeout=95_000)
    current = result(api.get(root))
    preview = result(api.get(f'/v1/previews/{current["current_preview_id"]}'))
    assert result(api.get(root + "/previews")) == [*originals, preview]
    assert preview["attempt_id"] == accepted["id"] and preview["base_preview_id"] == base["id"]
    if release_cad:
        checkpoint = result(api.get(attempt_path))["checkpoint"]
        assert checkpoint["base_preview_id"] == base["id"] and checkpoint["annotation_id"] == annotation["id"]
        assert checkpoint["depth_mm"] == 2.6 and checkpoint["completed"] == {"step": "archived", "preview_id": preview["id"]}
        assert result(api.get(f'/v1/previews/{base["id"]}'))["snapshot"] == base["snapshot"]
    assert result(api.get(f'/v1/previews/{base["id"]}/annotations')) == [annotation]
    expect(reply).to_be_visible()
    expect(button(turn, "补答")).to_have_count(0)
    model.click()
    secure_model(page, page.locator(f'#viewer-model-{preview["id"]}'), preview["id"],
                 supp.verify_model_assets(api, preview)["model.glb"])
    button(row.locator(f'[data-preview-id="{preview["id"]}"]'), SECTION).click(timeout=95_000)
    material, = [event for event in result(api.get(root + "/events"))
                 if event["attempt_id"] == accepted["id"] and event["kind"] == "supplement"]
    section = json.loads(supp.asset(api, material, "application/json"))
    supp.check_section(page, preview, section)
    geometry = section["result"]
    assert geometry["plane"]["origin"] == [0, 18, 0] and geometry["plane"]["normal"] == [0, -1, 0]
    edge, = (edge for edge in geometry["edges"] if edge["geometry_type"] == "LINE"
             and all(math.isclose(x, 21.5, abs_tol=1e-7) and math.isclose(y, 18, abs_tol=1e-7)
                     for x, y, _ in (edge["start_mm"], edge["end_mm"])))
    assert math.isclose(edge["length_mm"], 2.6, abs_tol=1e-7)
    page.screenshot(path=output / "answer-section.png", animations="disabled")
    assert result(api.get(message_path)) == [original, answer]
    assert len([url for url in posts if url.endswith(message_path)]) == 2
    report = {"receipt_click_to_render_ms": receipt_ms, "question_visible_in_brief": True,
              "previews_added_before_answer": 0, "frozen_wall_reused": True, "same_question": True,
              "candidate_previews": 1, "exact_depth_mm": round(edge["length_mm"], 2),
              "cad_step_gate": not release_cad}
    if cleanup:
        assert len([url for url in posts if url.endswith(submit_path)]) == 3
        report["busy_recovery"] = {"responses": [409, 201], "same_payload": True, "saved_answers": 1,
                                   "busy_revision_unchanged": True, "manual_retry": True}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch-parent", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--hold-question-cleanup", action="store_true")
    parser.add_argument("--release-cad", action="store_true", help="Use the uninstrumented CAD release image")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hxask-", dir=args.scratch_parent) as scratch, sync_playwright() as pw:
        deployment = Deployment(Path(scratch) / "data", args.output)
        deployment.env["MARKER_SCRIPTED_REPLAY"] = "1"
        cleanup = QuestionCleanup(deployment, Path(scratch)) if args.hold_question_cleanup else None
        try:
            url = deployment.start("production")
            deployment.seed(url)
            browser = pw.chromium.launch(executable_path="/usr/bin/chromium", args=[
                "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            ])
            context = browser.new_context(base_url=url, viewport={"width": 1540, "height": 960})
            record_web_crypto(context)
            page = context.new_page()
            try:
                report = scenario(page, deployment, args.output, cleanup, release_cad=args.release_cad)
                (args.output / "clarification.json").write_text(json.dumps(report, indent=2) + "\n")
            except Exception:
                page.screenshot(path=args.output / "failure.png", animations="disabled")
                raise
            finally:
                browser.close()
        finally:
            if cleanup:
                cleanup.release.touch()
            deployment.stop()


if __name__ == "__main__":
    main()

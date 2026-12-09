#!/usr/bin/env python3
"""Answer a local B-sample clarification through the ordinary workbench."""

import argparse
import json
import math
from pathlib import Path
import tempfile
import time

from playwright.sync_api import expect, sync_playwright

from scripted_replay_workbench import SECTION, button, gate, m2, supp
from single_host_deployment import Deployment, record_web_crypto, result, secure_model
from workbench_dialogue_layout_browser import send


def scenario(page, deployment, output):
    api = page.request
    sid = result(api.get("/workbench-sessions.json"))["sessions"][0]["id"]
    root = f"/v1/sessions/{sid}"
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
    button(attached, f'移除草稿附件 {annotation["text"]}').click()
    expect(attached).to_have_count(0)
    expect(draft).to_have_value("2.60 mm")
    button(turn, "补答").click()
    expect(attached.get_by_role("checkbox")).to_be_checked()
    page.screenshot(path=output / "answer-target.png", animations="disabled")
    answer = m2.request_from_click(page, "/messages", lambda: button(chat, "发送消息").click())
    assert answer["id"] > original["id"] and answer["attachments"] == original["attachments"]
    row = chat.locator(f'#user-message-{sid}-{answer["id"]}')
    accepted = m2.request_from_click(page, "/sample-recess-edits", lambda: button(row, "提交补答").click())
    assert accepted["input_revision"] == asking["input_revision"] + 1
    assert accepted["sample_recess_edit"]["clarification_of"] == asking["id"]
    assert json.loads(accepted["goal"])["dialogue"]["reference"] == wall
    gated = gate(deployment, lambda aid: result(api.get(f"/v1/attempts/{aid}")), accepted)
    checkpoint = result(api.get(f'/v1/attempts/{accepted["id"]}'))["checkpoint"]
    assert checkpoint["depth_mm"] == 2.6
    assert checkpoint["completed"]["manifest_sha256"] == base["snapshot"]["manifest_sha256"]
    (gated / "release-cad").touch()

    model = button(row, "打开预览 候选 · 孔深 2.6 mm")
    expect(model).to_be_visible(timeout=95_000)
    current = result(api.get(root))
    preview = result(api.get(f'/v1/previews/{current["current_preview_id"]}'))
    assert result(api.get(root + "/previews")) == [*originals, preview]
    assert preview["attempt_id"] == accepted["id"] and preview["base_preview_id"] == base["id"]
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
    return {"receipt_click_to_render_ms": receipt_ms, "question_visible_in_brief": True,
            "previews_added_before_answer": 0, "frozen_wall_reused": True, "same_question": True,
            "candidate_previews": 1, "exact_depth_mm": round(edge["length_mm"], 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch-parent", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hxask-", dir=args.scratch_parent) as scratch, sync_playwright() as pw:
        deployment = Deployment(Path(scratch) / "data", args.output)
        deployment.env["MARKER_SCRIPTED_REPLAY"] = "1"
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
                report = scenario(page, deployment, args.output)
                (args.output / "clarification.json").write_text(json.dumps(report, indent=2) + "\n")
            except Exception:
                page.screenshot(path=args.output / "failure.png", animations="disabled")
                raise
            finally:
                browser.close()
        finally:
            deployment.stop()


if __name__ == "__main__":
    main()

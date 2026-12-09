"""Exercise saved dialogue and replacement via the existing sample edit card."""
import argparse
import json
from pathlib import Path
import tempfile

from playwright.sync_api import expect, sync_playwright

from cad_snapshot_contract import bundle
from scripted_replay_workbench import INSPECTED, REPLY, SECTION, button, gate, m2, reject, supp
from single_host_deployment import Deployment, record_web_crypto, result, secure_model


def scenario(page, deploy):
    api = page.request
    sid = result(api.get("/workbench-sessions.json"))["sessions"][0]["id"]
    root = f"/v1/sessions/{sid}"
    original = result(api.get(root))
    base = next(p for p in result(api.get(root + "/previews")) if p.get("sample_recess_wall"))
    page.goto(f"/?session={sid}")
    tab = page.get_by_role("tab", name=f"模型 · 风扇座 · {m2.review.B}", exact=True)
    if not tab.count():
        button(page, f"打开预览 {m2.review.B}").click()

    def send(depth):
        m2.cad.focus_model(page, m2.review.B)
        m2.choose(page, "标注", "面")
        m2.click_counterbore_wall(page)
        annotation = m2.review.annotate(page, f"公开孔壁 {depth}")
        assert annotation["reference"] == {"preview_id": base["id"], "kind": "face",
                                           "entity_id": base["sample_recess_wall"]}
        text = f"孔深改为 {depth} mm"
        page.get_by_role("textbox", name="对话草稿").fill(text)
        saved = m2.request_from_click(page, "/messages", lambda: button(page, "发送消息").click())
        card = page.get_by_role("article", name="已发送消息").filter(has_text=text)
        card.get_by_text("样件演示 · 修改孔深", exact=True).click()
        expect(card.get_by_role("spinbutton", name="孔深（mm）")).to_have_value("")
        return card, saved, annotation["reference"]

    def attempt(aid):
        return result(api.get(f"/v1/attempts/{aid}"))

    def submit(card, message, reference, correction=False):
        route = "/correct-sample-recess" if correction else "/sample-recess-edits"
        label = "提交纠偏" if correction else "构建候选"
        pending = m2.request_from_click(page, route, lambda: button(card, label).click())
        event = pending["acceptance_event"]
        assert event["attempt_id"] == pending["id"]
        assert pending["sample_recess_edit"]["depth_mm"] is None
        goal = json.loads(pending["goal"])
        assert goal["dialogue"] == {"text": message["text"], "reference": reference}
        row = card.locator(f'[data-acceptance-event-id="{event["id"]}"]')
        expect(row.get_by_text("已接收 · 启动中", exact=True)).to_be_visible(timeout=2500)
        expect(card.get_by_text("本地脚本回放 · 未接入真实 LLM")).to_be_visible()
        return pending

    first_card, message, ref = send("2.30")
    first = submit(first_card, message, ref)
    expect(first_card.get_by_text(REPLY, exact=True)).to_be_visible(timeout=95_000)
    expect(first_card.get_by_text(INSPECTED, exact=True)).to_be_visible()
    first_path = gate(deploy, attempt, first)
    assert attempt(first["id"])["checkpoint"]["depth_mm"] == 2.3

    final_card, message, ref = send("2.60")
    final = submit(final_card, message, ref, correction=True)
    assert final["input_revision"] == first["input_revision"] + 1
    old = f"/v1/attempts/{first['id']}"
    reject(api.post(old + "/events", data={"input_revision": first["input_revision"],
                                         "message": "迟到的旧回复", "stage": "scripted_reply"}))
    reject(api.post(old + "/previews", data={"input_revision": first["input_revision"],
                                           "complete": False, "snapshot": bundle("v2")}))
    assert not (first_path / "release-cad").exists()
    expect(final_card.get_by_text("将按 2.60 mm 构建", exact=False)).to_be_visible(timeout=95_000)
    final_path = gate(deploy, attempt, final)
    assert attempt(final["id"])["checkpoint"]["depth_mm"] == 2.6
    (final_path / "release-cad").touch()
    model = button(final_card, "打开预览 候选 · 孔深 2.6 mm")
    expect(model).to_be_visible(timeout=95_000)
    current = result(api.get(root))
    preview = result(api.get(f"/v1/previews/{current['current_preview_id']}"))
    assert current["current_attempt_id"] == final["id"]
    assert preview["attempt_id"] == final["id"] and preview["parameters"]["edited_recess_depth_mm"] == 2.6
    assert not any(p["attempt_id"] == first["id"] for p in result(api.get(root + "/previews")))
    assert attempt(first["id"])["state"] == "superseded"
    model.click()
    secure_model(page, page.locator(f"#viewer-model-{preview['id']}"), preview["id"],
                 supp.verify_model_assets(api, preview)["model.glb"])
    button(final_card.locator(f'[data-preview-id="{preview["id"]}"]'), SECTION).click(timeout=95_000)
    assert first["input_revision"] == original["input_revision"] + 1
    return {"status": "passed", "mode": "local replay", "text_depths_mm": [2.3, 2.6],
            "winning_revision": final["input_revision"], "late_reply": 409, "late_preview": 409}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch-parent", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hxd-", dir=args.scratch_parent) as scratch, sync_playwright() as pw:
        deploy = Deployment(Path(scratch) / "data", args.output)
        deploy.env["MARKER_SCRIPTED_REPLAY"] = "1"
        try:
            url = deploy.start("production")
            deploy.seed(url)
            browser = pw.chromium.launch(executable_path="/usr/bin/chromium", args=[
                "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            ])
            context = browser.new_context(base_url=url, viewport={"width": 1540, "height": 960})
            record_web_crypto(context)
            page = context.new_page()
            try:
                report = scenario(page, deploy)
                (args.output / "dialogue.json").write_text(json.dumps(report, indent=2) + "\n")
            except Exception:
                page.screenshot(path=args.output / "failure.png")
                raise
            finally:
                browser.close()
        finally:
            deploy.stop()


if __name__ == "__main__":
    main()

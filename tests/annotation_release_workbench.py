#!/usr/bin/env python3
"""Capture model and section annotations on archived geometry and reopen after restart."""

import argparse
from importlib import import_module
import json
from pathlib import Path
from shutil import copytree
import tempfile

from playwright.sync_api import expect, sync_playwright

from combined_schema_migration import check_http, digest_file, inspect, persistent_files
import review_ink_browser as ink
import review_text_arrow_browser as callouts
from single_host_deployment import Deployment, cad_ui as cad, measure_ui, result


previous = import_module("check-conversation")
button = cad.button
C1 = cad.B
REVIEW = "保存 C1 的模型与原剖面审查"
FACE = "C1 沉孔面备注"
MODEL_TEXT = "C1 <b>按原视图核对孔深</b>"
SECTION_TEXT = "C1 台肩原剖面"


def git_files(data):
    root = data / "model-sources"
    return {str(path.relative_to(root)): digest_file(path) for path in sorted(root.rglob("*")) if path.is_file()}


def rehearse_trial_backup(playwright, backup, workspace, output):
    backup = backup.resolve()
    before, git, files = inspect(backup), git_files(backup), persistent_files(backup)
    assert before[0] == 8
    restored = Deployment(workspace / "trial-restored", output)
    copytree(backup, restored.data)
    try:
        url = restored.start("trial-restored")
        assert inspect(restored.data) == before and git_files(restored.data) == git
        assert digest_file(restored.data / "workbench-sessions.json") == files["workbench-sessions.json"]
        state = check_http(playwright, url, restored.data, before[2], True)
        api = playwright.request.new_context(base_url=url)
        try:
            for preview_id, commit in before[2]["preview_source_commits"]:
                source = result(api.get(f"/v1/previews/{preview_id}/source-version"))["source"]
                assert source["source_commit_id"] == commit
        finally:
            api.dispose()
        assert persistent_files(backup) == files and git_files(backup) == git
        return {"schema": before[0], "unchanged_old_sqlite_rows": True, "git_file_count": len(git),
                "git_commits_verified": len(before[2]["preview_source_commits"]),
                "messages": len(before[2]["conversation_messages"]),
                "frozen_slice_blobs": len(before[2]["slice_artifacts"]), **state}
    finally:
        restored.stop()


def capture_review(page, api, sid, c1):
    # Capture both surfaces through visible tools. Keep all eleven kinds of attachments in one receipt.
    cad.focus_model(page, C1)
    button(cad.focused(page), "顶视图").click()
    previous.pick_hole(page)
    cad.choose(page, "标注", "面")
    cad.click_cad(page, 10, 10)
    previous.review.annotate(page, FACE)
    ink.draw(page, ink.set_tool(page, "lasso"), ink.LOOP)
    ink.draw(page, ink.set_tool(page, "brush"), ink.LINE)
    layer = callouts.tool(page, "文字", "text")
    callouts.text_at(page, callouts.model_xy(page, 18, 14.5), MODEL_TEXT, snapped=True)
    layer = callouts.tool(page, "箭头", "arrow")
    callouts.arrow(page, callouts.model_xy(page, 18, 14.5), callouts.xy(layer, 0.06, 0.75))

    section = cad.open_cut(page, 1, "XZ", (0, 18, 0), source=C1)
    assert section["status"] == "intersected"
    assert section["identity"] == c1["cad_identity"]
    button(cad.focused(page), "翻转剖面观察方向").click()
    edge = max((edge for edge in section["edges"] if edge["geometry_type"] == "LINE"), key=lambda edge: edge["length_mm"])
    cad.choose(page, "标注", "轮廓")
    previous.selected_path(page, edge["brep_edge_ordinal"])
    ink.draw(page, ink.set_tool(page, "lasso"), ink.LOOP)
    ink.draw(page, ink.set_tool(page, "brush"), ink.LINE)
    callouts.tool(page, "文字", "text")
    callouts.text_at(page, measure_ui.section_xy(page, section, edge, fraction=0.45), SECTION_TEXT, snapped=True)
    layer = callouts.tool(page, "箭头", "arrow")
    callouts.arrow(page, callouts.xy(layer, 0.29, 0.31), measure_ui.section_xy(page, section, edge, fraction=1))

    drafts = page.get_by_label("标注附件", exact=True)
    expect(drafts.get_by_role("checkbox", checked=True)).to_have_count(11)
    page.get_by_role("textbox", name="对话草稿").fill(REVIEW)
    endpoint = f"/v1/sessions/{sid}/messages"
    with page.expect_response(lambda response: response.url.endswith(endpoint) and response.request.method == "POST") as receipt:
        button(page, "发送消息").click()
    message = result(receipt.value, 201)
    assert result(api.get(endpoint))[-1] == message
    marks = message["attachments"]
    assert all(item["preview_id"] == c1["id"] for item in marks)
    drawings = [item["source"] for item in marks if item["source"]["kind"] == "view_ink"]
    assert {(item["frame"]["kind"], item["drawing"]) for item in drawings} == {
        (view, tool) for view in ("model", "section") for tool in ("lasso", "brush", "text", "arrow")}
    assert {item["source"]["kind"] for item in marks} == {"annotation", "edge_loop", "section_contour", "view_ink"}
    assert all(item["section"]["brep"]["sha256"] == section["brep"]["sha256"]
               for item in drawings if item["frame"]["kind"] == "section")
    button(page, "移动").click()
    moved = cad.response_to(page, "section", lambda: cad.field(cad.focused(page), "法向偏移（mm）", 3))
    assert moved["revision"] > section["revision"] and moved["brep"]["sha256"] != section["brep"]["sha256"]
    return message, section, moved


def replay_review(page, review, section, c1):
    sent = page.get_by_role("article", name="已发送消息", exact=True).filter(has_text=REVIEW)
    expect(sent.get_by_label("已发送附件", exact=True).get_by_role("button")).to_have_count(11)
    marks = review["attachments"]
    contour = f"剖面轮廓 · 切面 1 · 修订 {section['revision']}"
    button(sent, FACE).click()
    ink.fixture.assert_model(cad.focused(page), c1["id"])
    button(sent, "CAD 边环 · 1 条边").click()
    ink.fixture.assert_model(cad.focused(page), c1["id"])
    expect(cad.focused(page).locator(".model-canvas")).to_have_attribute("data-highlighted-edges", "1")
    button(sent, contour).click()
    drawing = cad.focused(page).get_by_label("只读剖面回放", exact=True)
    expect(drawing).to_have_attribute("data-section-digest", section["brep"]["sha256"])
    expect(drawing).to_have_attribute("data-section-revision", str(section["revision"]))
    expect(drawing.locator("[data-selected]")).to_have_count(1)

    labels = {
        ("model", "lasso"): ink.MODEL_LASSO, ("section", "lasso"): ink.SECTION_LASSO,
        ("model", "brush"): ink.MODEL_BRUSH, ("section", "brush"): ink.SECTION_BRUSH,
        ("model", "arrow"): callouts.MODEL_ARROW, ("section", "arrow"): callouts.SECTION_ARROW,
        ("model", "text"): f"文字 · {MODEL_TEXT}", ("section", "text"): f"文字 · {SECTION_TEXT}",
    }
    positions = {}
    # The historical baseline also has a face message, never a duplicate label for an ink chip.
    for item in marks:
        source = item["source"]
        if source["kind"] == "view_ink":
            key = source["frame"]["kind"], source["drawing"]
            renderer = ink.replay if key[1] in ("lasso", "brush") else callouts.open_saved
            positions[item["id"]] = renderer(page, item, labels[key])
    return positions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial-backup", type=Path)
    parser.add_argument("--bin-dir", type=Path, default=ink.fixture.ROOT / "target/debug")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch-parent", type=Path, default=Path("/tmp"))
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="annotation-", dir=args.scratch_parent) as temporary, sync_playwright() as pw:
        workspace = Path(temporary).resolve()
        if args.trial_backup:
            report = rehearse_trial_backup(pw, args.trial_backup, workspace, args.output)
            (args.output / "trial-restore.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            return
        deploy = Deployment(workspace / "data", args.output)
        browser = pw.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage", "--no-proxy-server"])
        try:
            url = deploy.start("annotation")
            with browser.new_context(base_url=url, viewport={"width": 1620, "height": 940}) as context:
                sid, _, preview = ink.fixture.seed(context.request, url, args.bin_dir)
                page = context.new_page()
                page.goto(f"/?session={sid}")
                button(page, f"打开预览 {cad.B}").click()
                review, section, _ = capture_review(page, context.request, sid, preview)
                positions = replay_review(page, review, section, preview)
            deploy.stop()
            with browser.new_context(base_url=deploy.start("annotation-restored"),
                                     viewport={"width": 1620, "height": 940}) as context:
                page = context.new_page()
                page.goto(f"/?session={sid}")
                assert result(context.request.get(f"/v1/sessions/{sid}/messages")) == [review]
                assert replay_review(page, review, section, preview) == positions
                assert result(context.request.get(f"/v1/previews/{preview['id']}")) == preview
        finally:
            browser.close()
            deploy.stop()


if __name__ == "__main__":
    main()

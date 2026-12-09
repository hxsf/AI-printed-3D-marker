#!/usr/bin/env python3
"""Replay all review attachment tools and publish the older source commit in one production browser."""

import argparse
from importlib import import_module
import json
import os
from pathlib import Path
from shutil import copytree
import tempfile

from playwright.sync_api import expect, sync_playwright

from combined_schema_migration import check_http, check_schema, digest_file, inspect, persistent_files
from local_release_workbench import (bytes_at, confirm, download, history, publish, publish_ui,
                                     rebuild, request_for, sha, slice_job, source_digests, verify_git_source)
from m3_slice_http import PLAN
from production_preview_supplements import save_review_attachment
import review_ink_browser as ink
import review_text_arrow_browser as callouts
from single_host_deployment import Deployment, agent_mounts, archives, cad_ui as cad, context_status, measure_ui, result, wait_for


previous = import_module("check-conversation")
button = cad.button
C1 = "候选 · 孔深 2.1 mm"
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
    assert before[0] in (8, 9)
    restored = Deployment(workspace / "trial-restored", output)
    copytree(backup, restored.data)
    try:
        url = restored.start("trial-restored")
        after = inspect(restored.data)
        check_schema(before, after)
        assert git_files(restored.data) == git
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
        return {"schema": after[0], "unchanged_old_sqlite_rows": True, "git_file_count": len(git),
                "git_commits_verified": len(before[2]["preview_source_commits"]),
                "messages": len(before[2]["conversation_messages"]),
                "frozen_slice_blobs": len(before[2]["slice_artifacts"]), **state}
    finally:
        restored.stop()


def seed_predecessor(playwright, baseline, data, output):
    server = Deployment(data, output, [baseline, "--data-dir", data, "--bind", "127.0.0.1:0",
        "--cad-python", os.environ["MARKER_CAD_PYTHON"], "--bambu-studio", os.environ["BAMBU_STUDIO"],
        "--bambu-profiles", os.environ["BAMBU_PROFILES"]])
    try:
        url = server.start("baseline-56")
        api = playwright.request.new_context(base_url=url)
        sid, _, base = ink.fixture.seed(api, url, baseline.parent)
        (data / "workbench-sessions.json").write_text(json.dumps({"project": "风扇座样件", "sessions": [
            {"id": sid, "name": "风扇座样件", "fixtureReplay": True},
        ]}, ensure_ascii=False))
        message = save_review_attachment(api, sid, base)
        approved = result(api.post(f"/v1/previews/{base['id']}/approve", data={
            "manifest_sha256": base["snapshot"]["manifest_sha256"],
        }))
        sliced = result(api.post(f"/v1/model-approvals/{approved['id']}/slices", data=PLAN), 202)
        slice_url = f"/v1/slices/{sliced['job']['slice_id']}"

        def ready():
            state = result(api.get(slice_url))
            assert state["state"] != "failed", state
            return state if state["state"] == "ready" else None

        archive = wait_for("#56 baseline slice did not finish", ready, timeout=140)
        assert len(set(archive["confirm_with"]["plate_gcode_sha256"])) == 2
        archive["confirmation"] = result(api.post(slice_url + "/confirm", data=archive["confirm_with"]))
        selection = request_for(archive, "1.0.0")
        release = result(api.post(f"/v1/sessions/{sid}/releases", data=selection), 201)
        assert release["binding"]["source_commit_id"] == base["source_commit_id"]
        item = result(api.post("/v1/print-queue", data={
            key: selection[key] for key in ("slice_id", "confirmation_id", "receipt_sha256")}), 201)
        source = verify_git_source(data, api, base, result(api.get(f"/v1/previews/{base['base_preview_id']}"))["source_commit_id"])
        original = archives(api, item)
        assert len(original) == 19 and bytes_at(api, release["download_url"]) == original["sliced.3mf"]
        api.dispose()
        return sid, base, message, release, item, source, original
    finally:
        server.stop()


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


def scenario(playwright, browser, workspace, output, baseline):
    predecessor = workspace / "v8-before"
    sid, c0, old_message, old_release, queue, c0_git, old_archives = seed_predecessor(playwright, baseline, predecessor, output)
    prior = inspect(predecessor)
    pins = git_files(predecessor)
    assert prior[0] == 8 and pins
    deploy = Deployment(workspace / "candidate", output)
    restored = Deployment(workspace / "restored", output)
    copytree(predecessor, deploy.data)
    mounts = {}

    def inspect_agent(receipt):
        mounts[receipt["id"]] = agent_mounts(deploy, receipt)

    try:
        url = deploy.start("integrated-production")
        check_schema(prior, inspect(deploy.data))
        assert git_files(deploy.data) == pins
        cx = browser.new_context(base_url=url, viewport={"width": 1640, "height": 960}, accept_downloads=True)
        page, api = cx.new_page(), cx.request
        page.goto("/")
        assert context_status(page) == {"isSecureContext": True, "crypto_subtle": True}
        root = f"/v1/sessions/{sid}"
        button(page, f"打开预览 {cad.B}").click()
        button(page, "添加控件").click()
        button(page, "参数").click()
        params = page.get_by_role("region", name="参数", exact=True)
        button(params, "打开参数草稿").click()
        expect(page.get_by_text("实测孔深 1.80 mm", exact=True)).to_be_visible(timeout=25_000)
        c1 = rebuild(page, api, params, 2.10, observe_attempt=inspect_agent)
        c1_git = verify_git_source(deploy.data, api, c1, c0_git["source_commit_id"])
        confirmed = confirm(page, api, slice_job(page, api, c1["id"], 1, from_draft=True))
        button(publish_ui(page), "打开来源模型").click()
        review, section, moved = capture_review(page, api, sid, c1)
        assert result(api.get(root + "/messages")) == [old_message, review]

        cad.focus_model(page, C1)
        if not params.get_by_label("孔深").is_visible():
            button(params, "打开参数草稿").click()
        c2 = rebuild(page, api, params, 2.60, measured=False, observe_attempt=inspect_agent)
        assert result(api.get(root))["current_preview_id"] == c2["id"]
        assert c2["cad_identity"]["geometry_sha256"] != c1["cad_identity"]["geometry_sha256"]
        c2_git = verify_git_source(deploy.data, api, c2, c1_git["source_commit_id"])
        positions = replay_review(page, review, section, c1)
        button(page, "打开切片结果 1").click()
        release = publish(page, "2.0.0", 201)
        source = source_digests(api, c1["id"])
        assert release["binding"]["source_commit_id"] == c1_git["source_commit_id"]
        assert release["binding"]["selection"] == request_for(confirmed, "2.0.0")
        assert release["binding"]["source_bundle_sha256"] == source["source_bundle_sha256"]
        assert release["binding"]["cad_identity"] == source["cad_identity"]
        exact = bytes_at(api, f"/v1/slices/{confirmed['job']['slice_id']}/artifacts/sliced.3mf")
        assert download(page, publish_ui(page), output, release) == exact
        assert sha(exact) == release["binding"]["model_3mf"]["sha256"]
        assert result(api.get(root))["current_preview_id"] == c2["id"]
        assert result(api.get("/v1/print-queue"))["items"] == [queue] and archives(api, queue) == old_archives
        assert result(api.get("/v1/releases"))["items"] == [release, old_release]
        assert bytes_at(api, old_release["download_url"]) == old_archives["sliced.3mf"]
        assert verify_git_source(deploy.data, api, c0, c0_git["parent_commit_id"]) == c0_git
        page.screenshot(path=output / "c1-release.png", animations="disabled")
        cx.close()
        deploy.stop()

        # Reopen an offline full copy in a fresh browser. Replay must use the frozen views.
        before_copy = inspect(deploy.data)
        before_git = git_files(deploy.data)
        assert all(before_git.get(path) == digest for path, digest in pins.items())
        copytree(deploy.data, restored.data)
        url = restored.start("restored-production")
        assert inspect(restored.data) == before_copy and git_files(restored.data) == before_git
        cx = browser.new_context(base_url=url, viewport={"width": 1400, "height": 870}, accept_downloads=True)
        page, api = cx.new_page(), cx.request
        requests = []
        page.on("request", lambda request: requests.append(request.url) if request.url.endswith("/cad-review") else None)
        page.goto("/")
        assert result(api.get(root + "/messages")) == [old_message, review]
        assert replay_review(page, review, section, c1) == positions
        assert not requests, requests
        page.screenshot(path=output / "restored-review.png", animations="disabled")
        releases = history(page)
        row = releases.locator(f'[data-release-id="{release["id"]}"]')
        row.get_by_text("发布来源与摘要", exact=True).click()
        expect(row.get_by_text(c1_git["source_commit_id"], exact=True)).to_be_visible()
        assert download(page, row, output, release) == exact
        assert verify_git_source(restored.data, api, c1, c0_git["source_commit_id"]) == c1_git
        assert verify_git_source(restored.data, api, c2, c1_git["source_commit_id"]) == c2_git
        assert result(api.get("/v1/print-queue"))["items"] == [queue] and archives(api, queue) == old_archives
        assert bytes_at(api, old_release["download_url"]) == old_archives["sliced.3mf"]
        assert inspect(predecessor) == prior and git_files(predecessor) == pins
        cx.close()
        return {"browser": browser.version, "schema_before": prior[0], "schema_after": before_copy[0],
                "old_rows_and_git_files_identical_at_startup": True, "original_source_file_count": len(pins),
                "unchanged_existing_release": old_release, "unchanged_queue_id": queue["id"],
                "original_queue_digests": {name: sha(data) for name, data in old_archives.items()},
                "c1_source": c1_git, "c2_source": c2_git, "c1_release": release, "c1_3mf_sha256": sha(exact),
                "agent_mounts": {"c1": mounts[c1["attempt_id"]], "c2": mounts[c2["attempt_id"]]},
                "review": review, "original_cut_revision": section["revision"], "moved_cut_revision": moved["revision"],
                "restored_playback_positions_equal": True, "cad_requests_from_replay": len(requests),
                "stopped_backup_with_git_verified": True}
    finally:
        restored.stop()
        deploy.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline-api", type=Path, help="Production marker-api from the pinned #56 checkout")
    mode.add_argument("--trial-backup", type=Path, help="Stopped schema 8 or 9 directory to restore read-only from a copy")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch-parent", type=Path, default=Path("/tmp"))
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="anno-release-", dir=args.scratch_parent) as temporary, sync_playwright() as pw:
        workspace = Path(temporary).resolve()
        if args.trial_backup:
            report = rehearse_trial_backup(pw, args.trial_backup, workspace, args.output)
            (args.output / "trial-restore.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            return
        browser = pw.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage", "--no-proxy-server"])
        try:
            report = scenario(pw, browser, workspace, args.output, args.baseline_api.resolve())
            (args.output / "annotation-release.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        except BaseException:
            for index, context in enumerate(browser.contexts):
                if context.pages:
                    context.pages[0].screenshot(path=args.output / f"failure-{index}.png", timeout=7000)
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Release an explicitly selected older, confirmed 3MF in the production Chromium workbench."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from shutil import copytree
import sqlite3
import subprocess
import tempfile

from playwright.sync_api import expect, sync_playwright

from combined_schema_migration import check_schema, inspect
from single_host_deployment import Deployment, context_status, result


def request_for(record, semver):
    job = record["job"]
    return {
        "semver": semver, "preview_id": job["approval"]["preview_id"],
        "manifest_sha256": job["approval"]["manifest_sha256"],
        "slice_id": job["slice_id"], "confirmation_id": record["confirmation"]["id"],
        "receipt_sha256": record["confirm_with"]["receipt_sha256"],
        "sliced_3mf_sha256": record["confirm_with"]["sliced_3mf_sha256"],
    }


def sha(data):
    return sha256(data).hexdigest()


def bytes_at(api, path):
    response = api.get(path)
    assert response.ok, (response.status, response.text()[:100])
    return response.body()


def slice_job(page, api, preview, number, *, from_draft=False):
    chat = page.get_by_role("region", name="对话", exact=True)
    if from_draft:
        page.get_by_role("button", name="准备已应用版本切片").click()
        expect(chat.get_by_label("归档模型")).to_have_value(preview)
    else:
        if not chat.get_by_label("归档模型").is_visible():
            chat.get_by_text("准备切片", exact=True).click()
        chat.get_by_label("归档模型").select_option(value=preview)
    with page.expect_response(lambda response: "/model-approvals/" in response.url and
                              response.request.method == "POST") as posted:
        chat.get_by_role("button", name="审批模型并切片").click()
    job = result(posted.value, 202)["job"]
    assert job["approval"]["preview_id"] == preview
    chat.get_by_role("button", name=f"打开切片结果 {number}", exact=True).click()
    panel = page.get_by_role("region", name="切片结果", exact=True)
    expect(panel.get_by_role("button", name="确认此切片结果")).to_be_enabled(timeout=110_000)
    expect(panel.get_by_text("正式发布", exact=True)).to_have_count(0)
    ready = result(api.get(f"/v1/slices/{job['slice_id']}"))
    assert ready["state"] == "ready" and ready["confirmation"] is None
    assert len(set(ready["confirm_with"]["plate_gcode_sha256"])) == 2
    return ready


def confirm(page, api, ready):
    publish_ui(page).get_by_role("button", name="确认此切片结果").click()
    expect(publish_ui(page).get_by_role("button", name="切片结果已确认")).to_be_visible()
    return result(api.get(f"/v1/slices/{ready['job']['slice_id']}"))


def publish_ui(page):
    return page.get_by_role("region", name="切片结果", exact=True)


def publish(page, version, status, expand=True):
    panel = publish_ui(page)
    if expand:
        panel.get_by_text("正式发布", exact=True).click()
    panel.get_by_label("语义版本").fill(version)
    with page.expect_response(lambda response: response.url.endswith("/releases") and
                              response.request.method == "POST") as posted:
        panel.get_by_role("button", name="发布本地 3MF", exact=True).click()
    return result(posted.value, status)


def download(page, scope, output, release):
    with page.expect_download() as download:
        scope.get_by_role("button", name="下载发布的 3MF", exact=True).click()
    item = download.value
    assert item.suggested_filename == f"marker-{release['semver']}.3mf"
    filename = output / item.suggested_filename
    item.save_as(filename)
    return filename.read_bytes()


def history(page):
    page.get_by_role("button", name="项目版本历史", exact=True).click()
    return page.get_by_role("region", name="正式发布", exact=True)


def source_digests(api, preview):
    asset = f"/v1/previews/{preview}/artifacts/"
    manifest_data = bytes_at(api, asset + "manifest.json")
    manifest = json.loads(manifest_data)
    inventory = json.loads(bytes_at(api, asset + "source/inventory.json"))
    identity = manifest["identity"]
    for name, item in inventory.items():
        contents = bytes_at(api, asset + f"source/{name}")
        assert len(contents) == item["bytes"] and sha(contents) == item["sha256"]
    source_sha256 = sha(json.dumps(inventory, sort_keys=True).encode())
    assert source_sha256 == manifest["source"]["sha256"]
    assert sha(bytes_at(api, asset + "model.brep")) == identity["geometry_sha256"]
    stl = sha(bytes_at(api, asset + "model.stl"))
    assert stl == manifest["artifacts"]["model.stl"]["sha256"]
    return {"manifest_sha256": sha(manifest_data), "source_bundle_sha256": source_sha256,
            "model_stl_sha256": stl, "cad_identity": identity}


def verify_git_source(data, api, preview, parent):
    pid, uid, oid = (preview[key] for key in ("id", "model_uid", "source_commit_id"))
    git = ["git", "--git-dir", data / "model-sources" / f"{uid}.git"]
    version = result(api.get(f"/v1/previews/{pid}/source-version"))["source"]
    assert version["model_uid"] == uid and version["source_commit_id"] == oid
    assert version["parent_commit_id"] == parent
    assert subprocess.check_output(git + ["rev-list", "--parents", "-1", oid]).decode().split() == (
        [oid, parent] if parent else [oid])
    names = subprocess.check_output(git + ["ls-tree", "-r", "--name-only", oid]).decode().splitlines()
    assert sorted(names) == sorted(file["name"] for file in version["files"])
    assert {"source/model.py", "source/inventory.json", "parameters.json", "reproduction.json"} <= set(names)
    assert subprocess.check_output(git + ["remote"]).strip() == b""
    for file in version["files"]:
        name = file["name"]
        contents = subprocess.check_output(git + ["show", f"{oid}:{name}"])
        assert sha(contents) == file["sha256"] and len(contents) == file["byte_length"]
        if name.startswith("source/"):
            assert name in ("source/requirements.txt", "source/inventory.json") or name.endswith(".py")
            assert contents == bytes_at(api, f"/v1/previews/{pid}/artifacts/{name}")
        elif name == "parameters.json":
            assert json.loads(contents) == preview["parameters"]
        else:
            provenance = json.loads(contents)
            assert provenance["preview_id"] == pid and provenance["model_uid"] == uid
            assert provenance["base_preview_id"] == preview["base_preview_id"]
            assert provenance["manifest_sha256"] == preview["snapshot"]["manifest_sha256"]
            assert provenance["session_id"] == preview["session_id"]
    return version


def rebuild(page, api, params, value, *, measured=True, observe_attempt=None):
    with page.expect_response(lambda response: response.url.endswith("/parameter-edits") and
                              response.request.method == "POST") as built:
        params.get_by_label("孔深").fill(f"{value:.2f}")
    receipt = result(built.value, 201)
    if observe_attempt is not None:
        observe_attempt(receipt)
    attempt = receipt["id"]
    readout = "实测孔深" if measured else "已应用"
    expect(page.get_by_text(f"{readout} {value:.2f} mm", exact=True)).to_be_visible(timeout=100_000)
    finished = result(api.get(f"/v1/attempts/{attempt}"))
    assert finished["state"] == "completed"
    pid = finished["parameter_edit"]["result_preview_id"]
    return result(api.get(f"/v1/previews/{pid}"))


def rejection(api, route, selection, code, status=409):
    error = result(api.post(route, data=selection), status)["error"]
    assert error["code"] == code, error


def version_of(data_dir):
    with sqlite3.connect(f"file:{data_dir / 'state.sqlite3'}?mode=ro", uri=True) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


def seed_schema5(deploy, binary):
    with subprocess.Popen([binary, "--data-dir", deploy.data, "--bind", "127.0.0.1:0"],
                          stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdout is not None
        output = proc.stdout.readline().strip()
        try:
            assert output.startswith("LISTENING http://127.0.0.1:"), output
            assert deploy.seed(output.removeprefix("LISTENING ")) == "Configured the public A/B review."
        finally:
            proc.terminate()
            assert proc.wait(timeout=10) == 0
    assert version_of(deploy.data) == 5


def exercise(browser, deploy, baseline, baseline_data=None):
    if baseline_data:
        before = inspect(baseline_data)
        assert before[0] == 7
        copytree(baseline_data, deploy.data)
    elif baseline:
        seed_schema5(deploy, baseline)
    url = deploy.start("publish-cold-start")
    deploy.env["MARKER_BIND"] = url.removeprefix("http://")
    assert version_of(deploy.data) == 9
    if baseline_data:
        check_schema(before, inspect(deploy.data))
    context = browser.new_context(base_url=url, viewport={"width": 1500, "height": 960}, accept_downloads=True)
    api = context.request
    expected_seed = "Public A/B review is already configured." if baseline or baseline_data else "Configured the public A/B review."
    assert deploy.seed(url) == expected_seed
    sid = result(api.get("/workbench-sessions.json"))["sessions"][0]["id"]
    route = f"/v1/sessions/{sid}/releases"
    session = f"/v1/sessions/{sid}"
    original = next(preview for preview in result(api.get(session + "/previews"))
                    if preview["cad_identity"]["version"] == "b-counterbore")
    other_sid = result(api.post("/v1/sessions", data={}), 201)["id"]
    legacy = result(api.get("/v1/releases"))["items"]
    if baseline_data:
        assert legacy and all(item["binding"]["source_commit_id"] is None for item in legacy)
        assert result(api.get(f"/v1/previews/{original['id']}/source-version"))["source"] is None
        for item in legacy:
            assert sha(bytes_at(api, item["download_url"])) == item["binding"]["model_3mf"]["sha256"]
        selection = {**legacy[0]["binding"]["selection"], "semver": "9.0.0"}
        rejection(api, f"/v1/sessions/{legacy[0]['binding']['session_id']}/releases",
                  selection, "release_source_unrecorded")
    queue_before = result(api.get("/v1/print-queue"))["items"]

    page = context.new_page()
    page.goto(url)
    assert context_status(page) == {"isSecureContext": True, "crypto_subtle": True}
    page.get_by_role("button", name="打开预览 修订版 · 平底沉孔", exact=True).click()
    page.get_by_role("button", name="添加控件", exact=True).click()
    page.get_by_role("button", name="参数", exact=True).click()
    params = page.get_by_role("region", name="参数", exact=True)
    params.get_by_role("button", name="打开参数草稿", exact=True).click()
    expect(page.get_by_text("实测孔深 1.80 mm", exact=True)).to_be_visible(timeout=25_000)
    c1 = rebuild(page, api, params, 2.10)
    a_id = c1["id"]
    uid = result(api.get(session))["model_uid"]
    assert c1["model_uid"] == uid and c1["base_preview_id"] == original["id"]
    c1_git = verify_git_source(deploy.data, api, c1, original.get("source_commit_id"))
    a = confirm(page, api, slice_job(page, api, a_id, 1, from_draft=True))
    publish_ui(page).get_by_role("button", name="打开来源模型").click()
    if not params.get_by_label("孔深").is_visible():
        params.get_by_role("button", name="打开参数草稿", exact=True).click()
    c2 = rebuild(page, api, params, 2.60)
    b_id = c2["id"]
    assert c2["model_uid"] == uid and c2["base_preview_id"] == a_id
    c2_git = verify_git_source(deploy.data, api, c2, c1_git["source_commit_id"])
    assert c2_git["source_commit_id"] != c1_git["source_commit_id"]
    assert a_id != b_id and result(api.get(session))["current_preview_id"] == b_id
    ready_b = slice_job(page, api, b_id, 2, from_draft=True)
    unconfirmed = request_for({**ready_b, "confirmation": a["confirmation"]}, "2.0.0")
    rejection(api, route, unconfirmed, "release_slice_unconfirmed")
    b = confirm(page, api, ready_b)
    assert a["confirm_with"]["sliced_3mf_sha256"] != b["confirm_with"]["sliced_3mf_sha256"]

    a_selection = request_for(a, "2.0.0")
    rejection(api, f"/v1/sessions/{other_sid}/releases", a_selection, "release_selection_mismatch")
    rejection(api, route, {**a_selection, "semver": "01.0.0"}, "release_invalid_semver", 422)
    rejection(api, route, {**a_selection, "confirmation_id": b["confirmation"]["id"]}, "release_selection_mismatch")
    rejection(api, route, {**request_for(b, "2.0.0"), "preview_id": a_id}, "release_selection_mismatch")
    rejection(api, route, {**a_selection, "sliced_3mf_sha256": b["confirm_with"]["sliced_3mf_sha256"]},
              "release_selection_mismatch")
    assert result(api.get("/v1/releases"))["items"] == legacy

    page.get_by_role("button", name="打开切片结果 1", exact=True).click()
    actual_a = publish(page, "2.0.0", 201)
    expect(publish_ui(page).get_by_role("status").filter(has_text="已发布 2.0.0")).to_contain_text(c1_git["source_commit_id"])
    assert publish(page, "2.0.0", 200, expand=False) == actual_a
    assert actual_a["binding"]["selection"] == a_selection
    assert actual_a["binding"]["source_commit_id"] == c1_git["source_commit_id"]
    a_source = source_digests(api, a_id)
    source = actual_a["binding"]
    assert source["cad_identity"] == a_source["cad_identity"]
    assert source["source_bundle_sha256"] == a_source["source_bundle_sha256"]
    assert source["approval"]["manifest_sha256"] == a_source["manifest_sha256"]
    assert source["approval"]["model_stl_sha256"] == a_source["model_stl_sha256"]
    a_file = bytes_at(api, f"/v1/slices/{a_selection['slice_id']}/artifacts/sliced.3mf")
    assert download(page, publish_ui(page), deploy.output, actual_a) == a_file
    assert sha(a_file) == a_selection["sliced_3mf_sha256"]
    page.screenshot(path=str(deploy.output / "older-confirmed-release.png"))

    page.get_by_role("button", name="打开切片结果 2", exact=True).click()
    publish(page, "2.0.0", 409)
    expect(publish_ui(page).get_by_role("alert")).to_contain_text("此语义版本已经发布到另一份归档")
    assert result(api.get("/v1/releases"))["items"] == [actual_a, *legacy]
    actual_b = publish(page, "2.1.0", 201, expand=False)
    assert actual_b["binding"]["selection"] == request_for(b, "2.1.0")
    assert actual_b["binding"]["source_commit_id"] == c2_git["source_commit_id"]
    assert actual_a["id"] != actual_b["id"]
    b_source = source_digests(api, b_id)
    assert actual_b["binding"]["cad_identity"] == b_source["cad_identity"]
    assert actual_b["binding"]["source_bundle_sha256"] == b_source["source_bundle_sha256"]
    assert b_source["manifest_sha256"] != a_source["manifest_sha256"]
    assert b_source["cad_identity"]["geometry_sha256"] != a_source["cad_identity"]["geometry_sha256"]
    b_file = bytes_at(api, actual_b["download_url"])
    assert sha(b_file) == b["confirm_with"]["sliced_3mf_sha256"]
    assert result(api.get("/v1/print-queue"))["items"] == queue_before

    deploy.stop()
    assert deploy.start("publish-restart") == url
    assert result(api.get("/v1/releases?limit=1")) == {"items": [actual_b], "next_before": actual_b["sequence"]}
    assert result(api.get(f"/v1/releases?before={actual_b['sequence']}")) == {"items": [actual_a, *legacy], "next_before": None}
    assert result(api.get(f"/v1/releases/{actual_a['id']}")) == actual_a
    assert result(api.get("/v1/print-queue"))["items"] == queue_before
    # A fresh browser in another session sees the global release history.
    other = browser.new_context(base_url=url, viewport={"width": 1500, "height": 960}, accept_downloads=True)
    other_page = other.new_page()
    other_page.goto(f"{url}/?session={other_sid}")
    releases = history(other_page)
    release_a = releases.locator(f'[data-release-id="{actual_a["id"]}"]')
    expect(release_a.get_by_text("2.0.0", exact=True)).to_be_visible()
    release_a.get_by_text("发布来源与摘要", exact=True).click()
    expect(release_a.get_by_text(c1_git["source_commit_id"], exact=True)).to_be_visible()
    with other_page.expect_popup() as popup:
        release_a.get_by_role("link", name="查看源码清单").click()
    expect(popup.value.locator("body")).to_contain_text(c1_git["source_commit_id"])
    popup.value.close()
    assert download(other_page, release_a, deploy.output, actual_a) == a_file
    assert verify_git_source(deploy.data, api, c1, original.get("source_commit_id")) == c1_git
    other_page.screenshot(path=str(deploy.output / "release-history-other-session.png"))
    other.close()
    context.close()
    deploy.stop()

    restored = Deployment(deploy.data.with_name("restored"), deploy.output)
    copytree(deploy.data, restored.data)
    try:
        restored_url = restored.start("publish-restored-backup")
        with browser.new_context(base_url=restored_url) as restore:
            api = restore.request
            assert verify_git_source(restored.data, api, c1, original.get("source_commit_id")) == c1_git
            assert bytes_at(api, actual_a["download_url"]) == a_file
            assert result(api.get("/v1/releases"))["items"] == [actual_b, actual_a, *legacy]
            assert result(api.get("/v1/print-queue"))["items"] == queue_before
    finally:
        restored.stop()

    damaged = Deployment(deploy.data.with_name("damaged"), deploy.output)
    copytree(deploy.data, damaged.data)
    pin = f"refs/marker/previews/{a_id}"
    git = ["git", "--git-dir", damaged.data / "model-sources" / f"{uid}.git"]
    subprocess.run(git + ["update-ref", "-d", pin], check=True)
    with sqlite3.connect(damaged.data / "state.sqlite3") as conn:
        conn.execute("DROP TRIGGER immutable_artifact_update")
        assert conn.execute("UPDATE snapshot_artifacts SET content=substr(content,1,length(content)-1) "
                            "WHERE preview_id=? AND name='source/model.py'", (b_id,)).rowcount == 1
    try:
        broken_url = damaged.start("publish-damaged-copy")
        context = browser.new_context(base_url=broken_url, viewport={"width": 1500, "height": 960})
        api = context.request
        assert result(api.get(f"/v1/previews/{a_id}/source-version"), 503)["error"]["code"] == "source_git_unavailable"
        for record in (actual_a, actual_b):
            failure = result(api.get(record["download_url"]), 409)
            assert failure["error"]["code"] == "release_archive_unavailable"
            rejection(api, route, record["binding"]["selection"], "release_archive_unavailable")
        assert result(api.get(f"/v1/releases/{actual_a['id']}")) == actual_a
        assert result(api.get("/v1/print-queue"))["items"] == queue_before
        page = context.new_page()
        page.goto(broken_url)
        record = history(page).locator(f'[data-release-id="{actual_a["id"]}"]')
        record.get_by_role("button", name="下载发布的 3MF", exact=True).click()
        expect(record.get_by_role("alert")).to_have_text("发布归档缺失或已损坏")
        subprocess.run(git + ["update-ref", pin, c1_git["source_commit_id"]], check=True)
        assert bytes_at(api, actual_a["download_url"]) == a_file
        with sqlite3.connect(damaged.data / "state.sqlite3") as conn:
            conn.execute("DROP TRIGGER immutable_slice_artifact_update")
            assert conn.execute("UPDATE slice_artifacts SET content=substr(content,1,length(content)-1) "
                                "WHERE slice_id=? AND name='sliced.3mf'", (a_selection["slice_id"],)).rowcount == 1
        assert result(api.get(actual_a["download_url"]), 409)["error"]["code"] == "release_archive_unavailable"
        context.close()
    finally:
        damaged.stop()

    return {
        "status": "passed", "chromium": browser.version, "schema": 9,
        "upgraded_from_schema": 7 if baseline_data else 5 if baseline else None,
        "legacy_release_ids": [item["id"] for item in legacy],
        "c1_git": c1_git, "c2_git": c2_git, "offline_restore_verified": True,
        "publications": [actual_a, actual_b], "a_source": a_source, "b_source": b_source,
        "a_3mf_download_sha256": sha(a_file), "b_3mf_download_sha256": sha(b_file),
        "newer_preview_was_b_when_a_was_published": True, "cross_session_history_after_restart": True,
        "idempotent_retry": True, "semver_conflict_blocked": True,
        "wrong_session_confirmation_and_artifact_rejected": True, "unconfirmed_slice_rejected": True,
        "damaged_3mf_and_source_blocked": True, "missing_git_pin_blocked": True,
        "unchanged_queue_count": len(queue_before),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch-parent", type=Path, default=Path("/tmp"))
    baseline = parser.add_mutually_exclusive_group()
    baseline.add_argument("--schema5-api", type=Path, help="Optional production candidate #44 marker-api executable")
    baseline.add_argument("--baseline-data", type=Path, help="Stopped schema 7 fixture with legacy releases and public sample catalog")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="m45-", dir=args.scratch_parent) as temporary, sync_playwright() as pw:
        deployment = Deployment(Path(temporary).resolve() / "data", args.output)
        chromium = pw.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage", "--no-proxy-server",
        ])
        try:
            evidence = exercise(chromium, deployment, args.schema5_api, args.baseline_data)
            (args.output / "local-release.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
        finally:
            chromium.close()
            deployment.stop()


if __name__ == "__main__":
    main()

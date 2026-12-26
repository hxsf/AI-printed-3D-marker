#!/usr/bin/env python3
"""Helpers for authenticating archived source, releases and slice downloads."""

from hashlib import sha256
import json
import subprocess

from playwright.sync_api import expect

from single_host_deployment import result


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

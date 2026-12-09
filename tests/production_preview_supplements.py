#!/usr/bin/env python3
"""Prove managed Agent supplements against the production launcher and a real v5 backup."""

import argparse
from hashlib import sha256
from importlib import import_module
import json
import os
from pathlib import Path
from shutil import copytree
import sqlite3
import tempfile
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from local_release_workbench import confirm, download, publish, publish_ui, rejection, request_for, slice_job, source_digests
from managed_supplement_probe import IMAGE, SECTION, TEXT
from single_host_deployment import Deployment, agent_mounts, archives, record_web_crypto, secure_model, wait_for


supp = import_module("check-preview-supplements")
fixture = supp.fixture


def database(root):
    return root / "state.sqlite3"


def fingerprint(root):
    with sqlite3.connect(database(root).as_uri() + "?mode=ro", uri=True) as db:
        version, = db.execute("PRAGMA user_version").fetchone()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        tables = [name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
                  if not name.startswith("sqlite_")]
        return version, {name: db.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall() for name in tables}


def json_file(path):
    return json.loads(path.read_bytes()) if path.exists() else None


def open_page(browser, url, sid):
    context = browser.new_context(base_url=url, viewport={"width": 1620, "height": 940}, accept_downloads=True)
    record_web_crypto(context)
    page = context.new_page()
    page.goto(f"/?session={sid}")
    assert page.evaluate("window.isSecureContext")
    return page, context.request


def assert_old_archive(api, preview, models, sliced, item, original):
    assert fixture.reply(api.get(f"/v1/previews/{preview['id']}")) == preview
    assert supp.verify_model_assets(api, preview) == models
    assert fixture.reply(api.get(f"/v1/slices/{sliced['job']['slice_id']}")) == sliced
    queue = fixture.reply(api.get("/v1/print-queue"))["items"]
    assert queue == [item]
    assert archives(api, item) == original


def save_review_attachment(api, sid, preview):
    pid = preview["id"]
    annotation = fixture.reply(api.post(f"/v1/previews/{pid}/annotations", data={
        "reference": {"preview_id": pid, "kind": "face", "entity_id": "fan-seat/face-0011"},
        "text": "核对公开样件的固定面。",
    }), 201)
    aid = annotation["id"]
    return fixture.reply(api.post(f"/v1/sessions/{sid}/messages", data={
        "submission_id": str(uuid4()), "text": "保留公开样件评审附件。",
        "attachments": [{"id": aid, "preview_id": pid, "source": {"kind": "annotation", "annotation_id": aid}}],
    }), 201)


def scenario(browser, args, old, upgraded):
    old_url = old.start("schema5")
    with browser.new_context(base_url=old_url) as seed:
        sid, public_a, public_b = fixture.seed(seed.request, old_url, args.baseline_api.parent)
        message = save_review_attachment(seed.request, sid, public_a)
        _, _, foreign = fixture.seed(seed.request, old_url, args.baseline_api.parent)
    page, api = open_page(browser, old_url, sid)
    page.get_by_role("button", name="打开预览 修订版 · 平底沉孔", exact=True).click()
    fixture.assert_model(page.locator(f"#viewer-model-{public_b['id']}"), public_b["id"])
    models = supp.verify_model_assets(api, public_b)
    sliced, item = fixture.freeze_slice(page, api, preview=public_b)
    original = archives(api, item)
    assert len(original) == 19 and original["sliced.3mf"].startswith(b"PK")
    old.stop()

    digest = sha256(database(old.data).read_bytes()).hexdigest()
    old_version, old_rows = fingerprint(old.data)
    assert old_version == 5
    copytree(old.data, upgraded.data)
    # Preserve the actual browser origin and its existing slice cards across the API upgrade.
    upgraded.env["MARKER_BIND"] = old_url.removeprefix("http://")
    url = upgraded.start("production")
    assert url == old_url
    version, migrated = fingerprint(upgraded.data)
    assert version == 9
    for table in ("preview_supplements", "local_releases", "preview_source_commits", "source_branches",
                  "source_branch_attempt_heads", "source_branch_preview_parents"):
        assert migrated.pop(table) == []
    assert migrated == old_rows
    page.reload()
    assert_old_archive(api, public_b, models, sliced, item, original)
    root = f"/v1/sessions/{sid}"
    assert fixture.reply(api.get(f"{root}/messages")) == [message]
    session = fixture.reply(api.get(root))
    attempt = fixture.reply(api.post(f"{root}/parameter-edits", data={
        "expected_input_revision": session["input_revision"], "base_preview_id": public_b["id"],
        "parameter": {"parameter_id": "recess_depth_mm", "value": 2.4},
    }), 201)
    mounts = agent_mounts(upgraded, attempt)
    attempt_id = attempt["id"]
    attempt_path = f"/v1/attempts/{attempt_id}"
    workspace = Path(attempt["workspace_path"])
    assert workspace.is_relative_to(upgraded.data.resolve())

    def completed():
        state = fixture.reply(api.get(attempt_path))
        assert state["state"] != "failed", state
        return state["parameter_edit"]["result_preview_id"]

    candidate_id = wait_for("managed CAD candidate did not complete", completed)
    candidate = fixture.reply(api.get(f"/v1/previews/{candidate_id}"))
    assert candidate["attempt_id"] == attempt_id and candidate["parameters"]["edited_recess_depth_mm"] == 2.4
    candidate_assets = supp.verify_model_assets(api, candidate)
    assert candidate_assets["model.brep"] != models["model.brep"]
    page.get_by_role("button", name="项目版本历史", exact=True).click()
    history = page.get_by_role("region", name="项目版本历史", exact=True)
    candidate_row = history.locator(".history-item").filter(has=page.get_by_text(candidate_id, exact=True))
    candidate_row.locator("button.preview-card").click()
    model = page.locator(f"#viewer-model-{candidate_id}")
    secure_model(page, model, candidate_id, candidate_assets["model.glb"])
    group = history.locator(f'.preview-materials[data-preview-id="{candidate_id}"]')
    expect(group).to_have_count(0)
    model.locator(".model-stage").screenshot(path=workspace / "supplement-model.png")
    release = workspace / "release-supplements.tmp"
    release.write_text(json.dumps({"attempt_id": foreign["attempt_id"], "preview_id": foreign["id"]}))
    release.replace(workspace / "release-supplements.json")

    report = wait_for("managed Agent did not submit material", lambda: json_file(workspace / "supplements.json"))
    assert report["preview"] == candidate
    assert report["retry"] == [200, report["text"][1]]
    for key, status, code in (("conflict", 409, "supplement_conflict"), ("foreign_attempt", 403, "agent_scope"),
                              ("foreign_preview", 422, "invalid_reference")):
        assert report[key][0] == status and report[key][1]["error"]["code"] == code, report[key]
    events = []
    for kind in ("text", "image", "section"):
        status, event = report[kind]
        assert status == 201 and event["attempt_id"] == attempt_id and event["preview_id"] == candidate_id
        events.append(event)
    session_events = fixture.reply(api.get(f"{root}/events?after={events[0]['id'] - 1}"))
    assert [event for event in session_events if event["kind"] == "supplement"] == events
    foreign_events = fixture.reply(api.get(f"/v1/sessions/{foreign['session_id']}/events?after=0"))
    assert not any(event["kind"] == "supplement" for event in foreign_events)
    raster = supp.asset(api, events[1], "image/png")
    section = json.loads(supp.asset(api, events[2], "application/json"))
    assert section["result"]["status"] == "intersected"
    assert section["result"]["plane"]["origin"] == [0, 18, 0]
    assert section["result"]["plane"]["normal"] == [0, -1, 0]
    assert section["result"]["plane"]["units"] == "mm"
    wall, = (edge for edge in section["result"]["edges"] if edge["geometry_type"] == "LINE"
             and all(abs(x - 21.5) < 1e-7 and abs(y - 18) < 1e-7
                     for x, y, _ in (edge["start_mm"], edge["end_mm"])))
    assert abs(wall["length_mm"] - 2.4) < 1e-7
    expect(group.locator("li")).to_have_count(3)
    expect(group.get_by_text(TEXT, exact=True)).to_be_visible()
    image = group.get_by_role("img", name=IMAGE)
    image.scroll_into_view_if_needed()
    expect(image).to_have_js_property("complete", True)
    assert image.evaluate("(img) => img.naturalWidth") > 0
    group.get_by_role("button", name=SECTION, exact=True).click()
    supp.check_section(page, candidate, section)
    page.wait_for_function("hash => window.archiveDigests.includes(hash)", arg=events[2]["payload"]["material"]["asset"]["sha256"])
    page.reload()
    supp.check_section(page, candidate, section)
    page.screenshot(path=args.output / "production-managed-supplements.png", animations="disabled")

    assert fixture.reply(api.get(root))["current_preview_id"] == candidate_id
    assert fixture.reply(api.get("/v1/releases"))["items"] == []
    rejection(api, f"{root}/releases", request_for(sliced, "1.0.0"), "release_source_unrecorded")
    confirmed_candidate = confirm(page, api, slice_job(page, api, candidate_id, 2))
    release = publish(page, "1.0.0", 201)
    source = source_digests(api, candidate_id)
    assert release["binding"]["selection"] == request_for(confirmed_candidate, "1.0.0")
    assert release["binding"]["source_commit_id"] == candidate["source_commit_id"]
    assert release["binding"]["cad_identity"] == source["cad_identity"]
    assert release["binding"]["source_bundle_sha256"] == source["source_bundle_sha256"]
    assert release["binding"]["approval"]["manifest_sha256"] == source["manifest_sha256"]
    assert release["binding"]["approval"]["model_stl_sha256"] == source["model_stl_sha256"]
    data = download(page, publish_ui(page), args.output, release)
    candidate_3mf = api.get(f"/v1/slices/{confirmed_candidate['job']['slice_id']}/artifacts/sliced.3mf")
    assert candidate_3mf.ok and data == candidate_3mf.body()
    assert sha256(data).hexdigest() == release["binding"]["model_3mf"]["sha256"]
    assert_old_archive(api, public_b, models, sliced, item, original)
    page.screenshot(path=args.output / "production-confirmed-release.png", animations="disabled")

    next_attempt = fixture.reply(api.post(f"{root}/attempts", data={
        "expected_input_revision": attempt["input_revision"], "base_preview_id": candidate_id,
        "goal": "验收旧 Agent 写入围栏",
    }), 201)
    (workspace / "check-stale-supplements").touch()
    stale = wait_for("foreign revision was not rejected", lambda: json_file(workspace / "stale-supplement.json"))
    assert stale[0] == 409 and stale[1]["error"]["code"] == "stale_attempt"
    wait_for("probe container did not exit", lambda: upgraded.inspect_agent(attempt_id) is None)
    assert not any(event["kind"] == "supplement"
                   for event in fixture.reply(api.get(f"{root}/events?after={events[-1]['id']}")))
    fixture.reply(api.post(f"/v1/attempts/{next_attempt['id']}/finish",
                           data={"input_revision": next_attempt["input_revision"], "outcome": "completed"}))
    assert candidate == fixture.reply(api.get(f"/v1/previews/{candidate_id}"))
    assert candidate_assets == supp.verify_model_assets(api, candidate)
    assert_old_archive(api, public_b, models, sliced, item, original)
    page.context.close()

    upgraded.stop()
    url = upgraded.start("production-restart")
    replay, api = open_page(browser, url, sid)
    replay.get_by_role("button", name="项目版本历史", exact=True).click()
    history = replay.get_by_role("region", name="项目版本历史", exact=True)
    expect(history.locator(f'.preview-materials[data-preview-id="{public_b["id"]}"]')).to_have_count(0)
    history.get_by_role("button", name=SECTION, exact=True).click()
    supp.check_section(replay, candidate, section)
    row = history.locator(f'[data-release-id="{release["id"]}"]')
    assert download(replay, row, args.output, release) == data
    assert supp.asset(api, events[1], "image/png") == raster
    assert fixture.reply(api.get(f"{root}/messages")) == [message]
    assert_old_archive(api, public_b, models, sliced, item, original)
    assert sha256(database(old.data).read_bytes()).hexdigest() == digest
    return {
        "browser": browser.version, "api_backup": {"from_schema": old_version, "to_schema": version,
            "original_sha256": digest, "identical_existing_tables": sorted(old_rows)},
        "agent": {**mounts, "attempt_id": attempt_id, "preview_id": candidate_id, "input_revision": attempt["input_revision"],
            "created": {event["payload"]["material"]["kind"]: event["id"] for event in events},
            "idempotent_retry": 200, "conflict": 409, "wrong_attempt": 403, "wrong_session_preview": 422, "stale": 409},
        "candidate_cad_identity": candidate["cad_identity"], "candidate_model_digests": candidate_assets,
        "section": {**section["result"]["plane"], "brep_sha256": section["result"]["brep"]["sha256"],
                    "recess_wall_mm": wall["length_mm"]},
        "published_candidate": release,
        "published_source_identity": source,
        "published_3mf_download_sha256": sha256(data).hexdigest(),
        "unchanged_queue_id": item["id"],
        "preserved_message_id": message["id"],
        "original": {"preview_id": public_b["id"], "slice_id": sliced["job"]["slice_id"], "queue": item["id"],
                     "digests": {name: sha256(data).hexdigest() for name, data in original.items()}},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-api", type=Path, required=True, help="Genuine schema 5 marker-api from production #44")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch-parent", type=Path, help="Short directory shared with the Docker daemon")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="marker-supp-", dir=args.scratch_parent) as directory, sync_playwright() as pw:
        root = Path(directory)
        source = root / "v5"
        default_web = fixture.ROOT / "web" / "dist"
        old = Deployment(source, args.output, [args.baseline_api.resolve(), "--data-dir", source, "--bind", "127.0.0.1:0",
            "--web-dir", os.environ.get("MARKER_WEB_DIR", default_web), "--cad-python", os.environ["MARKER_CAD_PYTHON"],
            "--agent-image", os.environ["MARKER_AGENT_IMAGE"], "--docker-socket", os.environ.get("MARKER_DOCKER_SOCKET", "/var/run/docker.sock"),
            "--bambu-studio", os.environ["BAMBU_STUDIO"], "--bambu-profiles", os.environ["BAMBU_PROFILES"]])
        upgraded = Deployment(root / "v7", args.output)
        browser = pw.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        try:
            result = scenario(browser, args, old, upgraded)
            (args.output / "production-managed-supplements.json").write_text(json.dumps(result, indent=2) + "\n")
        except Exception:
            for index, context in enumerate(browser.contexts):
                if context.pages:
                    context.pages[0].screenshot(path=args.output / f"failure-{index}.png", timeout=8000)
            raise
        finally:
            browser.close()
            old.stop()
            upgraded.stop()


if __name__ == "__main__":
    main()

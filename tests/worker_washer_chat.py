"""Run via cargo test --test worker_washer_chat -- --ignored --nocapture.

Only the Rust test's installed recipes are used to seed the two synthetic archives.
The production edit runs through the composer, API, worker-entrypoint and cad-agent.
"""
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

import http_contract as http
from first_project_parameters_browser import history_item
from message_source_dialogue_browser import assert_dispatch, composer_send, download_archive, wait_attempt


def history(c, recipes):
    req = c.request
    sid = req("POST", "/v1/projects", dict(submission_id=str(uuid4()), start={"kind": "blank"}), 201)["default_session_id"]
    root = "/v1/sessions/" + sid
    parent = None
    for revision, files in enumerate(recipes):
        session = req("GET", root)
        job = dict(files=files)
        if parent:
            job["base_identity"] = parent["cad_identity"]
        else:
            job["root_identity"] = dict(model_uid=session["model_uid"], part_id="square-washer", version="v1")
        snapshot = subprocess.run([sys.executable, "-B", "-m", "cad_samples.source_runner"],
                                  input=json.dumps(job).encode(), stdout=subprocess.PIPE, check=True,
                                  timeout=45, cwd=http.ROOT).stdout
        attempt = c.start(session, revision, parent and parent["id"])
        parent = req("POST", f"/v1/attempts/{attempt['id']}/previews", dict(
            input_revision=revision + 1, complete=True, snapshot=json.loads(snapshot)), 201)
    return root, req("GET", root + "/previews")


def select(page, token, base):
    # The production Web attaches the selected source context only in an
    # unlocked tab. No model service runs, and there is no external endpoint.
    page.get_by_role("button", name="模型设置", exact=True).click()
    dialog = page.get_by_role("dialog", name="模型设置")
    dialog.get_by_label("工作台访问口令").fill(token)
    dialog.get_by_role("button", name="解锁").click()
    dialog.get_by_label("API Base URL").fill("https://127.0.0.1:1/offline")
    dialog.get_by_label("模型 ID").fill("offline-only")
    dialog.get_by_label("API Key").fill("synthetic")
    dialog.get_by_role("button", name="保存设置").click()
    expect(dialog.get_by_text("API Key · 已配置", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="关闭").click()
    history_item(page, base).locator("button.preview-card").click()
    expect(page.locator(f'[role="tab"][aria-controls="viewer-model-{base["id"]}"]')).to_have_attribute("aria-selected", "true")


def check(c, page, root, previews, token):
    req = c.request
    base, current = previews
    sid = base["session_id"]
    path = root + "/messages"

    def jobs():
        with sqlite3.connect((c.data_dir / "state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
            return db.execute("SELECT attempt_id,kind,state FROM remote_worker_jobs").fetchall()

    page.goto("/?session=" + sid)
    select(page, token, base)
    originals = [download_archive(page, p)[0] for p in previews]
    questions = []
    ask_id = None
    for text, need in [
        ("孔径改为 8 mm，厚度改为 5 mm", "source_washer_command"),
        ("8 mm", "source_washer_command"),
        ("把孔径改大一点", "source_washer_diameter"),
        ("8.25 mm", "source_washer_command"),
        ("把孔径改小一点", "source_washer_diameter"),
    ]:
        prompt, question = composer_send(page, sid, text)
        assert prompt["source_context"].get("clarification_of") == ask_id
        ask_id = assert_dispatch(question, base)
        ask = wait_attempt(page, ask_id, "awaiting_input", timeout=10)
        clarification = ask["source_dialogue"]["clarification"]
        assert clarification["need"] == need
        questions.append(question)
        expect(page.locator(".conversation-reply")).to_have_count(len(questions))
        expect(page.locator(".conversation-reply").last).to_contain_text(clarification["message"])
        assert req("GET", root)["current_preview_id"] == current["id"] and jobs() == []
    assert req("GET", root + "/previews") == previews

    # A reply cannot follow focus to a different base, commit or revision.
    ctx = dict(prompt["source_context"], clarification_of=ask_id, expected_input_revision=ask["input_revision"])
    reply = dict(submission_id=str(uuid4()), text="8 mm", attachments=[])
    c.reject("POST", path, dict(reply, source_context=dict(ctx, source_commit_id=current["source_commit_id"])),
             "source_target_mismatch", 422)
    c.reject("POST", path, dict(reply, source_context=dict(ctx, base_preview_id=current["id"],
             source_commit_id=current["source_commit_id"])), "source_clarification_stale")
    c.reject("POST", path, dict(reply, source_context=dict(ctx, expected_input_revision=2)), "revision_conflict")
    assert req("GET", path) == questions and jobs() == []

    payload, receipt = composer_send(page, sid, "8.00 毫米")
    assert payload["source_context"] == ctx
    aid = assert_dispatch(receipt, base)
    assert req("POST", path, payload) == receipt
    assert jobs() == [(aid, "washer_hole", "queued")]
    goal = json.loads(req("GET", "/v1/attempts/" + aid)["goal"])
    assert goal["source_commit_id"] == base["source_commit_id"]
    assert goal["edits"] == [dict(kind="replace", path="dimensions.py",
                                  before="HOLE_DIAMETER_MM = 8.8\n", after="HOLE_DIAMETER_MM = 8\n")]
    worker = subprocess.Popen([sys.executable, "deploy/worker-entrypoint.py", "--api", c.url,
                               "--work-dir", str(Path(c.temp.name) / "worker"), "--producer-dir", str(http.ROOT),
                               "--cad-agent", str(http.BIN_DIR / "cad-agent"), "--python", sys.executable,
                               "--poll-seconds", "0.1"], cwd=http.ROOT)
    c.processes.append(worker)
    wait_attempt(page, aid, "completed", timeout=60)
    deadline = time.monotonic() + 10
    while jobs() != [(aid, "washer_hole", "settled")]:
        assert worker.poll() is None and time.monotonic() < deadline
        page.wait_for_timeout(100)
    assert req("POST", path, prompt) == question and req("POST", path, payload) == receipt
    assert req("GET", path) == [*questions, receipt]
    first, second, child = req("GET", root + "/previews")
    assert [download_archive(page, p)[0] for p in (first, second)] == originals
    assert child["base_preview_id"] == base["id"] and child["attempt_id"] == aid
    assert child["parameters"] == dict(base["parameters"], hole_diameter_mm=8)
    source = req("GET", f"/v1/previews/{child['id']}/source-version")["source"]
    assert source["parent_commit_id"] == base["source_commit_id"] != current["source_commit_id"]
    expect(page.locator(".sent-message").filter(has_text=payload["text"]).locator("button.preview-card")).to_be_visible(timeout=10000)
    _, bodies = download_archive(page, child)
    diff = json.loads(bodies["diff/diff.json"])
    assert diff["before"] == first["cad_identity"] and diff["after"] == child["cad_identity"]
    change, = diff["changes"]
    assert change["regions"]["removed"] is None
    added = math.pi * (4.4**2 - 4**2) * 4
    assert math.isclose(change["regions"]["added"]["volume_mm3"], added, abs_tol=1e-7)
    import cadquery as cq
    for name, volume in (("model.brep", 6400 - math.pi * 4**2 * 4), ("diff/added/model.brep", added)):
        local = Path(c.temp.name) / "readback.brep"
        local.write_bytes(bodies[name])
        shape = cq.Shape.importBrep(str(local))
        assert shape.isValid() and len(shape.Solids()) == 1 and math.isclose(shape.Volume(), volume, abs_tol=1e-7)
    print("PASS: historical Ø8.8 → Ø8, current Ø10.2 untouched", source["parent_commit_id"],
          child["source_commit_id"], len(bodies), "artifacts,", added, "mm³ added")


if __name__ == "__main__":
    http.BIN_DIR = Path(sys.argv[1]).resolve().parent
    with tempfile.TemporaryDirectory() as tmp:
        token = uuid4().hex
        access = Path(tmp) / "access"
        access.write_text(token)
        access.chmod(0o600)
        client = http.HttpContract("runTest")
        try:
            # Seed public history with the fixture API. The production Worker
            # API never needs to permit arbitrary attempt or preview writes.
            client.setUp()
            root, previews = history(client, json.load(sys.stdin))
            client.stop_all()
            client.processes.clear()
            client.api_args = ("--single-worker", "--web-dir", str(http.ROOT / "web/dist"), "--cad-python", sys.executable)
            os.environ["MARKER_PROVIDER_ACCESS_FILE"] = str(access)
            client.start_api()
            del os.environ["MARKER_PROVIDER_ACCESS_FILE"]
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=shutil.which("chromium"), args=[
                    "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
                    "--no-proxy-server", "--disable-background-networking", "--disable-sync"])
                page = browser.new_page(base_url=client.url, viewport={"width": 1600, "height": 1000})
                page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(client.url + "/") else r.abort())
                check(client, page, root, previews, token)
                browser.close()
        finally:
            client.doCleanups()

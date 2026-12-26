"""Drop a committed 202 from production Web, then retry after an API restart.

Run python3 -B tests/worker_slice_submission_browser.py target/debug web/dist BAMBU_ROOT.
Uses an offline washer decision, the real Worker and local H2C CLI. No device.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import UUID

from playwright.sync_api import expect, sync_playwright

from first_project_parameters_browser import history_item
from m3_slice_http import SlicingHTTP
from project_sessions_http import ROOT, api, submit
from worker_claim_recovery import ENTRY, local_page, wait
from worker_project_writes import initial


@contextmanager
def worker(bins, tmp, url, runtime):
    env = dict(PATH=os.environ["PATH"], HOME=str(tmp), MARKER_SLICE_SCRATCH=str(tmp / "slice"),
               MARKER_BAMBU_ROOT=str(runtime), LD_LIBRARY_PATH=os.environ.get("LD_LIBRARY_PATH", ""))
    proc = subprocess.Popen([sys.executable, ENTRY, "--api", url, "--work-dir", tmp / "worker",
                             "--producer-dir", ROOT, "--cad-agent", bins / "cad-agent",
                             "--python", sys.executable, "--poll-seconds", ".1"], cwd=ROOT, env=env)
    try:
        wait(proc, (tmp / "slice/bambu.sock").is_socket, seconds=40)
        yield proc
    finally:
        proc.terminate()
        assert proc.wait(timeout=25) == 0


def prepare(page, preview):
    page.goto("/?session=" + preview["session_id"])
    history_item(page, preview).locator("button.preview-card").click()
    stage = page.locator(".editor-pane[data-focused] .model-stage")
    expect(stage).to_have_attribute("data-state", "ready", timeout=20_000)
    expect(stage.locator(".model-canvas")).to_have_attribute("data-preview-id", preview["id"])
    chat = page.get_by_role("region", name="对话", exact=True)
    if not chat.is_visible():
        page.locator(".tool-rail.rail-left").get_by_role("button", name="对话", exact=True).click()
    chat.get_by_text("准备切片", exact=True).click()
    expect(chat.get_by_label("归档模型")).to_have_value(preview["id"])
    chat.get_by_label("摆放").select_option("two")
    chat.get_by_role("checkbox", name="启用支撑").uncheck()
    return chat.get_by_role("button", name="审批模型并切片"), chat.locator(".slice-start [role=alert]")


def check(browser, tmp, bins, web, runtime):
    (tmp / "slice").mkdir()
    os.environ["MARKER_SLICE_SCRATCH"] = str(tmp / "slice")
    options = ("--single-worker", "--web-dir", web, "--cad-python", sys.executable,
               "--worker-initial-project-decision", ROOT / "tests/fixtures/initial_project_decision.py")
    c = SlicingHTTP("runTest")
    errors, posts, lost = [], [], {}
    with api(bins, tmp / "data", *options) as (get, url), worker(bins, tmp, url, runtime) as proc:
        c.url = url
        sid = get("/v1/projects", submit(start=dict(kind="blank")), 201)["default_session_id"]
        root = "/v1/sessions/" + sid

        def build(message):
            aid = get(root + "/messages", message, 201)["source_dispatch"]["attempt_id"]
            wait(proc, (tmp / "worker/journals" / f"{aid}.json").is_file, seconds=90)
            preview = get(root + "/previews")[-1]
            assert preview["attempt_id"] == aid
            return preview

        old = build(initial())
        new = build(submit(text="孔径改为 8.8 mm", attachments=[], source_context=dict(
            expected_input_revision=old["input_revision"], base_preview_id=old["id"],
            source_commit_id=old["source_commit_id"])))
        assert get(root)["current_preview_id"] == new["id"]
        assert new["artifact"]["sha256"] != old["artifact"]["sha256"]
        page = local_page(browser, url)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("request", lambda r: posts.append(r.post_data_json) if r.method == "POST"
                and r.url.endswith("/slices") else None)
        button, alert = prepare(page, old)

        def drop(route):
            response = route.fetch()
            assert response.status == 202
            lost.update(path=route.request.url.removeprefix(url), response=response.json())
            route.abort("connectionreset")  # No bytes of the 202 reach the page.

        page.route("**/v1/model-approvals/*/slices", drop, times=1)
        button.click()
        expect(alert).to_be_visible()
        body, = posts
        path, accepted = lost["path"], lost["response"]
        assert accepted["submission_id"] == str(UUID(body["submission_id"]))
        assert accepted["presets"] == body["presets"]
        approval = accepted["job"]["approval"]
        assert approval["preview_id"] == old["id"]
        assert approval["manifest_sha256"] == old["snapshot"]["manifest_sha256"]
        result = c.slice_url(accepted)
        assert get(path, body, 202) == accepted
        ready = c.settle(result)
        files = c.check_archive(result, ready, old, approval)
        assert json.loads(files["effective-config.json"])["curr_bed_type"] == body["presets"]["bed"]
        assert len(get(root + "/slices")["items"]) == 1
        print("PASS lost 202 and replay", accepted["job"]["slice_id"], ready["receipt"]["sha256"])

    # Restore the same origin, deliberately leaving the Worker offline.
    with api(bins, tmp / "data", *options, "--bind", url.removeprefix("http://")) as (get, restarted):
        assert restarted == url and not (tmp / "slice/bambu.sock").exists()
        button, alert = prepare(page, old)
        assert posts == [body] and get(result) == ready

        def send():
            with page.expect_response(url + path) as reply:
                button.click()
            return reply.value

        # A different plan must not consume the pending UUID for the original.
        support = page.get_by_role("checkbox", name="启用支撑")
        support.check()
        assert send().status == 503
        changed = posts[-1]
        assert changed["submission_id"] != body["submission_id"]
        assert changed == dict(body, submission_id=changed["submission_id"], enable_support=True)
        support.uncheck()

        def wrong_plan(route):
            response = route.fetch()
            assert response.status == 202 and response.json() == accepted
            wrong = response.json()
            wrong["job"]["plan"]["enable_support"] = True
            route.fulfill(response=response, json=wrong)

        page.route(url + path, wrong_plan, times=1)
        button.click()
        expect(alert).to_contain_text("切片回执与提交的审批或配置不符")
        replay = send()
        assert replay.status == 202 and replay.json() == accepted and posts == [body, changed, body, body]
        expect(alert).to_be_hidden()
        assert get(result) == ready and len(get(root + "/slices")["items"]) == 1
        assert get(path, dict(body, enable_support=True), 409)["error"]["code"] == "slice_submission_conflict"

        # Same approval and identical plan, now explicitly requested again.
        offline = send()
        assert offline.status == 503 and offline.json()["error"]["code"] == "slicer_unavailable"
        fresh = posts[-1]
        assert fresh["submission_id"] not in (body["submission_id"], changed["submission_id"])
        assert fresh == dict(body, submission_id=fresh["submission_id"])
        with worker(bins, tmp, url, runtime):
            second = send()
            assert second.status == 202 and posts == [body, changed, body, body, fresh, fresh]
            other = c.slice_url(second.json())
            assert other != result and get(path, body, 202) == accepted
            again = c.settle(other)
            c.check_archive(other, again, old, approval)
            assert get(result) == ready and len(get(root + "/slices")["items"]) == 2
        assert not errors, errors
        page.close()
        print("PASS matching retry after reload, rejected wrong plan, new explicit job", again["job"]["slice_id"])

    with sqlite3.connect((tmp / "data/state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        for table, count in (("slice_jobs", 2), ("slice_submissions", 2), ("slice_confirmations", 0),
                             ("print_queue", 0), ("local_releases", 0)):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (count,)


if __name__ == "__main__":
    for key in ("OPENAI_API_KEY", "MARKER_PROVIDER_ACCESS_FILE"):
        os.environ.pop(key, None)
    with TemporaryDirectory() as work, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which("chromium"), args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        check(browser, Path(work), *(Path(arg).resolve() for arg in sys.argv[1:]))
        browser.close()

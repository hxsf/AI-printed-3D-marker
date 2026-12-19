"""One production dual-plate job across a lost 202, fresh browser and service restart.

python3 -B tests/worker_slice_recovery_queue_browser.py target/debug web/dist BAMBU_ROOT
Requires a local H2C runtime. Stops at the disposable pending queue.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from uuid import UUID

from playwright.sync_api import expect, sync_playwright

from feedback_slice_actions_browser import action_for, plate_button, plate_view
from m4_queue_http import QUEUE, QueueHTTP, sha
from project_sessions_http import ROOT, api, race, submit
from queue_review_browser import result, review, row, verify_view
from single_host_deployment import record_web_crypto
from worker_claim_recovery import local_page, wait
from worker_h2c_browser import button, click_post
from worker_project_writes import initial
from worker_slice_submission_browser import prepare, worker


def pending(page):
    return page.evaluate("""() => Object.keys(sessionStorage).filter(k => k.startsWith('slice-submit-v1:'))
                            .map(k => sessionStorage.getItem(k))""")


def stored(page):
    return page.evaluate("""() => JSON.parse(localStorage.getItem('marker-workbench/slice-jobs-v1') || '[]')
                            .map(job => [job.sliceId, job.previewId])""")


def card(page, job):
    cards = page.locator(".slice-conversation button.preview-card")
    expect(cards).to_have_count(1, timeout=15_000)
    expect(cards).to_have_attribute("data-slice-id", job["slice_id"])
    expect(cards).to_have_attribute("data-preview-id", job["approval"]["preview_id"])
    return cards


def check_dual(c, old, accepted, ready):
    path = c.slice_url(accepted)
    job = accepted["job"]
    assert ready["job"] == job
    files = c.check_archive(path, ready, old, job["approval"])
    files["receipt.json"] = c.raw_artifact(path, "receipt.json")
    config = json.loads(files["effective-config.json"])
    assert config["curr_bed_type"] == accepted["presets"]["bed"]
    assert ready["confirm_with"] == dict(receipt_sha256=sha(files["receipt.json"]),
                                          sliced_3mf_sha256=sha(files["sliced.3mf"]),
                                          plate_gcode_sha256=[sha(files[f"plate_{n}.gcode"]) for n in (1, 2)])
    triangles = c.exact_input_mesh(c.download(old), files["input.3mf"])
    observed = ready["result"]["slicer_observations"]
    assert observed["slicer"] == {"name": "Bambu Studio", "version": "02.09.02.62"}
    assert len(observed["plates"]) == 2
    for plate in observed["plates"]:
        assert plate["triangle_count"] == triangles
        seconds, grams = (plate[k]["value"] for k in ("estimated_seconds", "total_filament_g"))
        assert seconds > 0 and grams > 0
        print("PASS H2C", plate["plate"], plate["orientation"], triangles, "triangles", seconds, "s", grams, "g")
    print("PASS frozen dual archive", job["slice_id"], ready["confirm_with"])
    return files


def queue_once(page, c, old, ready, files, actions):
    job, path = ready["job"], c.slice_url(ready)
    case = dict(reference=dict(sliceId=job["slice_id"]), preview=old, artifacts=ready["result"]["artifacts"])
    panel = page.get_by_role("region", name="切片结果", exact=True)
    assert not actions and c.request("GET", QUEUE)["items"] == []
    for n in (1, 2):
        with page.expect_response(lambda r: r.url.endswith("/feedback-actions") and
                                  r.request.post_data_json["action"] == action_for(case, n), timeout=30_000) as sent:
            if n == 1:
                card(page, job).click()
            else:
                plate_button(page, n).click()
        assert sent.value.ok
        plate_view(page, case, n)
    assert actions == [action_for(case, n) for n in (1, 2)]
    expect(button(panel, "确认此切片结果")).to_be_enabled()
    expect(button(panel, "加入本机待打印队列")).to_be_disabled()
    confirmation = click_post(page, panel, "确认此切片结果", path + "/confirm").json()
    selection = c.selection(ready, confirmation["id"])
    item = click_post(page, panel, "加入本机待打印队列", QUEUE, 201).json()
    c.check_binding(item, old, job["approval"], ready, selection)
    assert c.request("GET", QUEUE)["items"] == [item]
    c.checked_downloads(item, files)
    row = page.locator("[data-queue-id]")
    expect(row).to_have_count(1)
    expect(row).to_have_attribute("data-queue-id", item["id"])
    expect(row).to_contain_text("待打印")
    review(page, item, 2)
    verify_view(page, item, 2)
    assert actions == [action_for(case, n) for n in (1, 2)]
    print("PASS explicit verified plate actions, one pending queue entry, read-only plate 2", item["id"])
    return item


def check_lost_actions(browser, data, bins, web, sid, job):
    """Start from the ready, still unconfirmed snapshot. Never run a second slice."""
    with api(bins, data, "--single-worker", "--web-dir", web, "--cad-python", sys.executable) as (get, url):
        page = local_page(browser, url)
        record_web_crypto(page.context)
        path = "/v1/slices/" + job["slice_id"]
        writes, errors = [], []
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto("/?session=" + sid)
        with page.expect_response("**/feedback-actions"):
            card(page, job).click()
        panel = result(page)
        confirm = button(panel, "确认此切片结果")
        join = button(panel, "加入本机待打印队列")
        expect(confirm).to_be_enabled()
        expect(join).to_be_disabled()
        assert get(path)["confirmation"] is None and get(QUEUE)["items"] == []
        writes.clear()

        def disconnect(target, control, status=None):
            replies = []

            def cut(route):
                if status:
                    response = route.fetch()
                    replies.append((response.status, response.json()))
                route.abort("connectionreset")

            page.route(url + target, cut, times=1)
            with page.expect_event("requestfailed", predicate=lambda r: r.url == url + target):
                control.click()
            if status:
                (code, receipt), = replies
                assert code == status
                return receipt

        # A failed transmission cannot be treated as success just because a
        # read returned 200. The matching state change must have happened.
        warning = page.get_by_text("未收到操作回执，请核对最新状态。", exact=True)
        disconnect(path + "/confirm", confirm)
        expect(warning).to_be_visible()
        expect(confirm).to_be_enabled()
        assert get(path)["confirmation"] is None
        confirmed = disconnect(path + "/confirm", confirm, 200)
        expect(join).to_be_enabled()
        expect(panel.get_by_role("alert")).to_have_count(0)
        assert get(path)["confirmation"] == confirmed
        disconnect(QUEUE, join)
        expect(warning).to_be_visible()
        expect(join).to_be_enabled()
        assert get(QUEUE)["items"] == []
        item = disconnect(QUEUE, join, 201)
        expect(button(panel, "查看待打印队列")).to_be_enabled()
        expect(panel.get_by_role("alert")).to_have_count(0)
        assert get(QUEUE)["items"] == [item] and item["binding"]["selection"]["confirmation_id"] == confirmed["id"]
        button(panel, "查看待打印队列").click()
        entry = row(page, item)
        cancel = QUEUE + "/" + item["id"] + "/cancel"
        disconnect(cancel, button(entry, "取消待打印"))
        expect(warning).to_be_visible()
        expect(entry).to_contain_text("待打印")
        assert get(QUEUE)["items"] == [item]
        cancelled = disconnect(cancel, button(entry, "取消待打印"), 200)
        expect(entry).to_contain_text("已取消")
        expect(panel).to_contain_text("· 已取消")
        expect(join).to_have_count(0)
        expect(warning).to_have_count(0)
        expect(page.get_by_role("region", name="本机待打印队列").get_by_role("alert")).to_have_count(0)
        assert get(QUEUE)["items"] == [cancelled] and cancelled["id"] == item["id"]
        assert writes == [url + path + "/confirm"] * 2 + [url + QUEUE] * 2 + [url + cancel] * 2
        assert not errors
        page.close()
        print("PASS unsent vs lost confirmation, enqueue and cancellation: exact GET recovery, no automatic writes")


def check_queue_status(browser, tmp, bins, web, item):
    # Keep the original pending archive. No Worker or second slice in this copy.
    data = tmp / "queue-copy"
    shutil.copytree(tmp / "data", data)
    with api(bins, data, "--single-worker", "--web-dir", web, "--cad-python", sys.executable) as (get, url):
        page = local_page(browser, url)
        record_web_crypto(page.context)
        writes, errors = [], []
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        page.on("pageerror", lambda error: errors.append(str(error)))
        binding = item["binding"]
        sid = binding["session_id"]
        project, = get("/v1/projects")["items"]
        assert project["default_session_id"] == sid
        sibling = get(f"/v1/projects/{project['project_id']}/sessions", submit(), 201)["session_id"]
        slice_id = binding["selection"]["slice_id"]
        page.goto("/?session=" + sid)
        with page.expect_response("**/feedback-actions") as opened:
            page.locator(f'button[data-slice-id="{slice_id}"]').click()
        assert opened.value.ok and writes == [opened.value.url]
        writes.clear()
        panel = result(page)
        entry = row(page, item)
        join = button(panel, "加入本机待打印队列")

        def status(label):
            text = f"#{item['sequence']} · {label}"
            expect(panel).to_contain_text("队列 " + text)
            expect(entry).to_contain_text(text)
            expect(join).to_have_count(0)

        expect(join).to_have_count(0)
        button(panel, "查看待打印队列").click()
        status("待打印")
        refresh = button(page, "刷新队列")
        page.route("**/v1/print-queue?*", lambda r: r.abort("failed"), times=1)
        refresh.click()
        expect(panel).to_contain_text("无法核对队列")
        expect(panel).not_to_contain_text("· 待打印")
        expect(join).to_have_count(0)
        button(panel, "重试").click()
        status("待打印")

        # Corrupt just the 3MF. The displayed plate is still healthy.
        path = f"/v1/slices/{slice_id}/artifacts/sliced.3mf"
        original = get(path, raw=True)
        with closing(sqlite3.connect(data / "state.sqlite3")) as db:
            trigger, = db.execute("SELECT sql FROM sqlite_master WHERE name='immutable_slice_artifact_update'").fetchone()
            for content, label in ((original[:-1], "归档异常"), (original, "待打印")):
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("DROP TRIGGER immutable_slice_artifact_update")
                    db.execute("UPDATE slice_artifacts SET content=? WHERE slice_id=? AND name='sliced.3mf'",
                               (content, slice_id))
                    db.execute(trigger)
                refresh.click()
                status(label)
        assert not writes
        # Deliver the old pending GET after cancellation even if the consumer
        # has aborted. A stale page may not repopulate either panel.
        page.evaluate("""() => {
            const fetch = window.fetch.bind(window)
            window.fetch = (url, options) => String(url).startsWith('/v1/print-queue?')
              ? fetch(url, {...options, signal: undefined}) : fetch(url, options)
        }""")
        held = []
        page.route("**/v1/print-queue?*", lambda r: held.append((r, r.fetch())), times=1)
        with page.expect_request("**/v1/print-queue?*"):
            refresh.click()
        expect(panel).to_contain_text("正在核对队列")
        expect(join).to_have_count(0)
        refresh.click()
        status("待打印")
        cancel = QUEUE + "/" + item["id"] + "/cancel"
        cancelled = click_post(page, entry, "取消待打印", cancel).json()
        assert cancelled["state"] == "cancelled" and writes == [url + cancel]
        writes.clear()
        status("已取消")
        (route, reply), = held
        assert reply.json()["items"] == [item]
        # A stale response must also lose after leaving and returning to the
        # original workspace. The global queue is not a session slice history.
        page.locator(f'[data-session="{sibling}"]').click()
        expect(page.get_by_text("暂无对话记录", exact=True)).to_be_visible()
        expect(page.locator(".slice-actions")).to_have_count(0)
        expect(page.locator(".slice-conversation button.preview-card")).to_have_count(0)
        page.locator(f'[data-session="{sid}"]').click()
        status("已取消")
        with page.expect_response(route.request.url):
            route.fulfill(response=reply)
        status("已取消")
        refresh.click()
        status("已取消")
        page.reload()
        status("已取消")
        review(page, item, 2)
        verify_view(page, cancelled, 2)
        status("已取消")
        assert not writes and not errors and get(QUEUE)["items"] == [cancelled]
        page.close()
        print("PASS read-only recovery, unavailable queue, 3MF damage, cancellation, late page after session switch, reload and plate 2 review")


def check(browser, tmp, bins, web, runtime):
    (tmp / "slice").mkdir()
    os.environ["MARKER_SLICE_SCRATCH"] = str(tmp / "slice")
    options = ("--single-worker", "--web-dir", web, "--cad-python", sys.executable,
               "--worker-initial-project-decision", ROOT / "tests/fixtures/initial_project_decision.py")
    c = QueueHTTP("runTest")
    errors, posts, watches, actions, lost = [], [], [], [], {}

    def track(request):
        if request.method == "POST":
            if request.url.endswith("/slices"):
                posts.append(request.post_data_json)
            elif request.url.endswith("/feedback-actions"):
                action = request.post_data_json["action"]
                if action["kind"] == "slice_plate_opened":
                    actions.append(action)

    with api(bins, tmp / "data", *options) as (get, url), worker(bins, tmp, url, runtime) as proc:
        c.url = url
        project = get("/v1/projects", submit(start=dict(kind="blank")), 201)
        sid = project["default_session_id"]
        root = "/v1/sessions/" + sid

        def build(message):
            aid = get(root + "/messages", message, 201)["source_dispatch"]["attempt_id"]
            wait(proc, (tmp / "worker/journals" / f"{aid}.json").is_file, seconds=90)
            preview = get(root + "/previews")[-1]
            assert preview["attempt_id"] == aid
            return preview

        old = build(initial())
        newer = build(submit(text="孔径改为 8.8 mm", attachments=[], source_context=dict(
            expected_input_revision=old["input_revision"], base_preview_id=old["id"],
            source_commit_id=old["source_commit_id"])))
        assert get(root)["current_preview_id"] == newer["id"] and old["artifact"] != newer["artifact"]
        page = local_page(browser, url)
        record_web_crypto(page.context)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("request", track)
        send, alert = prepare(page, old)
        observer = browser.new_context(base_url=url, viewport={"width": 1600, "height": 1000})
        assert observer.storage_state() == {"cookies": [], "origins": []}

        def readonly(route):
            r = route.request
            if r.method == "GET" and r.url.startswith(url + "/"):
                watches.append(r.url)
                return route.continue_()
            errors.append((r.method, r.url))
            route.abort()

        observer.route("**/*", readonly)
        fresh = observer.new_page()
        fresh.on("pageerror", lambda e: errors.append(str(e)))

        def drop(route):
            response = route.fetch()
            lost.update(path=route.request.url.removeprefix(url), status=response.status, response=response.json())
            route.abort("connectionreset")

        page.route("**/v1/model-approvals/*/slices", drop, times=1)
        send.click()
        expect(alert).to_be_visible(timeout=12_000)
        assert lost["status"] == 202, lost
        body, = posts
        path, accepted = lost["path"], lost["response"]
        job, key = accepted["job"], accepted["submission_id"]
        approval = job["approval"]
        assert key == str(UUID(body["submission_id"])) and body["presets"] == accepted["presets"]
        assert approval["preview_id"] == old["id"] and approval["manifest_sha256"] == old["snapshot"]["manifest_sha256"]
        assert pending(page) == [key] and not stored(page)
        fresh.goto("/?session=" + sid)
        visible = card(fresh, job)
        print("PASS lost 202", key, "fresh card", visible.inner_text().replace("\n", " "), "old", old["id"],
              "newer", newer["id"])
        assert race(get, [(path, body)] * 8) == [(202, accepted)] * 8
        assert get(path, dict(body, enable_support=True), 409)["error"]["code"] == "slice_submission_conflict"
        result = c.slice_url(accepted)
        ready = c.settle(result)
        files = check_dual(c, old, accepted, ready)
        expect(visible).to_contain_text("已完成", timeout=15_000)
        assert any("/slice-jobs?" in request for request in watches)
        assert not pending(fresh) and not stored(fresh)
        assert not errors and not actions and posts == [body] and pending(page) == [key]
        assert get(root + "/slice-jobs")["items"][0]["slice_id"] == job["slice_id"]
        assert len(get(root + "/slices")["items"]) == 1 and not get(QUEUE)["items"]
        observer.close()
        print("PASS fresh context GET only, 8 identical replays, changed plan rejected, no automatic resubmission")

    # Copy the closed API's ready archive before any confirmation or queue writes.
    unconfirmed = shutil.copytree(tmp / "data", tmp / "unconfirmed")
    # Same browser tab, same origin. No live Worker can hide a second dispatch.
    with api(bins, tmp / "data", *options, "--bind", url.removeprefix("http://")) as (get, restarted):
        assert restarted == url and not (tmp / "slice/bambu.sock").exists()
        send, alert = prepare(page, old)
        expect(card(page, job)).to_contain_text("已完成")
        assert posts == [body] and not stored(page) and pending(page) == [key]
        with page.expect_response(url + path) as response:
            send.click()
        assert response.value.status == 202 and response.value.json() == accepted
        expect(alert).to_be_hidden()
        page.wait_for_function("() => JSON.parse(localStorage.getItem('marker-workbench/slice-jobs-v1') || '[]').length === 1")
        assert stored(page) == [[job["slice_id"], old["id"]]] and not pending(page)
        assert posts == [body, body] and get(result) == ready and get(root)["current_preview_id"] == newer["id"]
        expect(card(page, job)).to_contain_text("已完成")
        print("PASS explicit retry on original tab restored only the same receipt after API restart, Worker offline")
        item = queue_once(page, c, old, ready, files, actions)
        assert not errors and posts == [body, body]
        page.close()

    with sqlite3.connect((tmp / "data/state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        for table in ("model_approvals", "slice_jobs", "slice_submissions", "slice_confirmations", "print_queue"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (1,), table
        assert db.execute("SELECT id, cancelled_at FROM print_queue").fetchall() == [(item["id"], None)]
        assert db.execute("SELECT count(*) FROM local_releases").fetchone() == (0,)
        print("PASS one approval, job, submission, confirmation and pending item, zero releases")
    check_queue_status(browser, tmp, bins, web, item)
    check_lost_actions(browser, unconfirmed, bins, web, sid, job)


if __name__ == "__main__":
    for name in ("OPENAI_API_KEY", "MARKER_PROVIDER_ACCESS_FILE"):
        os.environ.pop(name, None)
    with TemporaryDirectory() as work, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which("chromium"), args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--disable-background-networking", "--disable-sync"])
        try:
            check(browser, Path(work), *(Path(arg).resolve() for arg in sys.argv[1:]))
        finally:
            browser.close()

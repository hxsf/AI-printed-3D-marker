"""Exercise lost HTTP replies through two real Workbench projects and the installed Worker.

Run python3 tests/worker_claim_recovery.py target/debug web/dist after building both
binaries and the production web. Uses Chromium, CadQuery and a local HTTPS fixture.
"""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from cad_snapshot_contract import bundle
from project_sessions_http import ROOT, snapshots
from worker_h2c_browser import button, click_post
from worker_provider_recovery import api, provider


CLAIM = "/v1/worker/jobs/claim"
ENTRY = ROOT / "deploy/worker-entrypoint.py"


def local_page(browser, url):
    page = browser.new_page(base_url=url, viewport={"width": 1550, "height": 1000})
    page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
    return page


def submit(browser, url, tmp, name):
    page = local_page(browser, url)
    page.goto("/")
    button(page, "新建项目").click()
    dialog = page.get_by_role("dialog", name="新建项目")
    dialog.get_by_label("项目名称").fill(name)
    project = click_post(page, dialog, "创建项目", "/v1/projects", 201).json()
    sid = project["default_session_id"]
    button(page, "模型设置").click()
    settings = page.get_by_role("dialog", name="模型设置")
    settings.get_by_label("工作台访问口令").fill((tmp / "fixture-access").read_text())
    click_post(page, settings, "解锁", "/v1/provider")
    expect(settings.get_by_label("API Base URL")).to_have_value(re.compile("^https://127.0.0.1:"))
    button(settings, "关闭").click()
    page.get_by_role("textbox", name="对话草稿").fill(name)
    reply = click_post(page, page, "发送消息", f"/v1/sessions/{sid}/messages", 201).json()
    assert reply["source_dispatch"]["status"] == "accepted"
    page.close()
    return sid, reply["source_dispatch"]["attempt_id"]


@contextmanager
def disconnect(url, target, active, *, before=False):
    """Cut the connection at the target, then stay offline until the Worker stops."""
    origin = urlsplit(url)
    dropped = Event()
    record = {}

    class Handler(BaseHTTPRequestHandler):
        def handle_request(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if dropped.is_set():
                return
            if before and self.path.endswith("/confirm"):
                record["original_reservation"] = active.read_bytes()
            if self.path == target:
                record["journal_at_request"] = json.loads(active.read_bytes()) if active.is_file() else None
            if before and self.path == target:
                dropped.set()
                return
            upstream = HTTPConnection(origin.hostname, origin.port, timeout=20)
            headers = {key: value for key, value in self.headers.items()
                       if key.lower() in ("content-type", "x-marker-worker-id")}
            try:
                upstream.request(self.command, self.path, body, headers)
                reply = upstream.getresponse()
                data = reply.read()
            finally:
                upstream.close()
            if self.path == target:
                record.update(status=reply.status, request=json.loads(body), response=json.loads(data))
                dropped.set()
                return  # The API already committed. No HTTP bytes reach the Worker.
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.getheader("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = handle_request

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(.05,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", dropped, record
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def worker(bins, tmp, url):
    log = tmp / "worker.log"
    with log.open("a") as out:
        proc = subprocess.Popen([sys.executable, ENTRY, "--api", url, "--work-dir", tmp / "worker",
                                 "--producer-dir", ROOT, "--cad-agent", bins / "cad-agent",
                                 "--python", sys.executable, "--poll-seconds", ".1"],
                                env=dict(PATH=os.environ["PATH"], HOME=str(tmp)), cwd=ROOT, stdout=out)
        try:
            yield proc
        finally:
            proc.terminate()
            assert proc.wait(timeout=20) == 0, log.read_text()


def wait(proc, test, seconds=15):
    deadline = time.monotonic() + seconds
    while not test():
        assert proc.poll() is None and time.monotonic() < deadline, test
        time.sleep(.05)


def jobs(tmp):
    with sqlite3.connect((tmp / "data/state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        return db.execute("SELECT attempt_id,state FROM remote_worker_jobs ORDER BY rowid").fetchall()


def events(tmp):
    log = tmp / "worker.log"
    return [json.loads(s) for s in log.read_text().splitlines()] if log.is_file() else []


def lose_exchange(bins, tmp, url, target, *, before=False):
    start = len(events(tmp))
    active = tmp / "worker/active.json"
    with disconnect(url, target, active, before=before) as (proxy, dropped, record), worker(bins, tmp, proxy) as proc:
        assert dropped.wait(60), events(tmp)
        wait(proc, lambda: any(e.get("code") == "api_unreachable" for e in events(tmp)[start:]))
    return record


def blocked_worker(bins, tmp, url, code):
    start = len(events(tmp))
    with worker(bins, tmp, url) as proc:
        wait(proc, lambda: any(e.get("code") == code for e in events(tmp)[start:]))
    assert not any(e["event"] == "cad_started" for e in events(tmp)[start:])


def readback(browser, get, url, sid, aid):
    (preview, source), = snapshots(get, sid)
    assert preview["attempt_id"] == aid and source["parent_commit_id"] is None
    assert preview["parameters"]["hole_diameter_mm"] == 8
    page = local_page(browser, url)
    page.goto("/?session=" + sid)
    page.get_by_role("article", name="已发送消息").get_by_role("button", name=re.compile("^打开预览 ")).click()
    stage = page.locator(".model-stage:not(.model-mini)")
    expect(stage).to_have_attribute("data-state", "ready", timeout=25_000)
    expect(stage.locator(".model-canvas")).to_have_attribute("data-preview-id", preview["id"])
    expect(stage.locator("canvas")).to_be_visible()
    page.close()
    return source["source_commit_id"]


def check(browser, bins, web, tmp, *, started):
    work = tmp / "worker"
    active = work / "active.json"
    names = ["项目 A · 做一个 40×40×4 mm 方垫片，孔径 8 mm", "项目 B · 做一个 40×40×4 mm 方垫片，孔径 8 mm"]
    with provider(tmp) as (endpoint, calls, _, _), api(bins, web, tmp, endpoint) as (_, get, url):
        (first, a), (second, b) = [submit(browser, url, tmp, name) for name in names]
        assert calls == names and jobs(tmp) == [(a, "queued"), (b, "queued")]
        path = f"/v1/worker/jobs/{a}"
        archive = dict(input_revision=1, complete=True, snapshot=bundle())
        if started:
            # Let the real cad-agent build, then cut the network before it publishes.
            target = f"/v1/attempts/{a}/previews"
        else:
            target = CLAIM
        record = lose_exchange(bins, tmp, url, target, before=started)
        owner = dict(worker_id=json.loads((work / "worker-id.json").read_bytes())["worker_id"])
        assert jobs(tmp) == [(a, "claimed"), (b, "queued")]
        if started:
            assert record["journal_at_request"]["phase"] == "running"
            journal = json.loads(active.read_bytes())
            assert journal["phase"] == "exited" and journal["child_group_exited"]
            assert journal["job"]["id"] == a and journal["job"]["state"] == "claimed"
            assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == [a]
        else:
            assert record["journal_at_request"] is None
            assert record["status"] == 200 and record["response"]["resumed"] is False
            assert record["response"]["job"]["state"] == "reserved" and not active.exists()
            assert not list((work / "attempts").iterdir())
            print("PASS Workbench A+B, first 200 lost before journal, no CAD started")

    if not started:
        with api(bins, web, tmp) as (_, get, url):
            reserved = get(CLAIM, owner)
            assert reserved == dict(job=record["response"]["job"], resumed=True)
            request = dict(owner, input_revision=1, journal_id=str(uuid4()))
            for target, body, error in [
                (CLAIM, dict(worker_id=str(uuid4())), "worker_owner_mismatch"),
                (path + "/confirm", dict(request, worker_id=str(uuid4())), "worker_owner_mismatch"),
                (path + "/confirm", dict(request, input_revision=2), "revision_conflict"),
                (f"/v1/worker/jobs/{b}/confirm", request, "worker_owner_mismatch"),
                (f"/v1/attempts/{b}/events", dict(input_revision=1, message="early"),
                 "worker_confirmation_required"),
                (f"/v1/attempts/{a}/finish", dict(input_revision=1, outcome="failed"),
                 "worker_confirmation_required"),
            ]:
                assert get(target, body, 409)["error"]["code"] == error
            early = get(f"/v1/attempts/{a}/previews", archive, 409, extra={"x-marker-worker-id": owner["worker_id"]})
            assert early["error"]["code"] == "worker_confirmation_required"
            assert get(CLAIM, owner) == reserved
            record = lose_exchange(bins, tmp, url, path + "/confirm")
            journal = json.loads(active.read_bytes())
            assert journal == record["journal_at_request"]
            assert journal["phase"] == "reserved" and journal["job"] == reserved["job"]
            assert record["status"] == 200 and record["response"]["job"]["state"] == "claimed"
            assert record["request"]["journal_id"] == record["response"]["journal_id"] == journal["journal_id"]
            assert not list((work / "attempts").iterdir())
            print("PASS lost confirmation after durable journal and committed grant, zero launches")

    with api(bins, web, tmp) as (_, get, url):
        resumed = get(CLAIM, owner)
        assert resumed["resumed"] and resumed["job"]["state"] == "claimed" and resumed["job"]["id"] == a
        assert "journal_id" not in json.dumps(resumed)
        assert get(path + "?worker_id=" + owner["worker_id"]) == {"job": resumed["job"]}
        wrong_owner = get(f"/v1/attempts/{a}/previews", archive, 409, extra={"x-marker-worker-id": str(uuid4())})
        assert wrong_owner["error"]["code"] == "worker_owner_mismatch"
        wrong = dict(owner, input_revision=1, journal_id=str(uuid4()))
        assert get(path + "/confirm", wrong, 409)["error"]["code"] == "worker_confirmation_mismatch"
        # Temporarily remove only this disposable test's journal. Never reconstruct it from HTTP.
        saved = tmp / "saved.json"
        active.rename(saved)
        blocked_worker(bins, tmp, url, "claimed_job_has_no_local_journal")
        assert not active.exists() and jobs(tmp) == [(a, "claimed"), (b, "queued")]
        assert all(get("/v1/attempts/" + aid)["state"] == "running" for aid in (a, b))
        assert not snapshots(get, first) and not snapshots(get, second)
        print("PASS missing journal blocks", "after CAD exit" if started else "after grant before CAD")
        if started:
            # Even the exact pre-confirmation copy cannot authorize a second
            # launch when the original execution left its workspace behind.
            active.write_bytes(record["original_reservation"])
            blocked_worker(bins, tmp, url, "reservation_has_execution_history")
            assert jobs(tmp) == [(a, "claimed"), (b, "queued")]
            print("PASS old reservation with existing CAD workspace cannot restart A")
        saved.rename(active)
        with worker(bins, tmp, url) as proc:
            wait(proc, lambda: (work / "journals" / (b + ".json")).is_file(), 100)
        assert not active.exists() and jobs(tmp) == [(a, "settled"), (b, "settled")]
        assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == [a, b]
        assert get("/v1/attempts/" + a)["state"] == ("failed" if started else "completed")
        assert get("/v1/attempts/" + b)["state"] == "completed"
        request = dict(owner, input_revision=1, journal_id=journal["journal_id"])
        assert get(path + "/confirm", request, 409)["error"]["code"] == "stale_attempt"
        ack = dict(owner, input_revision=1)
        assert get(path + "/complete", dict(ack, worker_id=str(uuid4())), 409)["error"]["code"] == "worker_owner_mismatch"
        assert get(CLAIM, owner)["job"] is None
        assert get(f"/v1/attempts/{a}/finish", dict(input_revision=1, outcome="failed"), 409)["error"]["code"] == "stale_attempt"
        previous = get(f"/v1/sessions/{first}/events")
        assert get(f"/v1/attempts/{a}/events", dict(input_revision=1, message="late"), 409)["error"]["code"] == "stale_attempt"
        assert get(f"/v1/sessions/{first}/events") == previous
        assert len(get(f"/v1/sessions/{first}/messages")) == len(get(f"/v1/sessions/{second}/messages")) == 1

    with api(bins, web, tmp) as (_, get, url):
        source_b = readback(browser, get, url, second, b)
        if started:
            assert not snapshots(get, first)
        else:
            assert source_b != readback(browser, get, url, first, a)
        assert all(get(f"/v1/sessions/{sid}")["state"] == "idle" for sid in (first, second))
        assert calls == names
        print("PASS one CAD launch per job, old writes rejected, B opens in Workbench after restart", source_b)


def cancelled_steps(bins, web, tmp):
    data = (ROOT / "artifacts/cad-sample/b-counterbore/model.step").read_bytes()
    with api(bins, web, tmp) as (_, get, url):
        origin = urlsplit(url)

        def exchange(method, path, expected, body=None):
            connection = HTTPConnection(origin.hostname, origin.port, timeout=10)
            try:
                connection.request(method, path, body, {"Content-Type": "model/step"} if body else {})
                reply = connection.getresponse()
                assert reply.status == expected, reply.status
                return json.loads(reply.read())
            finally:
                connection.close()

        for granted in (False, True):
            project = get("/v1/projects", dict(submission_id=str(uuid4()), start=dict(kind="blank")), 201)
            path = f"/v1/projects/{project['project_id']}/step-sessions/{uuid4()}"
            aid = exchange("PUT", path, 202, data)["attempt_id"]
            root = "/v1/worker/jobs/" + aid
            lost = lose_exchange(bins, tmp, url, root + "/confirm" if granted else CLAIM)
            job = lost["response"]["job"]
            assert job["state"] == ("claimed" if granted else "reserved")
            if not granted:
                claim = {k: job[k] for k in ("worker_id", "input_revision", "step")}
                assert get(root + "/step-input", claim, 409)["error"]["code"] == "step_claim_mismatch"
                failure = dict(claim=claim, outcome="failed")
                assert get(root + "/step-result", failure, 409)["error"]["code"] == "step_claim_mismatch"
            assert exchange("DELETE", path, 200)["state"] == "cancelled"
            if granted:
                wrong = dict(lost["request"], journal_id=str(uuid4()))
                assert get(root + "/confirm", wrong, 409)["error"]["code"] == "worker_confirmation_mismatch"
                assert jobs(tmp)[-1] == (aid, "claimed")
            history = tmp / "worker/journals" / (aid + ".json")
            with worker(bins, tmp, url) as proc:
                wait(proc, history.is_file)
            assert json.loads(history.read_bytes())["exit_reason"] == "not_spawned"
            assert get(path)["state"] == "cancelled" and jobs(tmp)[-1] == (aid, "settled")
        assert not any(e["event"] == "cad_started" for e in events(tmp))
        print("PASS STEP input and results fenced, cancellation across both lost replies, no CAD")


if __name__ == "__main__":
    binaries, web_dir = [Path(arg).resolve() for arg in sys.argv[1:]]
    with sync_playwright() as play:
        browser = play.chromium.launch(executable_path=shutil.which("chromium"), args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--no-proxy-server", "--disable-background-networking"])
        for started in (False, True):
            with TemporaryDirectory(prefix="worker-claim-") as folder:
                check(browser, binaries, web_dir, Path(folder), started=started)
        browser.close()
    with TemporaryDirectory(prefix="worker-cancel-") as folder:
        cancelled_steps(binaries, web_dir, Path(folder))

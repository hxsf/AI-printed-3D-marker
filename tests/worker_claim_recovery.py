"""Drop STEP claim and confirmation replies, cancel the imports and check durable recovery."""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from urllib.parse import urlsplit
from uuid import uuid4


from project_sessions_http import ROOT, api


CLAIM = "/v1/worker/jobs/claim"
ENTRY = ROOT / "deploy/worker-entrypoint.py"


def local_page(browser, url):
    page = browser.new_page(base_url=url, viewport={"width": 1550, "height": 1000})
    page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
    return page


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
def worker(tmp, url):
    log = tmp / "worker.log"
    with log.open("a") as out:
        proc = subprocess.Popen([sys.executable, ENTRY, "--api", url, "--work-dir", tmp / "worker",
                                 "--producer-dir", ROOT,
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


def lose_exchange(tmp, url, target, *, before=False):
    start = len(events(tmp))
    active = tmp / "worker/active.json"
    with disconnect(url, target, active, before=before) as (proxy, dropped, record), worker(tmp, proxy) as proc:
        assert dropped.wait(60), events(tmp)
        wait(proc, lambda: any(e.get("code") == "api_unreachable" for e in events(tmp)[start:]))
    return record


def cancelled_steps(bins, web, tmp):
    data = (ROOT / "artifacts/cad-sample/b-counterbore/model.step").read_bytes()
    with api(bins, tmp / "data", "--single-worker", "--web-dir", web, "--cad-python", sys.executable) as (get, url):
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
            lost = lose_exchange(tmp, url, root + "/confirm" if granted else CLAIM)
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
            with worker(tmp, url) as proc:
                wait(proc, history.is_file)
            assert json.loads(history.read_bytes())["exit_reason"] == "not_spawned"
            assert get(path)["state"] == "cancelled" and jobs(tmp)[-1] == (aid, "settled")
        assert not any(e["event"] == "cad_started" for e in events(tmp))
        print("PASS STEP input and results fenced, cancellation across both lost replies, no CAD")


if __name__ == "__main__":
    binaries, web_dir = [Path(arg).resolve() for arg in sys.argv[1:]]
    with TemporaryDirectory(prefix="worker-cancel-") as folder:
        cancelled_steps(binaries, web_dir, Path(folder))

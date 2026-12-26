"""Kill the single-worker API before a loopback Responses reply, then reopen its store.

Run python3 tests/worker_provider_recovery.py target/debug web/dist with CadQuery
and openssl available. No model service, Docker, or shared data directory is used.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import ssl
import subprocess
import sys
import tempfile
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from cad_snapshot_contract import bundle
from http_contract import read_line
from project_sessions_http import ROOT, snapshots, submit

# The archive, reservation and pending controls must each be independently
# eligible for online creation. Keep them distinct for the replay assertions.
ARCHIVE = "做一个边长40毫米、厚4毫米、中心开8毫米通孔的方垫片"
CLAIM = "方垫片，边长 40 mm，厚度 4 mm，孔径 8 mm"
INTERRUPT = "做边长40毫米厚4毫米中心孔直径8毫米的方垫片"
QUEUE = "做一个 40×40×4 mm 方垫片，孔径 8 mm"
CONTINUE = "方垫片，孔径 8 mm，厚度 4 mm，边长 40 mm"


def message(text, revision=0):
    return submit(text=text, attachments=[], source_context=dict(
        expected_input_revision=revision, base_preview_id=None, source_commit_id=None))


@contextmanager
def provider(tmp, *, interrupt=None):
    calls, waiting, release = [], Event(), Event()

    class Responses(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            text = json.loads(request["input"])["text"]
            calls.append(text)
            if text == interrupt:
                waiting.set()
                assert release.wait(timeout=15)
            dims = dict(side_mm=40, thickness_mm=4, hole_diameter_mm=8)
            action = "no_action" if text == "sibling" else dict(create=dict(dimensions=dims))
            part = dict(type="output_text", text=json.dumps(dict(decision=action)))
            reply = dict(type="message", role="assistant", status="completed", content=[part])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(dict(status="completed", output=[reply])).encode())

        def log_message(self, *_):
            pass

    key, cert = tmp / "fixture.pem", tmp / "fixture.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", key, "-out", cert], check=True, stderr=subprocess.PIPE)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    with ThreadingHTTPServer(("127.0.0.1", 0), Responses) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"https://127.0.0.1:{server.server_port}/v1", calls, waiting, release
        finally:
            release.set()
            server.shutdown()


@contextmanager
def api(binaries, web, tmp, endpoint=None):
    env = dict(PATH=os.environ["PATH"], HOME=str(tmp), XDG_CACHE_HOME=str(tmp / "cache"))
    headers = {"Content-Type": "application/json"}
    if endpoint:
        token, access = uuid4().hex, tmp / "fixture-access"
        access.write_text(token)
        access.chmod(0o600)
        env.update(MARKER_PROVIDER_ACCESS_FILE=str(access), SSL_CERT_FILE=str(tmp / "fixture.crt"))
        headers["x-workbench-access"] = token
    command = [binaries / "marker-api", "--single-worker", "--web-dir", web, "--cad-python", sys.executable,
               "--data-dir", tmp / "data", "--bind", "127.0.0.1:0"]
    proc = subprocess.Popen(command, env=env, cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        url = read_line(proc, timeout=30).split()[1]

        def get(path, body=None, status=200, raw=False, extra=None):
            req = Request(url + path, None if body is None else json.dumps(body).encode(), {**headers, **(extra or {})})
            try:
                result = build_opener(ProxyHandler({})).open(req, timeout=20)
            except HTTPError as error:
                result = error
            with result:
                data = result.read()
                assert result.status == status, (path, result.status, data[:200])
                return data if raw else json.loads(data)

        assert get("/health") == {"status": "ok"}
        if endpoint:
            config = get("/v1/provider", dict(action="save", base=endpoint, model="demo", key="fixture-only"))
            headers["x-provider-version"] = config["version"]
        yield proc, get, url
    finally:
        if proc.poll() is None:
            proc.terminate()
            assert proc.wait(timeout=15) == 0
        proc.stdout.close()


def check(binaries, web, tmp):
    def jobs():
        with sqlite3.connect(f"file:{tmp}/data/state.sqlite3?mode=ro", uri=True) as db:
            return db.execute("SELECT attempt_id,state,worker_id FROM remote_worker_jobs ORDER BY rowid").fetchall()

    worker = dict(worker_id=str(uuid4()))
    claim = "/v1/worker/jobs/claim"
    with provider(tmp, interrupt=INTERRUPT) as (endpoint, calls, waiting, release):
        with api(binaries, web, tmp, endpoint) as (proc, get, url):
            def project():
                return get("/v1/projects", submit(start={"kind": "blank"}), 201)

            project_a = project()
            members = f"/v1/projects/{project_a['project_id']}/sessions"
            first = "/v1/sessions/" + project_a["default_session_id"]
            second = "/v1/sessions/" + get(members, submit(), 201)["session_id"]
            # Settings alone cannot authorize a hidden, unrecoverable attempt.
            unbound = submit(text="missing-context", attachments=[])
            receipt = get(second + "/messages", unbound, 201)
            assert "source_dispatch" not in receipt and not calls
            assert get(second)["input_revision"] == 0 and get(members)["active_session_id"] is None
            archived, claimed, queued, manual = [project()["default_session_id"] for _ in range(4)]
            get(f"/v1/sessions/{archived}/messages", message(ARCHIVE), 201)
            done = get(claim, worker)["job"]["id"]
            get(f"/v1/worker/jobs/{done}/confirm", dict(worker, input_revision=1, journal_id=str(uuid4())))
            scratch = tmp / "cad"
            scratch.mkdir()
            subprocess.run([binaries / "cad-agent", "--api", url, "--attempt", done, "--workspace", scratch,
                            "--python", sys.executable, "--worker-initial-project", "--worker-id", worker["worker_id"]],
                           cwd=ROOT, check=True, timeout=60, stdout=subprocess.DEVNULL)
            published = snapshots(get, archived)
            assert len(published) == 1
            get(f"/v1/worker/jobs/{done}/complete", dict(worker, input_revision=1))
            get(f"/v1/sessions/{claimed}/messages", message(CLAIM), 201)
            taken = get(claim, worker)["job"]
            taken = get(f"/v1/worker/jobs/{taken['id']}/confirm",
                        dict(worker, input_revision=1, journal_id=str(uuid4())))["job"]
            assert taken["state"] == "claimed"
            assert taken["session_id"] == claimed
            plain = get(f"/v1/sessions/{manual}/attempts",
                        dict(expected_input_revision=0, base_preview_id=None, goal="manual control"), 201)
            body = message(INTERRUPT)
            with ThreadPoolExecutor(1) as pool:
                future = pool.submit(get, first + "/messages", body, 201)
                assert waiting.wait(timeout=6)
                aid = get(first)["current_attempt_id"]
                saved = get(first + "/messages")
                # A second HTTP listener pointing at this live store must not
                # run the recovery pass against the original process's request.
                duplicate = subprocess.run(proc.args, cwd=ROOT, timeout=10, capture_output=True,
                                           env=dict(PATH=os.environ["PATH"], HOME=str(tmp)))
                assert duplicate.returncode != 0 and b"Cannot lock API data directory" in duplicate.stderr
                assert get("/v1/attempts/" + aid)["state"] == "running"
                denied = get(second + "/messages", message("blocked"), 409)["error"]
                assert denied["code"] == "project_busy" and denied["active_session_id"] == project_a["default_session_id"]
                get(f"/v1/sessions/{queued}/messages", message(QUEUE), 201)
                dispatches = jobs()
                assert [state for _, state, _ in dispatches] == ["settled", "claimed", "queued"]
                assert all(job != aid for job, _, _ in dispatches)
                assert calls == [ARCHIVE, CLAIM, INTERRUPT, QUEUE] and not future.done()
                proc.kill()
                assert proc.wait(timeout=10) == -9
                release.set()
                try:
                    future.result(timeout=5)
                except (RemoteDisconnected, ConnectionResetError):
                    pass
                else:
                    raise AssertionError("The waiting request unexpectedly completed")

        # Recovery cannot depend on temporary settings surviving the process.
        with api(binaries, web, tmp) as (_, get, _):
            current = get(first)
            assert current["state"] == "idle" and current["input_revision"] == 1
            assert current["current_attempt_id"] == aid and current["current_preview_id"] is None
            assert get(members)["active_session_id"] is None
            assert get(second + "/messages", unbound) == receipt and get(second + "/events") == []
            assert get(first + "/messages") == saved and get(first + "/previews") == []
            assert get("/v1/attempts/" + aid)["state"] == "failed"
            events = get(first + "/events")
            assert [row["kind"] for row in events] == ["attempt_started", "progress", "attempt_finished"]
            assert all(row["attempt_id"] == aid for row in events)
            notice = events[1]["payload"]
            assert notice["code"] == "provider_interrupted" and notice["stage"] == "scripted_reply"
            assert "中断" in notice["message"] and events[-1]["payload"]["outcome"] == "failed"
            assert get("/v1/attempts/" + plain["id"])["state"] == "running"
            assert get(f"/v1/sessions/{queued}")["state"] == "running"
            assert get(f"/v1/sessions/{claimed}")["state"] == "running"
            assert jobs() == dispatches and get(claim, worker) == dict(job=taken, resumed=True)
            assert snapshots(get, archived) == published
            print("PASS interrupted once, ownership released, manual/claimed/queued/archived controls intact")

        with api(binaries, web, tmp, endpoint) as (_, get, _):
            assert get(first + "/messages", body) == saved[0] and len(calls) == 4
            assert jobs() == dispatches and get(first + "/events") == events
            late = get(f"/v1/attempts/{aid}/events", dict(input_revision=1, message="late"), 409)
            assert late["error"]["code"] == "stale_attempt"
            get(second + "/messages", message("sibling"), 201)
            assert get(members)["active_session_id"] is None
            reply = get(first + "/messages", message(CONTINUE, 1), 201)
            new = reply["source_dispatch"]["attempt_id"]
            assert new != aid and get(first)["input_revision"] == 2
            late = get(f"/v1/attempts/{aid}/previews", dict(input_revision=1, complete=True, snapshot=bundle()), 409,
                       extra={"x-marker-worker-id": worker["worker_id"]})
            assert late["error"]["code"] == "stale_attempt"
            assert get(first)["current_attempt_id"] == new and get(first + "/previews") == []
            assert jobs() == [*dispatches, (new, "queued", None)]
            assert calls == [ARCHIVE, CLAIM, INTERRUPT, QUEUE, "sibling", CONTINUE]
            assert [e for e in get(first + "/events") if e["attempt_id"] == aid] == events
            print("PASS no automatic replay, stale writes fenced, sibling and explicit new revision admitted")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="marker-provider-recovery-") as directory:
        check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(directory).resolve())

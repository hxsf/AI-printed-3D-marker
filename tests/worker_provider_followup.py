"""Production Send, two local HTTPS paths and one real Worker/CadQuery archive.

After building the binaries and production Web, run
python3 tests/worker_provider_followup.py target/debug web/dist /usr/bin/chromium
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time

from playwright.sync_api import expect, sync_playwright

from http_contract import HttpContract, ROOT
from message_source_dialogue_browser import composer_send, download_archive
from project_sessions_http import submit
from worker_h2c_browser import button, click_post
from worker_provider_recovery import api, message


SIDE, THICKNESS, HOLE = "做边长 40 毫米的中心通孔方垫片", "厚 4 毫米", "孔径 8 毫米"
DIMENSIONS = dict(side_mm=40, thickness_mm=4, hole_diameter_mm=8)
ASK = dict(ask=dict(need="initial_project_dimensions"))
CREATE = dict(create=dict(dimensions=DIMENSIONS))
A, B = "/a/v1", "/b/v1"


@contextmanager
def loopback(tmp, decide=None):
    calls, waiting, release = [], Event(), Event()

    class Responses(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            data = json.loads(body["input"])
            calls.append((self.path, data))
            assert body["store"] is False and body["text"]["format"]["strict"] is True
            expected = "fixture-B" if self.path == B + "/responses" else "fixture-only"
            assert self.headers["Authorization"] == "Bearer " + expected
            action = ASK
            if decide is not None:
                action = decide(data, body["text"]["format"]["schema"], waiting, release)
            elif data["text"] == HOLE:
                # Only produce CAD when the actual third request has all three inputs.
                prior = data["clarification"] or {}
                if prior.get("earlier_text") == SIDE and prior.get("text") == THICKNESS:
                    action = CREATE
            elif data["text"] == "late":
                waiting.set()
                assert release.wait(timeout=12)
                action = CREATE
            elif data["text"] == "fresh":
                action = "no_action"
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
            yield f"https://127.0.0.1:{server.server_port}", calls, waiting, release
        finally:
            release.set()
            server.shutdown()


def project(page):
    button(page, "新建项目").click()
    dialog = page.get_by_role("dialog", name="新建项目")
    row = click_post(page, dialog, "创建项目", "/v1/projects", 201).json()
    sid = row["default_session_id"]
    expect(page.locator(f'[data-session="{sid}"]')).to_have_attribute("aria-current", "page")
    expect(page.get_by_text("暂无对话记录", exact=True)).to_be_visible()
    return sid, "/v1/projects/" + row["project_id"] + "/sessions"


def configure(page, endpoint, token=None):
    button(page, "模型设置").click()
    dialog = page.get_by_role("dialog", name="模型设置")
    if token:
        dialog.get_by_label("工作台访问口令").fill(token)
        click_post(page, dialog, "解锁", "/v1/provider")
    dialog.get_by_label("API Base URL").fill(endpoint)
    dialog.get_by_label("模型 ID").fill("demo")
    dialog.get_by_label("API Key").fill("fixture-B" if endpoint.endswith(B) else "fixture-only")
    config = click_post(page, dialog, "保存设置", "/v1/provider").json()
    assert config["base"] == endpoint
    button(dialog, "关闭").click()
    return {"x-provider-version": config["version"]}


def send(page, get, sid, headers, text, notice):
    payload, record = composer_send(page, sid, text)
    assert record["source_dispatch"]["status"] == "accepted"
    assert get(f"/v1/sessions/{sid}/messages", payload, extra=headers) == record
    if notice:
        expect(page.locator(".sent-message").filter(has_text=text).locator(".conversation-reply")).to_contain_text(
            notice, timeout=15_000)
    return record["source_dispatch"]["attempt_id"], payload, record


def jobs(tmp):
    with sqlite3.connect((tmp / "data/state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        return db.execute("SELECT attempt_id,kind,state FROM remote_worker_jobs").fetchall()


def check_cad(page, get, tmp, root, aid):
    page.get_by_role("button", name=re.compile("^打开预览 ")).click(timeout=90_000)
    model = page.locator(".model-stage:not(.model-mini)")
    expect(model).to_have_attribute("data-state", "ready", timeout=25_000)
    preview, = get(root + "/previews")
    expect(model.locator(".model-canvas")).to_have_attribute("data-preview-id", preview["id"])
    expect(model.locator(".model-canvas canvas")).to_be_visible()
    assert preview["attempt_id"] == aid and preview["base_preview_id"] is None
    assert preview["parameters"] == dict(DIMENSIONS, units="mm")
    source = get("/v1/previews/" + preview["id"] + "/source-version")["source"]
    assert source["parent_commit_id"] is None and source["source_commit_id"] == preview["source_commit_id"]
    artifacts, files = download_archive(page, preview)
    brep = tmp / "readback.brep"
    brep.write_bytes(files["model.brep"])
    import cadquery as cq
    shape = cq.Shape.importBrep(str(brep))
    assert shape.isValid() and len(shape.Solids()) == 1
    box = shape.BoundingBox()
    assert all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip((box.xlen, box.ylen, box.zlen), (40, 40, 4)))
    wall, = [face for face in shape.Faces() if face.geomType() == "CYLINDER"]
    assert math.isclose(wall._geomAdaptor().Radius(), 4)
    assert math.hypot(wall.Center().x, wall.Center().y) < 1e-6
    assert math.isclose(shape.Volume(), (40**2 - math.pi * 4**2) * 4, abs_tol=1e-6)
    print("PASS 40 x 40 x 4 mm, Ø8, one CAD, attempt", aid, "preview", preview["id"],
          "source", source["source_commit_id"], len(artifacts), "artifacts", artifacts["model.brep"]["sha256"])
    return dict(root=root, attempt=aid, preview=preview["id"], source=source["source_commit_id"],
                manifest=preview["snapshot"]["manifest_sha256"],
                hashes={name: entry["sha256"] for name, entry in artifacts.items()})


def browser_check(stack, bins, tmp, chromium, get, url, endpoint, calls):
    browser = stack.enter_context(sync_playwright()).chromium.launch(executable_path=chromium, args=[
        "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        "--disable-background-networking", "--disable-sync"])
    stack.callback(browser.close)
    page = browser.new_page(base_url=url, viewport={"width": 1550, "height": 1000})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
    page.goto("/")
    sid, members = project(page)
    root = "/v1/sessions/" + sid
    headers = configure(page, endpoint + A, (tmp / "fixture-access").read_text())
    first, _, _ = send(page, get, sid, headers, SIDE, "方垫片")
    question = get("/v1/attempts/" + first)["initial_project"]["clarification"]["message"]
    second, _, _ = send(page, get, sid, headers, THICKNESS, "方垫片")
    assert get("/v1/attempts/" + second)["state"] == "awaiting_input"
    assert not jobs(tmp) and get(members)["active_session_id"] is None
    stale = message("过期补答", 2)
    stale["source_context"]["clarification_of"] = first
    assert get(root + "/messages", stale, 409, extra=headers)["error"]["code"] == "source_clarification_stale"
    aid, payload, record = send(page, get, sid, headers, HOLE, None)
    assert calls == [(A + "/responses", value) for value in [
        dict(text=SIDE, clarification=None),
        dict(text=THICKNESS, clarification=dict(text=SIDE, question=question)),
        dict(text=HOLE, clarification=dict(text=THICKNESS, earlier_text=SIDE, question=question))]]
    assert jobs(tmp) == [(aid, "initial_square_washer", "queued")]
    worker = subprocess.Popen([sys.executable, "deploy/worker-entrypoint.py", "--api", url,
                               "--work-dir", tmp / "worker", "--producer-dir", ROOT, "--poll-seconds", "0.1",
                               "--cad-agent", bins / "cad-agent", "--python", sys.executable],
                              cwd=ROOT, env=dict(PATH=os.environ["PATH"], HOME=str(tmp), PYTHONDONTWRITEBYTECODE="1"))
    stack.callback(HttpContract.stop, worker)
    check_cad(page, get, tmp, root, aid)
    deadline = time.monotonic() + 10
    while jobs(tmp) != [(aid, "initial_square_washer", "settled")]:
        assert worker.poll() is None and time.monotonic() < deadline
        page.wait_for_timeout(100)
    HttpContract.stop(worker)
    assert get(root + "/messages", payload, extra=headers) == record and len(get(root + "/messages")) == 3

    sid, members = project(page)
    path = f"/v1/sessions/{sid}/messages"
    old, original, saved = send(page, get, sid, headers, "A-only 做边长 52 毫米的方垫片", "方垫片")
    sibling = get(members, submit(), 201)["session_id"]
    cross = message("跨会话补答")
    cross["source_context"]["clarification_of"] = old
    denied = get(f"/v1/sessions/{sibling}/messages", cross, 409, extra=headers)
    assert denied["error"]["code"] == "source_clarification_stale"
    new = configure(page, endpoint + B)
    assert get(path, message("stale", 1), 409, extra=headers)["error"]["code"] == "provider_changed"
    assert get(path, original, extra=new) == saved
    blocked, _, _ = send(page, get, sid, new, "孔径 10 毫米", "重新发送")
    assert get("/v1/attempts/" + blocked)["state"] == "failed"
    assert get(members)["active_session_id"] is None and len(calls) == 4
    fresh, _, _ = send(page, get, sid, new, "fresh", "未创建模型")
    assert get("/v1/attempts/" + fresh)["state"] == "completed"
    assert len(calls) == 5 and calls[-1] == (B + "/responses", dict(text="fresh", clarification=None))
    assert not errors and jobs(tmp) == [(aid, "initial_square_washer", "settled")]
    print("PASS stale, sibling and changed path blocked, no_action explained, retries unique")
    return new


def boundaries(get, tmp, endpoint, headers, calls, waiting, release):
    project = get("/v1/projects", submit(start=dict(kind="blank")), 201)
    members = "/v1/projects/" + project["project_id"] + "/sessions"
    root = "/v1/sessions/" + project["default_session_id"]
    path = root + "/messages"

    def post(text, state):
        body = message(text, get(root)["input_revision"])
        receipt = get(path, body, 201, extra=headers)
        assert get(path, body, extra=headers) == receipt
        assert get("/v1/attempts/" + receipt["source_dispatch"]["attempt_id"])["state"] == state
        assert get(members)["active_session_id"] is None
        return receipt["source_dispatch"]["attempt_id"]

    def save(base):
        config = get("/v1/provider", dict(action="save", base=endpoint + base, key="fixture-only", model="demo"))
        return {"x-provider-version": config["version"]}

    post("B-only", "awaiting_input")
    before = len(calls)
    assert get("/v1/provider", dict(action="clear")) == {"configured": False}
    headers = save(A)
    post("after clear", "failed")
    assert len(calls) == before
    post("same URL", "awaiting_input")
    headers = save(A)
    post("after save", "failed")
    assert len(calls) == before + 1

    # A late create may neither allocate a job nor start a second request.
    body = message("late", get(root)["input_revision"])
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(get, path, body, 201, extra=headers)
        try:
            assert waiting.wait(6)
            saved = get(path, body, extra=headers)
            headers = save(A)
        finally:
            release.set()
        assert pending.result(timeout=10) == saved
    assert get("/v1/attempts/" + saved["source_dispatch"]["attempt_id"])["state"] == "failed"
    assert len(calls) == before + 2 and get(members)["active_session_id"] is None
    post("x" * 2048, "awaiting_input")
    post("y", "failed")  # No truncation at the byte cap.
    post("one", "awaiting_input")
    assert calls[-1][1]["clarification"] is None
    # Neither interleaved sessions nor saved-only text belong in this chain.
    sibling = get(members, submit(), 201)["session_id"]
    get(f"/v1/sessions/{sibling}/messages", message("sibling"), 201, extra=headers)
    assert calls[-1][1] == dict(text="sibling", clarification=None)
    note = get(path, submit(text="saved-only", attachments=[]), 201, extra=headers)
    assert "source_dispatch" not in note
    rejected = get("/v1/provider", dict(action="save", base=endpoint + B, model="demo", key=""), 422)
    assert rejected["error"]["code"] == "bad_input"
    post("two", "awaiting_input")
    assert calls[-1][0] == A + "/responses" and calls[-1][1]["clarification"]["text"] == "one"
    post("three", "failed")  # No sliding window that silently drops the first turn.
    assert calls[-1][1]["clarification"]["earlier_text"] == "one"
    assert all(t not in str(calls[-1]) for t in ("sibling", "saved-only"))
    # Break only the disposable fixture's stored link. The new message was
    # already committed by the time the planner discovers this mismatch.
    aid = post("missing link", "awaiting_input")
    with sqlite3.connect(tmp / "data/state.sqlite3") as db:
        db.execute("UPDATE attempts SET goal=json_set(goal, '$.message_id', 999999) WHERE id=?", [aid])
    before = len(calls)
    post("after broken link", "failed")
    assert len(calls) == before
    post("before restart", "awaiting_input")
    assert calls[-1][1]["clarification"] is None and get(root + "/previews") == []
    print("PASS clear, re-save, late create, byte and turn limits, interleaved sessions and broken link")
    return root


if __name__ == "__main__":
    bins, web, chromium = (Path(arg).resolve() for arg in sys.argv[1:])
    with TemporaryDirectory(prefix="marker-followup-") as directory:
        tmp = Path(directory).resolve()
        with loopback(tmp) as (endpoint, calls, waiting, release):
            with api(bins, web, tmp, endpoint + A) as (_, get, url), ExitStack() as stack:
                current = browser_check(stack, bins, tmp, chromium, get, url, endpoint, calls)
                original = jobs(tmp)
                root = boundaries(get, tmp, endpoint, current, calls, waiting, release)
            before = len(calls)
            with api(bins, web, tmp, endpoint + A) as (_, get, _):
                reply = get(root + "/messages", message("after restart", get(root)["input_revision"]), 201)
                assert get("/v1/attempts/" + reply["source_dispatch"]["attempt_id"])["state"] == "failed"
                assert len(calls) == before and jobs(tmp) == original and get(root)["state"] == "idle"
                print("PASS restart with same endpoint cannot recover old provider context")

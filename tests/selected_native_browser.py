"""Browser acceptance for a retained, privately selected rect-pocket FCStd.

Run with --api-bin <release marker-api with pcb-inspect> --web-dir web/dist.
Only the Responses peer is simulated. No user-supplied file is opened by FreeCAD.
"""
from collections import Counter
from contextlib import closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import selectors
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from playwright.sync_api import expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_samples.snapshot import digest
from freecad_pcb import files, read
from pcb_browser_journey import button, review
from pcb_chat_http import counts, post
from pcb_chat_journey import state
from selected_cad_browser import tab
from selected_import_browser import Case, ImportChat, empty_session, native, root_snapshot, traffic
from selected_import_docs import make_documents
from selected_import_web import HINT
from selected_native_export import measure_copy
from selected_local import arguments, chromium, client, launcher, stopped
from selected_local_browser import QUESTION
from selected_responses_browser import A, FIRST
from selected_responses_wire import loopback
from worker_h2c_browser import click_post


class Delivery(ImportChat):
    def __init__(self, page, f):
        # Start observing before navigation, including any attempted root fallback.
        self.native_requests = []
        page.on("request", self.observe)
        super().__init__(page, f)

    def observe(self, request):
        path = urlsplit(request.url).path
        if path.lower().endswith((".fcstd", "/native-download")):
            self.native_requests.append((request.method, request.url))


def access_file(folder):
    path = folder / "access"
    with path.open("x") as out:
        path.chmod(0o600)
        out.write(secrets.token_hex(24))
    return path


def trial_path(f, item):
    return f.path + "/pcb-trials/" + str(UUID(item["request_id"]))


def denied(f, path, status, *, body=None, token=None):
    headers = {"Content-Type": "application/json", "Origin": f.c.url}
    if token:
        headers["X-Workbench-Access"] = token
    with closing(HTTPConnection("127.0.0.1", urlsplit(f.c.url).port, timeout=10)) as conn:
        if body is None:
            conn.request("GET", path, headers=headers)
        else:
            conn.request("POST", path, json.dumps(body), headers)
        response = conn.getresponse()
        assert response.status == status and not response.getheader("Content-Disposition")
        assert not response.getheader("Location") and response.headers.get_content_type() == "application/json"
        assert json.load(response)["error"]["code"]


def assets(f, meta):
    assert len(meta["artifacts"]) == 4
    assert {a["name"] for a in meta["artifacts"]} == {
        "model.brep", "geometry-index.json", "model.glb", "model.stl"}
    for item in meta["artifacts"]:
        assert item["download_url"] == trial_path(f, meta) + "/artifacts/" + item["name"]
        content = f.c.request("GET", item["download_url"], raw=True, media_type=item["media_type"])
        assert sha256(content).hexdigest() == item["sha256"] and len(content) == item["byte_length"]
    # Neither a fourth visible download link nor a generic preview may bypass selection.
    denied(f, trial_path(f, meta) + "/artifacts/model.FCStd", 404)
    denied(f, "/v1/previews/" + meta["candidate_id"] + "/artifacts/model.FCStd", 404)


def original_child(f, result, case, root):
    """Pin the generated child independently of the API and browser."""
    return generated_file(f, result, case, root, dict(identity=f.base["cad_identity"],
                          manifest_sha256=f.base["snapshot"]["manifest_sha256"],
                          fcstd_sha256=root["root_fcstd_sha256"]))


def generated_file(f, result, case, root, parent):
    meta = result["candidate"]
    assert result["status"] == "preview_only" and result["confirmation_required"] is True
    assert result["request_id"] == meta["request_id"]
    assert meta["candidate_id"] == meta["identity"]["preview_id"]
    assert meta["identity"]["version"] == "rect-pocket-v2"
    assert meta["parent"] == {k: parent[k] for k in ("identity", "manifest_sha256")}
    assert meta["before_mm"] == case.d and meta["after_mm"] == meta["pocket_depth_mm"] == case.after
    assert abs(meta["removed_mm3"] - case.area * case.step) < 1e-4
    saved = f.output / str(UUID(meta["request_id"])) / "candidate/snapshot"
    manifest = (saved / "manifest.json").read_bytes()
    proof = read(saved / "provenance.json")
    assert proof["mark"]["request_id"] == result["request_id"]
    assert proof["mark"]["inspection"]["binding"] == root["binding"]
    assert proof["parent"] == parent
    assert sha256(manifest).hexdigest() == meta["manifest_sha256"]
    assert json.loads(manifest)["identity"] == meta["identity"]
    content = (saved / "model.FCStd").read_bytes()
    pin = sha256(content).hexdigest()
    entry = json.loads(manifest)["artifacts"]["model.FCStd"]
    assert entry["bytes"] == len(content) and 0 < len(content) <= 32768
    assert pin == entry["sha256"] == read(saved / "readback.json")["native_file_sha256"]
    assert pin not in (root["binding"]["input_sha256"], root["root_fcstd_sha256"], parent["fcstd_sha256"])
    return SimpleNamespace(content=content, pin=pin, manifest=manifest, root_pin=root["root_fcstd_sha256"])


def archived(f, item, trusted):
    meta = item["candidate"]
    assert item["confirmation_required"] is False and item["confirmation"]["write_supported"] is False
    assert state(f, item["request_id"]) == item
    assert f.c.request("GET", f.path + "/previews") == [f.base]
    session = f.c.request("GET", f.path)
    assert session["current_preview_id"] == f.base["id"]
    assert session["input_revision"] == f.base["input_revision"]
    assert session["selected_root"]["source_commit_id"] == f.base["source_commit_id"]
    assert counts(f.c) == dict(attempts=1, previews=1, remote_worker_jobs=0,
                               model_approvals=0, slice_jobs=0, print_queue=0)
    assets(f, meta)
    with closing(sqlite3.connect(f"file:{f.c.data_dir}/state.sqlite3?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        row, = db.execute("SELECT * FROM pcb_trial_native_files")
        assert row["request_id"] == meta["request_id"] and row["candidate_id"] == meta["candidate_id"]
        assert row["manifest_sha256"] == meta["manifest_sha256"] and row["sha256"] == trusted.pin
        assert row["content"] == trusted.content and row["manifest"] == trusted.manifest
        confirmation, = db.execute("SELECT receipt FROM pcb_trial_confirmations")
        assert json.loads(confirmation["receipt"]) == item["confirmation"]
        rows = db.execute("SELECT request_id, candidate_id, name, sha256 FROM pcb_trial_artifacts").fetchall()
        assert len(rows) == 4 and {tuple(r) for r in rows} == {
            (meta["request_id"], meta["candidate_id"], a["name"], a["sha256"]) for a in meta["artifacts"]}
        assert [r[0] for r in db.execute("SELECT outcome FROM selected_provider_calls")] == ["committed"] * 2
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def select(chat, block, item, token):
    confirmed = confirm_candidate(chat, block, item, token)
    f, meta = chat.fixture, item["candidate"]
    receipt = confirmed["confirmation"]
    # A real sibling in the same project cannot redeem this receipt, even with the live token.
    status, sibling = post(f.c, f"/v1/projects/{f.project}/sessions", {"submission_id": str(uuid4())})
    sid = str(UUID(sibling["session_id"]))
    assert status == 201 and sid != f.sid
    other = trial_path(f, item).replace(f.sid, sid)
    denied(f, other + "/native-download", 404,
           body=dict(project_id=f.project, candidate_id=meta["candidate_id"], manifest_sha256=meta["manifest_sha256"],
                     confirmation_id=receipt["confirmation_id"], native_sha256=meta["native_file"]["sha256"]), token=token)
    print("private selection", receipt["confirmation_id"], "201, replay 200, before selection 409, sibling 404")
    return confirmed


def confirm_candidate(chat, block, item, token):
    f, meta = chat.fixture, item["candidate"]
    path = trial_path(f, item) + "/confirm"
    expect(block.get_by_role("button", name="下载 FCStd", disabled=False)).to_have_count(0)
    # A workbench token and exact hashes alone do not select the file.
    attempt = dict(project_id=f.project, candidate_id=meta["candidate_id"], manifest_sha256=meta["manifest_sha256"],
                   confirmation_id=str(uuid4()), native_sha256=meta["native_file"]["sha256"])
    denied(f, trial_path(f, item) + "/native-download", 409, body=attempt, token=token)
    assert state(f, item["request_id"]) == item
    response = click_post(chat.page, block, "确认此候选", path, 201)
    assert response.url == f.c.url + path and response.request.headers.get("x-workbench-access") == token
    payload, receipt = response.request.post_data_json, response.json()
    assert payload == dict(project_id=f.project, submission_id=str(UUID(payload["submission_id"])),
                           candidate_id=meta["candidate_id"], manifest_sha256=meta["manifest_sha256"])
    assert receipt == dict(**payload, session_id=f.sid, request_id=item["request_id"], status="confirmed",
                           confirmation_id=str(UUID(receipt["confirmation_id"])), write_supported=False)
    assert post(f.c, path, payload, {"X-Workbench-Access": token, "Origin": f.c.url}) == (200, receipt)
    expect(button(block, "已选定（私有）")).to_be_disabled()
    confirmed = state(f, item["request_id"])
    assert confirmed == {**item, "confirmation": receipt, "confirmation_required": False}
    assert not chat.native_requests
    return confirmed


def download(chat, block, item, token, trusted, target):
    save_download(chat, block, item, token, trusted, target)
    archived(chat.fixture, item, trusted)


def save_download(chat, block, item, token, trusted, target):
    page, f, meta = chat.page, chat.fixture, item["candidate"]
    rid = item["request_id"]
    path = trial_path(f, item) + "/native-download"
    body = dict(project_id=f.project, candidate_id=meta["candidate_id"], manifest_sha256=meta["manifest_sha256"],
                confirmation_id=item["confirmation"]["confirmation_id"], native_sha256=trusted.pin)
    denied(f, path, 403, body=body)
    denied(f, path, 409, body={**body, "manifest_sha256": meta["parent"]["manifest_sha256"]}, token=token)
    denied(f, path, 409, body={**body, "native_sha256": trusted.root_pin}, token=token)
    assert not chat.native_requests
    # A no-store, streamed response can disappear from Chromium's network
    # inspector during the blob download. Forward this exact POST once and
    # retain the real API bytes before handing that same response to the page.
    delivered = []

    def capture(route):
        assert route.request.method == "POST" and route.request.url == f.c.url + path
        actual = route.fetch(max_retries=0, max_redirects=0)
        assert actual.status == 200 and actual.url == f.c.url + path
        delivered.append(actual.body())
        route.fulfill(response=actual)

    page.route(f.c.url + path, capture, times=1)
    with page.expect_download() as event:
        response = click_post(page, block, "下载 FCStd", path)
    request = response.request
    assert chat.native_requests == [("POST", f.c.url + path)] and request.post_data_json == body
    assert request.headers.get("x-workbench-access") == token
    assert not {"x-provider-version", "x-selected-agent", "authorization"} & request.headers.keys()
    assert request.redirected_from is None
    name = f"candidate-{rid}.FCStd"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == f'attachment; filename="{name}"'
    assert response.headers["etag"] == f'"{trusted.pin}"' and response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert event.value.url.startswith("blob:" + f.c.url + "/") and event.value.suggested_filename == name
    event.value.save_as(target)
    received, = delivered
    assert target.read_bytes() == received == trusted.content
    assert digest(target) == trusted.pin
    assert token not in page.evaluate("JSON.stringify([localStorage,sessionStorage])")
    print("browser saved", name, meta["candidate_id"], trusted.pin, len(trusted.content), flush=True)


@contextmanager
def generated(browser, f, upload, case, calls, endpoint, token):
    with tab(browser, f, conversation=Delivery) as chat:
        expect(chat.page.get_by_text(HINT, exact=False)).to_be_visible()
        grant = chat.settings(endpoint, token, A)
        _, receipt = chat.upload(upload)
        base = root_snapshot(f, case, receipt, upload)
        picked = chat.select_floor(case, base[2]["pocket_floor_reference"])
        row, ask = chat.send(FIRST)
        assert chat.sent[0]["attachments"][0]["id"] == picked["id"]
        assert ask["status"] == "awaiting_input" and ask["missing"] == ["operand_mm"]
        expect(row).to_contain_text(QUESTION)
        assert not f.output.exists()
        rid = chat.lose(case.answer, ask["request_id"])
        item = state(f, rid)
        trusted = original_child(f, item, case, base[2])
        before, stages = traffic(f, calls), Counter(event["stage"] for event in native(f))
        assert before[:3] == (2, 2, 2)
        assert stages["build_root"] == stages["edit"] == stages["verify"] == 1
        assert all(event["outcome"] == "ok" for event in native(f))
        assert calls == [(A + "/responses", "first"), (A + "/responses", "answer")]
        outputs = files(f.output)
        row = chat.retry(rid)
        assert post(f.c, chat.path, chat.sent[1], grant) == (200, chat.lost)
        assert state(f, rid) == item and traffic(f, calls) == before
        assets(f, item["candidate"])
        shown = review(chat.page, f, row, rid, case.after, meta=item["candidate"])
        assert not chat.native_requests
        print("real candidate", rid, case.d, "->", case.after, "renderer", shown["renderer"],
              "HTTPS/proposals/inspections", before[:3], "native", dict(stages), flush=True)
        yield chat, row.locator(f'[data-trial-request="{rid}"]'), item, trusted
        assert len(f.c.request("GET", chat.path)) == 2 and files(f.output) == outputs
        assert root_snapshot(f, case, receipt, upload) == base and traffic(f, calls) == before
        assert len(list(f.output.glob("*/candidate"))) == 1


@contextmanager
def history(args, f, data, access):
    """No producer, trial directories, inherited model settings or live session."""
    env = {k: os.environ[k] for k in ("PATH", "LANG", "TMPDIR", "XDG_CACHE_HOME") if k in os.environ}
    env.update(HOME=str(data.parent), MARKER_PCB_TRIAL_PROJECT_ID=f.project,
               MARKER_PCB_TRIAL_TRANSPORT="history-v1", MARKER_SELECTED_IMPORT="rect-pocket-v1",
               MARKER_SELECTED_AGENT_MODE="responses-v1", MARKER_SELECTED_AGENT_SESSION_ID=f.sid,
               MARKER_PROVIDER_ACCESS_FILE=str(access))
    command = [str(args.api_bin.resolve()), "--bind", "127.0.0.1:0", "--single-worker",
               "--cad-python", sys.executable, "--web-dir", str(args.web_dir.resolve()), "--data-dir", str(data)]
    # As in launcher.bootstrap, the binary imports cad_samples.review at startup.
    # Its working directory is the trusted code, never the copied archive.
    with subprocess.Popen(command, cwd=launcher.ROOT, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, text=True) as api:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(api.stdout, selectors.EVENT_READ)
                assert ready.select(40), "history API startup timeout"
                line = api.stdout.readline().strip()
                assert line.startswith("LISTENING "), "history API failed its startup checks"
                url = launcher.loopback(line.removeprefix("LISTENING "))
            c = client(url)
            c.data_dir = data
            session = c.request("GET", f.path)
            assert session["pcb_trial_history_available"] and session["current_preview_id"] == f.base["id"]
            assert not any(session.get(key) for key in (
                "pcb_trial_available", "selected_agent_mode", "selected_import_available"))
            yield SimpleNamespace(c=c, sid=f.sid, project=f.project, path=f.path, base=f.base), session
        finally:
            api.terminate()
            try:
                api.wait(timeout=10)
            except subprocess.TimeoutExpired:
                api.kill()
                api.wait()
                raise
    stopped(url)


def unlock_history(page, token):
    button(page, "模型设置").click()
    dialog = page.get_by_role("dialog", name="模型设置")
    expect(dialog).to_contain_text("本机取件")
    dialog.get_by_label("工作台访问口令").fill(token)
    response = click_post(page, dialog, "解锁", "/v1/provider")
    assert response.request.post_data_json == {"action": "read"}
    assert response.json() == {"configured": False, "selected_only": True}
    expect(dialog).to_contain_text("已解锁本会话")
    expect(dialog.get_by_label("API Key")).to_have_count(0)
    expect(button(dialog, "保存设置")).to_have_count(0)
    button(dialog, "关闭").click()


def restore(browser, f, item, token, trusted, target):
    archived(f, item, trusted)
    with tab(browser, f, conversation=Delivery) as chat:
        page = chat.page
        row = page.locator(f"article.sent-message#user-message-{f.sid}-{item['message_id']}")
        block = row.locator(f'[data-trial-request="{item["request_id"]}"]')
        expect(button(block, "已选定（私有）")).to_be_disabled()
        expect(block.get_by_role("button", name="下载 FCStd", disabled=False)).to_have_count(0)
        expect(button(block, "从此候选续改")).to_have_count(0)
        unlock_history(page, token)
        download(chat, block, item, token, trusted, target)
        assert not chat.sent and len(f.c.request("GET", chat.path)) == 2


def independent(downloaded, trusted, case):
    # Only a verified browser download goes into the isolated FreeCAD process.
    # Its input copy, in-memory change and separately saved/reopened file are measured.
    content = downloaded.read_bytes()
    assert content == trusted.content and sha256(content).hexdigest() == trusted.pin
    measurements = measure_copy(content, expected_sha256=trusted.pin)
    dims = [case.l, case.w, case.t, case.x, case.y, case.dx, case.dy]
    for row, step in zip(measurements, (0, .5, .5), strict=True):
        depth = case.after + step
        volume = case.l * case.w * case.t - case.area * depth
        expected = [*dims, depth, -depth, -depth, case.area, volume, case.t - depth]
        assert max(abs(a-b) for a, b in zip(row, expected, strict=True)) < 1e-5
    assert digest(downloaded) == trusted.pin
    print("FreeCAD (depth, volume, bottom) delivered, changed, reopened",
          [(m[7], round(m[-2], 5), m[-1]) for m in measurements], flush=True)


def run(args, browser, case, document, folder):
    folder.mkdir(mode=0o700)
    live, cold = folder / "live.FCStd", folder / "cold.FCStd"
    data = folder / "history/data"
    initial = digest(document)
    with TemporaryDirectory() as tmp:
        source = Path(tmp)
        upload = source / "part.FCStd"
        shutil.copyfile(document, upload)
        access = access_file(source)
        with loopback(source, case.proposal) as (endpoint, calls, _, _), empty_session(args, source, access) as f:
            token = access.read_text()
            with generated(browser, f, upload, case, calls, endpoint, token) as (chat, block, item, trusted):
                meta = item["candidate"]
                assert meta.get("native_file") == dict(name="model.FCStd", media_type="application/octet-stream",
                                                        byte_length=len(trusted.content), sha256=trusted.pin), \
                    "A verified native archive is required. Never substitute a root preview."
                assert f.c.request("GET", f.path)["selected_native_available"] is True
                confirmed = select(chat, block, item, token)
                download(chat, block, confirmed, token, trusted, live)
        assert digest(upload) == digest(document) == initial
        assert not any(entry.is_symlink() for entry in f.c.data_dir.rglob("*"))
        shutil.copytree(f.c.data_dir, data)
    # No producer files, host receipts, live token file or HTTPS peer remain.
    assert not source.exists() and not (data / "producer").exists() and not (data / "trials").exists()
    fresh = access_file(data.parent)
    with history(args, f, data, fresh) as (restored, session):
        assert session["selected_native_available"] is True
        restore(browser, restored, confirmed, fresh.read_text(), trusted, cold)
    assert live.read_bytes() == cold.read_bytes() == trusted.content
    independent(cold, trusted, case)
    assert digest(live) == digest(cold) == trusted.pin and digest(document) == initial
    print("delivery evidence", json.dumps(dict(
        project=f.project, session=f.sid, root=f.base["id"], source=f.base["source_commit_id"],
        input_sha256=initial, root_sha256=trusted.root_pin, root_manifest=meta["parent"]["manifest_sha256"],
        request=item["request_id"], candidate=meta["candidate_id"], manifest=meta["manifest_sha256"],
        confirmation=confirmed["confirmation"]["confirmation_id"], native_sha256=trusted.pin,
        assets={a["name"]: a["sha256"] for a in meta["artifacts"]}), sort_keys=True))
    print("one private confirmation, original + four assets unchanged, replay/download new edits 0,",
          "history without producer or model, approvals/slices/print queue 0")
    return {f.sid, f.project, f.base["id"], item["request_id"], meta["candidate_id"], meta["manifest_sha256"],
            confirmed["confirmation"]["confirmation_id"], trusted.pin, initial}


def main():
    args = arguments(__doc__)
    cases = (Case((80, 50, 12, 11, 8, 25, 16, 4), 2), Case((66, 42, 9, 27, 17, 19, 12, 3.25), 1.5))
    with TemporaryDirectory() as tmp, chromium() as browser:
        folder = Path(tmp)
        documents = make_documents(folder / "inputs")
        seen = set()
        for name, case, doc in zip(("Alpha", "Beta"), cases, documents, strict=True):
            identifiers = run(args, browser, case, doc, folder / name)
            assert len(identifiers) == 9 and identifiers.isdisjoint(seen)
            seen.update(identifiers)
    print("two same-named inputs, two exact browser downloads restored, online calls 0, APIs stopped")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    main()

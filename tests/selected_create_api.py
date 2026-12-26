"""Blank conversation -> question -> one native root -> selected edit.

Synthetic text, the normal settings + /messages handlers, SQLite/Git and a
controlled socket peer. Only the trusted numeric FreeCAD worker runs, never
an uploaded input. Default uses marker-api and loopback TLS for all proposals.
Before the creation client is integrated, supply --test-bin pointing at the
pcb-inspect Rust libtest executable. Only creation proposals then use a local
test socket in a separate test process. No such hook exists in marker-api.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from hashlib import sha256
from http.client import HTTPConnection, RemoteDisconnected
import json
import os
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingUnixStreamServer
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import selected_continuation_api as ct
import selected_import_api as fx
import selected_native_api as native
from selected_native_export import measure_copy
from cad_samples.selected_drivers.continuation import PocketResume
from cad_samples.selected_drivers.rect import _run_native

KIND = "rect-pocket-create-v1"
SCHEMA = "rect-pocket-create-input/v1"
BLANK = dict(expected_input_revision=0, base_preview_id=None, source_commit_id=None)
FIELDS = ("stock_length_mm", "stock_width_mm", "stock_thickness_mm",
          "pocket_length_mm", "pocket_width_mm", "pocket_depth_mm")
OPEN = "做一块长84毫米、宽54毫米、厚13毫米的板，顶面居中开一个长26毫米、宽18毫米的矩形盲槽。"
FULL = OPEN[:-1] + "，槽深4毫米。"
OTHER = "做一块板，板长72.5毫米，板宽43.5毫米，板厚9.5毫米，顶面居中开一个矩形盲槽，槽长20.5毫米，槽宽13.5毫米，槽深2.75毫米。"
ALPHA = ([84, 54, 13, 29, 18, 26, 18, 4], 1.5, 57096, 56394)
BETA = ([72.5, 43.5, 9.5, 26, 15, 20.5, 13.5, 2.75], .75, 29199.5625, 28992)
VARIANT = ([86, 54, 13, 30, 18, 26, 18, 4], 1.5, 58500, 57798)
ASK = dict(kind="ask", missing=["pocket_depth_mm"])
LIVE = dict(MARKER_SELECTED_POCKET_CREATE=KIND, MARKER_SELECTED_POCKET_CONTINUATION="live-v1")


@contextmanager
def test_router(f, binary, decide):
    """Test build only. No credentials, file content or identifiers at the peer."""
    problems = []

    class Peer(StreamRequestHandler):
        def handle(self):
            try:
                payload = json.loads(self.rfile.read(4097), object_pairs_hook=ct.unique)
                assert set(payload) == {"instructions", "input"} and payload["instructions"] == KIND
                data = payload["input"]
                f.calls.append(("mock", "create-answer" if data["pending"] else "create"))
                action = decide(data, None, f.waiting, f.release)
                if action is not None:
                    self.wfile.write(json.dumps({"decision": action}).encode())
            except Exception as error:
                problems.append(error)

    def start():
        c = f.c
        env = dict(os.environ, MARKER_CREATE_TEST_DATA=str(c.data_dir), MARKER_CREATE_TEST_CAD=c.api_args[-1])
        c.api = subprocess.Popen([str(binary.resolve()), "--exact", "api::pcb_trial::create::tests::controlled_router",
                                  "--ignored", "--nocapture"], env=env, cwd=fx.http_contract.ROOT, bufsize=0,
                                 stdout=subprocess.PIPE, stderr=c.api_stderr)
        c.processes.append(c.api)
        while True:
            line = fx.http_contract.read_line(c.api).decode()
            if "LISTENING " in line:
                c.url = line.split("LISTENING ")[1]
                assert c.url.startswith("http://127.0.0.1:")
                break

    with ThreadingUnixStreamServer(str(f.c.data_dir/"model.sock"), Peer) as peer, patch.object(f.c, "start_api", start):
        worker = Thread(target=peer.serve_forever, args=(.05,))
        worker.start()
        try:
            yield
        finally:
            f.release.set()
            peer.shutdown()
            worker.join()
            (f.c.data_dir/"model.sock").unlink()
    if problems:
        raise problems[0]


def proposal(case):
    dims = case[0]
    return dict(kind="create", dimensions=dict(zip(FIELDS, dims[:3]+dims[5:], strict=True)))


@contextmanager
def live(args, f):
    f.observed, f.sizes, f.handles = [], [], []
    f.action, f.block, f.fault_model = None, False, None

    def decide(data, schema, waiting, release):
        if data["schema"] != SCHEMA:
            return ct.decide(f, data, waiting, release)
        assert set(data) == {"schema", "text", "known_mm", "pending"}
        f.observed.append(data)
        action = f.action
        if f.block:
            waiting.set()
            assert release.wait(15)
        return action

    def audit(data, schema, instructions, size):
        envelope = json.dumps([data, schema, instructions])
        for key in [f.token, str(f.base_dir), f.project, f.sid, "model.FCStd", "source_context", "fixture-only"]:
            assert key not in envelope
        assert size > 0
        f.sizes.append(size)

    kwargs = {} if args.test_bin else {"audit_create": audit}
    with fx.loopback(f.base_dir, decide, **kwargs) as transport:
        f.endpoint, f.calls, f.waiting, f.release = transport
        router = test_router(f, args.test_bin, decide) if args.test_bin else nullcontext()
        with router, patch.dict(os.environ, LIVE), fx.producer(f, f.endpoint) as sock:
            f.sock = sock
            yield
        if not args.test_bin:
            assert len(f.sizes) == len(f.observed)


@contextmanager
def cold_peer(f, create=True):
    # Keep a real listener for the whole cold replay, including its negative
    # controls. No proposal or host frame is expected on either transport.
    with TemporaryDirectory(dir=f.base_dir) as tmp, patch.object(f, "base_dir", Path(tmp)), \
            fx.loopback(f.base_dir, lambda *_: None) as (endpoint, calls, _, _), \
            patch.dict(os.environ, LIVE if create else {}), fx.producer(f, endpoint) as sock:
        yield
        fx.quiet(sock)
        assert not calls


def message(f, text, reply=None):
    target = dict(project_id=f.project)
    if reply is not None:
        target["reply_to"] = reply
    return dict(submission_id=str(uuid4()), text=text, attachments=[], source_context=BLANK, pocket_create=target)


def post(f, data):
    return fx.post(f.c, f.path+"/messages", data, f.headers)


def rows(f, sql, args=()):
    with closing(sqlite3.connect(f"file:{f.c.data_dir}/state.sqlite3?mode=ro", uri=True)) as db:
        return db.execute(sql, args).fetchall()


def blank(f, available=True):
    info = f.c.request("GET", f.path)
    assert "selected_import_available" not in info and "selected_root" not in info
    assert info.get("selected_create_available", False) is available
    if available:
        assert info["pcb_trial_available"] and info["selected_agent_mode"] == fx.MODE
    assert not info.get("current_preview_id") and info["input_revision"] == 0
    assert not any(fx.counts(f.c).values()) and not rows(f, "SELECT * FROM pcb_trials")
    assert not rows(f, "SELECT * FROM preview_source_commits")
    assert not f.queries.stat().st_size


def receipt(f, data, record):
    assert record["text"] == data["text"] and record["submission_id"] == data["submission_id"]
    assert record["source_context"] == BLANK and record["attachments"] == [] and "pcb_trial" not in record
    dispatch = record["source_dispatch"]
    assert dispatch["project_id"] == f.project and dispatch["status"] == "pocket_create"
    assert dispatch["reply_to"] == data["pocket_create"].get("reply_to")
    rid = dispatch["request_id"]
    assert str(UUID(rid)) == rid
    assert rows(f, """SELECT c.request_id,c.outcome,c.preceding_message_id,i.attempt_id
                    FROM conversation_messages m JOIN conversation_source_inputs i ON i.message_id=m.id
                    JOIN selected_provider_calls c ON c.session_id=m.session_id AND c.submission_id=m.submission_id
                    AND c.request_sha256=m.request_sha256 WHERE m.id=?""", (record["id"],)) == [
        (rid, "committed", f.history[-1]["id"] if f.history else 0, dispatch.get("attempt_id"))]
    f.history.append(record)
    assert f.c.request("GET", f.path+"/messages") == f.history
    assert post(f, data) == (200, record)
    assert post(f, dict(data, text=data["text"]+" "))[0] == 409
    return rid


def ask(f, data, missing=("pocket_depth_mm",), label="槽深"):
    count = len(f.observed)
    f.action = dict(kind="ask", missing=list(missing))
    code, record = post(f, data)
    assert code == 201, (code, record)
    rid = receipt(f, data, record)
    assert record["source_dispatch"] == dict(status="pocket_create", action="ask", request_id=rid,
        project_id=f.project, reply_to=data["pocket_create"].get("reply_to"),
        missing=list(missing), question=f"请补充{label}（毫米）。")
    assert len(f.observed) == count+1
    assert not rows(f, "SELECT * FROM selected_imports")
    blank(f)
    fx.quiet(f.sock)
    return rid


def make_native(f, folder, rid, case, parent=None):
    """Run the fixed worker after receipt of a checked frame. No input document at the root."""
    snapshot = folder/"snapshot"
    snapshot.mkdir(parents=True)
    dims = [round(v*100) for v in case[0]]
    target = dims[-1] + (round(case[1]*100) if parent else 0)
    actual, _ = _run_native(f.events, snapshot, dims, target, rid, parent)
    fx.write_json(folder/"observed.json", actual)
    return snapshot


def bind(f, job):
    dims = [round(n*100) for n in f.case[0]]
    spec = sha256(json.dumps([KIND, dims], separators=(",", ":")).encode("ascii")).hexdigest()
    rid = job["request_id"]
    assert str(UUID(rid)) == rid and all(type(n) is int for n in job["dims100"])
    assert job == dict(kind=KIND, request_id=rid, input_sha256=spec,
                       project_id=f.project, session_id=f.sid, dims100=dims)
    assert rows(f, "SELECT request_id,state,input_sha256 FROM selected_imports") == [(rid, "pending", spec)]
    assert rows(f, "SELECT outcome FROM selected_provider_calls WHERE request_id=?", (rid,)) == [("reserved",)]
    assert not f.events.diagnostics
    f.binding = dict(kind=fx.KIND, input_sha256=spec, dims100=dims,
                     chain_sha256=fx.fingerprint(["Body", "Stock", "Sketch", "Pocket"]))
    f.uid = "local-pocket-"+rid


def root_packet(f, job):
    folder = make_native(f, f.base_dir/"root", job["request_id"], f.case)
    f.root_hash = fx.digest(folder/"model.FCStd")
    assert f.binding["input_sha256"] != f.root_hash
    return fx.package(f, job)


def reopen(case, content, pin, depth):
    # Only generated bytes, already compared to the actual HTTP download.
    # Independent verification processes are separate from host execution counts.
    dims, _, root_volume, _ = case
    area = dims[5]*dims[6]
    observed = measure_copy(content, expected_sha256=pin)
    for measured, d in zip(observed, (depth, depth+.5, depth+.5), strict=True):
        expected = [*dims[:7], d, -d, -d, area, root_volume-area*(d-dims[-1]), dims[2]-d]
        assert all(abs(x-y) <= 1e-4 for x, y in zip(expected, measured, strict=True))
    print(f"FreeCAD copy {depth:g} mm, {observed[0][-2]:.11g} mm3, bottom {observed[0][-1]:g} mm, "
          "edit/save/reopen passed", flush=True)


def lose_201(f, data):
    # No read of the response body. The simultaneous follower and history
    # must recover the sole receipt independently.
    with closing(HTTPConnection("127.0.0.1", urlsplit(f.c.url).port, timeout=55)) as conn:
        conn.request("POST", f.path+"/messages", json.dumps(data), {**f.headers, "Content-Type": "application/json"})
        with conn.getresponse() as response:
            assert response.status == 201, (response.status, response.read()[:256])


def ready(f, data, pool):
    count = len(f.observed)
    f.action = proposal(f.case)
    lost = pool.submit(lose_201, f, data)
    job, wire = fx.receive(f.sock)
    bind(f, job)
    blank(f, available=False)
    info = f.c.request("GET", f.path)
    assert info["pcb_trial_available"] and info["selected_agent_mode"] == fx.MODE
    follower = pool.submit(post, f, data)
    assert post(f, dict(data, text=data["text"]+" "))[0] == 409
    assert post(f, message(f, FULL))[0] == 409
    packet = root_packet(f, job)
    fx.reply(f.sock, wire, packet)
    lost.result()
    status, record = follower.result()
    assert status == 200, (status, record)
    rid = receipt(f, data, record)
    assert rid == job["request_id"]
    f.base, = f.c.request("GET", f.path+"/previews")
    dims = f.case[0]
    root = dict(kind=fx.KIND, preview_id=f.base["id"], source_commit_id=f.base["source_commit_id"],
                input_revision=1, manifest_sha256=f.version["manifest_sha256"], cad_identity=f.version["identity"],
                depth_mm=dims[-1], max_depth_mm=dims[2]-1, floor_area_mm2=dims[5]*dims[6],
                input_sha256=f.binding["input_sha256"])
    assert root["cad_identity"]["model_uid"] == f.uid
    assert record["source_dispatch"] == dict(status="pocket_create", action="ready", request_id=rid,
        project_id=f.project, reply_to=data["pocket_create"].get("reply_to"),
        attempt_id=f.base["attempt_id"], selected_root=root)
    info = f.c.request("GET", f.path)
    assert info["selected_root"] == root and not info.get("selected_create_available") and info["input_revision"] == 1
    ct.capability(f, "live-v1")
    assert rows(f, "SELECT state,root_id FROM selected_imports") == [("ready", root["preview_id"])]
    assert rows(f, "SELECT commit_id FROM preview_source_commits") == [(root["source_commit_id"],)]
    assert not rows(f, "SELECT * FROM pcb_trials")
    assert fx.counts(f.c) == dict(attempts=1, previews=1, remote_worker_jobs=0, model_approvals=0,
                                  slice_jobs=0, print_queue=0)
    for name in ("model.FCStd", "model.brep", "model.stl", "model.glb"):
        url = "/v1/previews/"+root["preview_id"]+"/artifacts/"+name
        content = f.c.request("GET", url, raw=True)
        assert content == (f.base_dir/"root/snapshot"/name).read_bytes()
        if name == "model.FCStd":
            reopen(f.case, content, f.root_hash, dims[-1])
    assert post(f, message(f, FULL))[0] == 409
    assert len(f.observed) == count+1 and not f.queries.stat().st_size
    fx.quiet(f.sock)
    print(f"root {dims[-1]:g} mm, {f.shape.Volume():.11g} mm3, lost 201 + replay 200, "
          f"one attempt / preview / source, native {f.root_hash}", flush=True)
    return record


def edit(f, pool):
    # Reuse the existing private child packet and confirmation assertions, but
    # make each native document *from its exact archived parent* on demand.
    package = fx.package

    def first(owner, job, version):
        assert owner is f and version == f.version
        parent = (f.base_dir/"root/snapshot/model.FCStd").read_bytes()
        make_native(f, f.base_dir/"child", job["request_id"], f.case, (parent, f.root_hash))
        return package(f, job, version)

    with patch.object(fx, "package", first):
        p = f.parent = native.edit(f, pool, f.sock, f.calls)
    native.confirm(f, p, pool)
    native.verify(f, p)
    ct.save_evidence(f, p)
    reopen(f.case, p.content, p.item["native_file"]["sha256"], p.depth)
    if f.case == ALPHA:
        def next_copy(out, case):
            assert case[0][-1] == p.depth == 5.5
            make_native(f, out/"child", out.name, case, (p.content, native.digest(p.content)))

        with patch.object(fx, "generate", next_copy):
            q = ct.submit(f, f.sock, f.calls, pool, p, step=.5)
        assert q.item["after_mm"] == 6 and abs(q.item["removed_mm3"]-234) < 1e-4
        assert abs(json.loads(q.manifest)["volume_mm3"]-56160) < 1e-4
        assert q.item["parent"]["manifest_sha256"] == native.digest(p.manifest)
        reopen(f.case, q.content, q.item["native_file"]["sha256"], 6)
    assert f.c.request("GET", f.path)["current_preview_id"] == f.base["id"]
    assert fx.counts(f.c) == dict(attempts=1, previews=1, remote_worker_jobs=0, model_approvals=0,
                                  slice_jobs=0, print_queue=0)


@contextmanager
def session(args, case=ALPHA):
    with TemporaryDirectory() as scratch, fx.workspace(args, Path(scratch), case) as f:
        native.observe_cad(f, Path(scratch))
        f.events, f.history = PocketResume(f.project, f.sid), []
        # Do not leave long fault runs blocked on an unread diagnostic pipe.
        with (f.base_dir/"api.log").open("wb") as f.c.api_stderr:
            yield f


def settings(f, clear=False):
    action = dict(action="clear") if clear else dict(action="save", key="fixture-B",
                                                    model="demo", base=f.endpoint+"/b/v1")
    code, reply = fx.post(f.c, "/v1/provider", action, {"x-workbench-access": f.token})
    assert code == 200 and reply["selected_only"]
    if not clear:
        assert f.headers["x-provider-version"] != reply["version"]
        f.headers = {**f.headers, "x-provider-version": reply["version"]}


def success(args, pool, case):
    with session(args, case) as f:
        with live(args, f):
            blank(f)
            expected = [dict(schema=SCHEMA, text=OPEN if case == ALPHA else OTHER, known_mm={}, pending=[])]
            if case == ALPHA:
                first = message(f, OPEN)
                q = ask(f, first)
                data = message(f, "4 毫米", q)
                known = proposal(case)["dimensions"]
                del known["pocket_depth_mm"]
                expected.append(dict(schema=SCHEMA, text="4 毫米", known_mm=known, pending=ASK["missing"]))
            else:
                data = message(f, OTHER)
            record = ready(f, data, pool)
            assert f.observed == expected
            assert [phase for _, phase in f.calls] == ["create"] + (["create-answer"] if case == ALPHA else [])
            edit(f, pool)
            count = 3 if case == ALPHA else 2
            assert sum(d["stage"] == "freecad_process" for d in f.events.diagnostics) == count
            assert sum(d["stage"] == "recompute" for d in f.events.diagnostics) == 4+3*(count-1)
            assert len(f.calls) == len(expected)+count == f.queries.stat().st_size+len(expected)
            assert all(ev["outcome"] == "ok" for ev in f.events.diagnostics)
            settings(f)
            assert post(f, data) == (200, record)
            settings(f, clear=True)
            assert post(f, data) == (200, record)
            if case == ALPHA:
                assert post(f, first) == (200, f.history[0])
            assert len(f.calls) == len(expected)+count
            transport = "test socket" if args.test_bin else f"local HTTPS bytes {f.sizes}"
            print(f"creation proposals {len(expected)} via {transport}, selected HTTPS/projections {count}, "
                  f"host native processes {count}, independent copy checks {count}", flush=True)
        # Restart with the ordinary binary, no host or credentials. Receipts
        # are durable. A new request cannot infer capability from a prior root.
        f.c.start_api()
        assert fx.post(f.c, f.path+"/messages", data) == (200, record)
        assert fx.post(f.c, f.path+"/messages", message(f, FULL))[0] == 409
        cold = f.c.request("GET", f.path)
        assert cold["selected_root"] == record["source_dispatch"]["selected_root"]
        assert "selected_create_available" not in cold and "pcb_trial_available" not in cold
        assert f.c.request("GET", f.path+"/messages")[:len(f.history)] == f.history
        f.c.stop(f.c.api)
        # A specification and its compact JSON bytes have identical hashes.
        # The latter cannot claim a creation receipt on a file-only restart.
        with cold_peer(f, create=False):
            spec = json.dumps([KIND, f.binding["dims100"]], separators=(",", ":")).encode("ascii")
            status, error = fx.put(f, data["submission_id"], spec)
            assert status == 409 and error["error"]["code"] == "submission_conflict"


def preflight(f):
    data = message(f, FULL)
    assert "selected_create_available" not in f.c.request("GET", f.sibling)
    assert fx.post(f.c, f.sibling+"/messages", data, f.headers)[0] == 409
    assert fx.put(f, str(uuid4()), b"not an upload")[0] == 409
    for route in (f.path+"/message-files/", "/v1/projects/"+f.project+"/step-sessions/"):
        with closing(HTTPConnection("127.0.0.1", urlsplit(f.c.url).port, timeout=10)) as conn:
            conn.request("PUT", route+str(uuid4()), b"x", {"x-content-sha256": sha256(b"x").hexdigest()})
            with conn.getresponse() as reply:
                assert reply.status == 409 and json.load(reply)["error"]["code"] == "pocket_create_text_only"
    assert not rows(f, "SELECT * FROM conversation_files")
    for headers in [{}, {**f.headers, "x-workbench-access": "invalid"},
                    {**f.headers, "origin": "https://invalid.example"}, {**f.headers, "sec-fetch-site": "cross-site"},
                    {**f.headers, "x-provider-version": "expired"}, {**f.headers, "x-selected-agent": "replay-v1"}]:
        assert fx.post(f.c, f.path+"/messages", data, headers)[0] in (403, 409)
    assert post(f, {k: v for k, v in data.items() if k != "pocket_create"})[0] == 403
    file = dict(session_id=f.sid, file_id=str(uuid4()), version="1", sha256="a"*64, byte_length=1,
                media_type="application/octet-stream")
    annotation = dict(id="a", preview_id="b", source=dict(kind="annotation", annotation_id="c"))
    for change in [dict(pocket_create=dict(project_id=str(uuid4()))),
                   dict(pocket_create=dict(project_id=f.project, dimensions={})), dict(pocket_create=None),
                   dict(pcb_trial=dict(project_id=f.project, manifest_sha256="a"*64)), dict(files=[file]),
                   dict(attachments=[annotation]), dict(source_context=None),
                   dict(source_context=dict(BLANK, expected_input_revision=1)),
                   dict(source_context=dict(BLANK, source_commit_id="b"*40, base_preview_id=str(uuid4()))),
                   dict(source_context=dict(BLANK, clarification_of=str(uuid4())))]:
        assert post(f, {**data, **change})[0] in (409, 422)
    for text in ["4 毫米", FULL+"再加孔", FULL.replace("居中", ""), FULL.replace("一个", "两个"),
                 FULL.replace("槽深4", "槽深13"), FULL.replace("槽深4", "槽深4.000"),
                 FULL.replace("长84", "长84.01"), FULL+" "*512]:
        assert post(f, message(f, text))[0] == 422
    assert not f.calls and not rows(f, "SELECT * FROM selected_provider_calls")
    blank(f)
    fx.quiet(f.sock)


def refused(args, pool):
    with session(args) as f, live(args, f):
        preflight(f)
        dimensions = proposal(ALPHA)["dimensions"]
        swapped = {**dimensions, "pocket_length_mm": 18, "pocket_width_mm": 26}
        wrong = {**dimensions, "pocket_depth_mm": 4.5}
        for text, action in [(OPEN, proposal(ALPHA)), (FULL, dict(kind="create", dimensions=swapped)),
                             (FULL, dict(kind="create", dimensions=wrong)), (FULL, ASK),
                             (FULL, dict(kind="reject", reason="unsupported_request"))]:
            f.action, n = action, len(f.calls)
            data = message(f, text)
            outcome = post(f, data)
            assert outcome[0] == 422 and post(f, data) == outcome
            assert post(f, dict(data, text=text+" "))[0] == 409
            assert len(f.calls) == n+1 and not rows(f, "SELECT * FROM selected_imports")
        assert not f.c.request("GET", f.path+"/messages")
        multi = message(f, OPEN.replace("、厚13毫米", ""))
        h = ask(f, multi, ("stock_thickness_mm", "pocket_depth_mm"), "板厚、槽深")
        n = len(f.calls)
        for text in ["4毫米", "厚13毫米，槽深4毫米", "板宽54毫米", FULL]:
            assert post(f, message(f, text, h))[0] == 422
        assert len(f.calls) == n
        h2 = ask(f, message(f, "板厚13毫米", h))
        assert f.observed[-1]["pending"] == ["stock_thickness_mm", "pocket_depth_mm"]
        assert f.observed[-1]["known_mm"] == {k: v for k, v in dimensions.items() if k not in f.observed[-1]["pending"]}
        assert post(f, message(f, "4毫米", h))[0] == 409
        assert post(f, message(f, "4毫米", str(uuid4())))[0] == 409
        settings(f)
        assert post(f, message(f, "4毫米", h2))[0] == 409
        assert post(f, multi) == (200, f.history[0])
        assert len(f.calls) == n+1
        # A fresh complete message gets no evidence from either old question.
        f.case = BETA
        h3 = ask(f, message(f, OTHER.replace("板厚9.5毫米，", "")), ("stock_thickness_mm",), "板厚")
        assert post(f, message(f, OTHER, h3))[0] == 422
        f.case = VARIANT
        data = message(f, FULL.replace("长84毫米", "长86mm"))
        ready(f, data, pool)
        assert f.observed[-1] == dict(schema=SCHEMA, text=data["text"], known_mm={}, pending=[])
        assert len(f.calls) == n+3
        print("authorization, exact proposals, history, multiple omissions and independent intent passed", flush=True)


def interrupt(f, fault):
    if fault == "settings":
        settings(f)
    else:
        assert fault == "history"
        body = dict(submission_id=str(uuid4()), text="仅记录一条普通备注", attachments=[])
        code, row = fx.post(f.c, f.path+"/messages", body)
        assert code == 201 and "source_dispatch" not in row
        f.history.append(row)


def pre_handoff(args, pool, fault):
    with session(args) as f, live(args, f):
        f.block, f.action = True, proposal(f.case)
        data = message(f, FULL)
        pending = pool.submit(post, f, data)
        assert f.waiting.wait(12)
        try:
            assert rows(f, "SELECT outcome FROM selected_provider_calls") == [("reserved",)]
            follower = pool.submit(post, f, data)
            assert post(f, dict(data, text=OPEN))[0] == 409
            if fault == "question":
                # An independent, valid H keeps the blank session eligible.
                # Only the changed predecessor fences the in-flight complete turn.
                f.block = False
                ask(f, message(f, OPEN))
            else:
                interrupt(f, fault)
        finally:
            f.release.set()
        result = pending.result()
        assert result[0] == 409 and follower.result() == post(f, data) == result
        assert result[1]["error"]["code"] == ("provider_changed" if fault == "settings" else "stale_selection")
        blank(f, available=fault != "history")
        if fault == "history":
            assert post(f, message(f, FULL))[0] == 409
        assert len(f.calls) == (2 if fault == "question" else 1)
        assert not f.events.diagnostics and not rows(f, "SELECT * FROM selected_imports")
        assert f.c.request("GET", f.path+"/messages") == f.history
        fx.quiet(f.sock)
        print(f"{fault} during proposal, {len(f.calls)} proposal(s), zero root handoffs", flush=True)


def post_handoff(args, pool, fault):
    with session(args) as f:
        with live(args, f):
            data, f.action = message(f, FULL), proposal(f.case)
            pending = pool.submit(post, f, data)
            job, wire = fx.receive(f.sock)
            bind(f, job)
            if fault in ("settings", "history"):
                interrupt(f, fault)
            elif fault == "binding":
                # Same geometry and spec hash, wrong generated chain.
                f.binding["chain_sha256"] = "0"*64
            elif fault == "dimensions":
                # A fully consistent but different centered board with the
                # requested specification hash copied onto its provenance.
                f.case = VARIANT
                f.binding["dims100"] = [round(v*100) for v in f.case[0]]
            elif fault == "rollback":
                with closing(sqlite3.connect(f.c.data_dir/"state.sqlite3")) as db, db:
                    db.execute("""CREATE TRIGGER abort_settle BEFORE UPDATE ON selected_provider_calls
                        WHEN NEW.outcome='committed' AND EXISTS(SELECT 1 FROM selected_imports WHERE state='ready')
                        AND EXISTS(SELECT 1 FROM conversation_source_inputs WHERE attempt_id IS NOT NULL)
                        BEGIN SELECT RAISE(ABORT,'Fail final registration'); END""")
            else:
                raise AssertionError(fault)
            fx.reply(f.sock, wire, root_packet(f, job))
            result = pending.result()
            assert result[0] == 409 and result[1]["error"]["code"] == "selected_provider_uncertain"
            assert post(f, data) == result and post(f, message(f, FULL))[0] == 409
            assert len(f.calls) == 1 and rows(f, "SELECT outcome FROM selected_provider_calls") == [("unknown",)]
            assert rows(f, "SELECT state,root_id FROM selected_imports") == [("pending", None)]
            assert not rows(f, "SELECT * FROM snapshot_artifacts")
            assert f.c.request("GET", f.path+"/messages") == f.history
            blank(f, available=False)
        # New live peer, new settings and an ordinary binary. A pending slot
        # cannot be taken over even though revision and formal attempts are 0.
        with cold_peer(f):
            blank(f, available=False)
            assert post(f, data) == result and post(f, message(f, FULL))[0] == 409
            assert len(rows(f, "SELECT * FROM selected_provider_calls")) == 1
        print(f"{fault} after handoff, pending through restart, no partial root", flush=True)


def cold_turns(args):
    with session(args) as f:
        with live(args, f):
            first = message(f, OPEN)
            h = ask(f, first)
        # The question is still trusted history, but the previous process's
        # generation cannot authorize a new answer or open the upload gate.
        with cold_peer(f, create=False):
            assert "selected_import_available" not in f.c.request("GET", f.path)
            assert fx.put(f, str(uuid4()), b"history exists")[0] == 409
        with cold_peer(f):
            blank(f)
            assert post(f, first) == (200, f.history[0])
            code, error = post(f, message(f, "4 毫米", h))
            assert code == 409 and error["error"]["code"] == "provider_changed"
        # Fault injection in the stopped synthetic DB. The immutable source
        # receipt and proposal are untouched but the original text disagrees.
        with closing(sqlite3.connect(f.c.data_dir/"state.sqlite3")) as db, db:
            assert db.execute("UPDATE conversation_messages SET text=? WHERE id=?",
                              (OPEN.replace("84", "86"), f.history[0]["id"])).rowcount == 1
        with cold_peer(f):
            blank(f, available=False)
            assert post(f, first)[0] == post(f, message(f, FULL))[0] == 409
            assert len(rows(f, "SELECT * FROM selected_provider_calls")) == 1
        print("cold question and changed history fail closed", flush=True)


def interrupted(args, pool):
    with session(args) as f:
        with live(args, f):
            data, f.action = message(f, FULL), proposal(f.case)
            pending = pool.submit(post, f, data)
            job, _ = fx.receive(f.sock)
            bind(f, job)
            f.c.stop(f.c.api)
            try:
                pending.result()
            except (RemoteDisconnected, ConnectionResetError):
                pass
            else:
                raise AssertionError("expected a lost connection")
        with cold_peer(f):
            blank(f, available=False)
            status, error = post(f, data)
            assert status == 409 and error["error"]["code"] == "selected_provider_uncertain"
            assert post(f, message(f, FULL))[0] == 409
            assert rows(f, "SELECT outcome FROM selected_provider_calls") == [("reserved",)]
            assert rows(f, "SELECT state FROM selected_imports") == [("pending",)]
        print("process lost after handoff, one durable pending slot and no second dispatch", flush=True)


def modes(args):
    with session(args) as f, fx.loopback(f.base_dir, lambda *_: None) as (endpoint, calls, _, _):
        for env in [dict(MARKER_SELECTED_POCKET_CONTINUATION="live-v1"),
                    dict(MARKER_SELECTED_POCKET_CREATE=KIND),
                    {**LIVE, "MARKER_SELECTED_POCKET_CREATE": "typo"}]:
            with patch.dict(os.environ, env), fx.producer(f, endpoint) as sock:
                info = f.c.request("GET", f.path)
                assert "selected_create_available" not in info
                assert bool(info.get("selected_import_available")) == ("MARKER_SELECTED_POCKET_CREATE" not in env)
                assert post(f, message(f, FULL))[0] == 409
                assert not calls and not rows(f, "SELECT * FROM selected_provider_calls")
                fx.quiet(sock)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    parser.add_argument("--test-bin", type=Path, help="optional pcb-inspect libtest for creation proposals only")
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    allow = ("PATH", "HOME", "TMPDIR", "LANG", "XDG_CACHE_HOME", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS")
    print("Controlled private host with FreeCAD, creation proposals via",
          "libtest synthetic transport" if args.test_bin else "local HTTPS", flush=True)
    with patch.dict(os.environ, {k: os.environ[k] for k in allow if k in os.environ}, clear=True), \
            ThreadPoolExecutor(5) as pool:
        modes(args)
        for case in [ALPHA, BETA]:
            success(args, pool, case)
        refused(args, pool)
        cold_turns(args)
        interrupted(args, pool)
        for fault in ("history", "settings", "question"):
            pre_handoff(args, pool, fault)
        for fault in ("history", "settings", "binding", "dimensions", "rollback"):
            post_handoff(args, pool, fault)


if __name__ == "__main__":
    main()

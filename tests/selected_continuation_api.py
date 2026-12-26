"""One authorized, explicit parent-to-child pocket edit on real HTTP + SQLite.

Only generated synthetic FreeCAD documents, local BREP projections and a
loopback HTTPS Responses simulator. The anonymous socket peer is controlled.
It checks the exact archived bytes and produces independent known geometry.
It never opens uploaded documents or claims a production native reopen.
"""
import argparse
from base64 import b64decode, b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import copy, deepcopy
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import selected_import_api as fx
import selected_native_api as native
from selected_native_api import digest


def origin(p):
    return dict(kind="candidate", request_id=p.rid, candidate_id=p.item["candidate_id"],
                manifest_sha256=digest(p.manifest))


def message(f, p, text="再深1mm"):
    data = fx.message(f, text)
    data["pcb_trial"]["origin"] = origin(p)
    return data


def save_evidence(f, p):
    assets = {a["name"]: f.c.request("GET", a["download_url"], raw=True) for a in p.item["artifacts"]}
    p.brep, p.index = assets["model.brep"], assets["geometry-index.json"]
    p.version = dict(identity=p.item["identity"], manifest_sha256=digest(p.manifest),
                     fcstd_sha256=digest(p.content))
    p.depth = p.item["after_mm"]
    p.floor, = [row["reference"] for row in json.loads(p.index)["faces"] if all(
        abs(row["description"]["bbox_mm"][key][2]+p.depth) < 1e-5 for key in ("min", "max"))]
    assert p.floor["preview_id"] == p.item["candidate_id"]
    assert p.floor != f.face and p.version["identity"]["geometry_sha256"] == digest(p.brep)
    p.root_message = fx.state(f, p.rid)["root_message_id"]


def decide(f, data, waiting, release):
    if data["driver"]["current_mm"] == f.case[0][-1]:
        return fx.response(f, data)
    p = f.parent
    assert data["feature"] == "Pocket" and data["pending"] == ["operand_mm"]
    assert data["driver"] == dict(driver_id="Pocket.Length", current_mm=p.depth,
                                  range_mm=[p.depth, f.case[0][2]-1], resolution_mm=.01,
                                  frame="assembly", axis="Z", effect_sign=-1, ops=["add"])
    step = {"再深1mm": 1, "再加深 0.5 毫米": .5}[data["text"]]
    for private in [f.token, str(f.base_dir), f.sid, f.project, f.uid, p.rid, p.receipt["confirmation_id"],
                    p.item["candidate_id"], digest(p.content), digest(p.manifest), f.root_hash, "Face11",
                    "binding", "reference", "anchor_mm", "model.FCStd", "parent_archive", "base64"]:
        assert private not in json.dumps(data)
    assert data["selection_id"] not in [f.selection, *f.handles]
    f.handles.append(data["selection_id"])
    if f.fault_model == "timeout":
        waiting.set()
        release.wait(35)
        return None
    return dict(kind="edit", driver_id="Pocket.Length", op="add",
                selection_id=f.handles[0] if f.fault_model == "stale" else data["selection_id"],
                operand_mm=2 if f.fault_model == "value" else step)


@contextmanager
def server(f, mode, *, audit_selected=None):
    with fx.loopback(f.base_dir, lambda data, _, a, b: decide(f, data, a, b),
                     audit_selected=audit_selected) as transport:
        endpoint, calls, f.waiting, f.release = transport
        with patch.dict(os.environ, {"MARKER_SELECTED_POCKET_CONTINUATION": mode}), \
                fx.producer(f, endpoint) as sock:
            yield sock, calls


def capability(f, mode):
    info = f.c.request("GET", f.path)
    assert info["selected_pocket_continuation"] == mode
    assert info["pcb_trial_available"] and info["selected_agent_mode"] == fx.MODE
    assert info["selected_native_available"] and not info.get("selected_import_available")
    assert info["current_preview_id"] == f.base["id"]
    assert "selected_pocket_continuation" not in f.c.request("GET", f.sibling)


def unique(pairs):
    row = dict(pairs)
    assert len(pairs) == len(row)
    return row


def receive(f, sock, p, rid, step=1):
    with sock.makefile("rb") as stream:
        line = stream.readline(384*1024+1)
    assert 65536 < len(line) <= 384*1024 and line.endswith(b"\n")
    job = json.loads(line, object_pairs_hook=unique)
    pick, archive = job["inspection"], job["parent_archive"]
    assert pick["binding"] == f.binding and pick["cad_reference"] == f.face and pick["message_id"] == p.root_message
    assert pick["anchor_mm"][2] == -f.case[0][-1]
    assert pick["manifest_sha256"] == f.version["manifest_sha256"]
    assert job == dict(kind="rect-pocket-continue-v1", project_id=f.project, request_id=rid,
                       inspection=pick, origin=origin(p), expected_old_mm=p.depth,
                       decision=dict(kind="edit", driver_id="Pocket.Length", selection_id=f.handles[-1],
                                     op="add", operand_mm=step),
                       lineage=dict(root_id=f.base["id"], parent_id=p.item["candidate_id"], before_mm=p.depth,
                                    step_mm=step, after_mm=p.depth+step, total_mm=p.depth+step-f.case[0][-1]),
                       parent_archive=archive)
    expected = dict(root_version=f.version, version=p.version, confirmation_id=p.receipt["confirmation_id"],
                    floor_reference=p.floor)
    if hasattr(p, "upstream"):
        assert p.item["parent"]["identity"] == p.upstream.item["identity"]
        expected["source_base_preview_id"] = p.upstream.item["identity"]["preview_id"]
        assert expected["source_base_preview_id"] not in (f.version["identity"]["preview_id"],
                                                         p.item["candidate_id"])
    for name, value in [("manifest", p.manifest), ("fcstd", p.content), ("brep", p.brep), ("index", p.index)]:
        assert 0 < len(value) <= (32 if name == "fcstd" else 64)*1024
        expected[name+"_base64"] = b64encode(value).decode()
    assert archive == expected
    print(f"wire {len(line)} bytes, exact parent {p.depth:g} mm and all four archived inputs", flush=True)
    return job, digest(line[:-1])


def controlled_child(f, p, job, fault):
    """Build the child separately and diff against the exact archived synthetic parent BREP."""
    out = f.base_dir / job["request_id"]
    out.mkdir()
    dims, _, root_volume, _ = f.case
    area = dims[5]*dims[6]
    before_volume = root_volume - area*(p.depth-dims[-1])
    step = job["decision"]["operand_mm"]
    child = copy(f)
    child.case = ([*dims[:-1], p.depth], step, before_volume, before_volume-area*step)
    child.base_dir, child.face = out, p.floor
    fx.generate(out, child.case)
    (out/"parent.brep").write_bytes(p.brep)
    child.shape = fx.cq.Shape.importBrep(str(out/"parent.brep"))
    assert child.shape.isValid() and abs(child.shape.Volume()-before_volume) < 1e-4
    packet = fx.package(child, job, p.version)
    result = packet["result"]
    snapshot = out/"child/snapshot"
    key = "provenance.json"
    proof = json.loads(b64decode(packet["files"][key]))
    proof["native_checks"]["dims100"][-1] = round(p.depth*100)
    edge = fx.lineage(f.version, p.version, dims[-1], p.depth, p.depth+step)
    mark = proof["mark"]
    mark.update(root_version=f.version, origin=job["origin"], **edge)
    mark["selection"]["anchor_mm"][2] = -p.depth
    # Host selection fingerprints and API selections occupy different scopes.
    mark["decision"]["selection_id"] = fx.fingerprint([p.floor, p.version, p.depth])
    result.update(origin=job["origin"], selection_id=mark["decision"]["selection_id"], **edge)
    if fault == "old_plane":
        mark["selection"]["anchor_mm"][2] = -dims[-1]
        mark["selection"]["reference"] = f.face
    elif fault == "old_dims":
        proof["native_checks"]["dims100"] = f.binding["dims100"]
    fx.write_json(snapshot/key, proof)
    data = (snapshot/key).read_bytes()
    packet["files"][key] = b64encode(data).decode()
    manifest = json.loads((snapshot/"manifest.json").read_bytes())
    result["artifacts"][key] = manifest["artifacts"][key] = dict(bytes=len(data), sha256=digest(data))
    fx.write_json(snapshot/"manifest.json", manifest)
    result["version"] = fx.pin(snapshot)
    packet["native"] = dict(schema="rect-pocket-native/v1",
                            manifest_base64=b64encode((snapshot/"manifest.json").read_bytes()).decode(),
                            fcstd_base64=b64encode((snapshot/"model.FCStd").read_bytes()).decode())
    return packet


def send_lost(f, data):
    path = f.path+"/messages"
    with closing(HTTPConnection("127.0.0.1", urlsplit(f.c.url).port, timeout=60)) as conn:
        conn.request("POST", path, json.dumps(data).encode(), {**f.headers, "Content-Type": "application/json"})
        with conn.getresponse() as r:
            assert r.status == 201, (r.status, r.read()[:300])
            # Lose the response body. Recover with the original submission only.
    code, saved = fx.post(f.c, path, data, f.headers)
    assert code == 200
    assert saved["pcb_trial"]["origin"] == data["pcb_trial"]["origin"]
    return saved


def submit(f, sock, calls, pool, p, *, fault=None, step=1):
    path = f.path+"/messages"
    n, queries = len(calls), f.queries.stat().st_size
    data = message(f, p, {1: "再深1mm", .5: "再加深 0.5 毫米"}[step])
    saved = send_lost(f, data)
    rid = saved["pcb_trial"]["request_id"]
    job, wire = receive(f, sock, p, rid, step)
    packet = controlled_child(f, p, job, fault)
    if fault == "missing":
        del packet["native"]
    elif fault == "sibling":
        packet["result"]["parent"] = f.sibling_candidate.version
    elif fault == "extra":
        packet["result"]["unrelated"] = True
    elif fault == "wire":
        wire = "0"*64
    elif fault == "rollback":
        with closing(sqlite3.connect(f.c.data_dir/"state.sqlite3")) as db, db:
            db.execute("""CREATE TRIGGER fail_q BEFORE INSERT ON pcb_trial_native_files
                       WHEN (SELECT COUNT(*) FROM pcb_trial_artifacts WHERE request_id=NEW.request_id)=4
                       BEGIN SELECT RAISE(ABORT,'Simulated archive failure'); END""")
    fx.reply(sock, wire, packet)
    view = fx.state(f, rid)
    if fault == "rollback":
        with closing(sqlite3.connect(f.c.data_dir/"state.sqlite3")) as db, db:
            db.execute("DROP TRIGGER fail_q")
    assert view["origin"] == origin(p) and view["lineage"] == job["lineage"]
    assert view["root_message_id"] == p.root_message and view["reply_to"] is None
    assert view["manifest_sha256"] == p.root_manifest
    assert fx.post(f.c, path, data, f.headers) == (200, saved)
    assert fx.post(f.c, path, dict(data, text="再深2mm"), f.headers)[0] == 409
    if hasattr(f, "sibling_candidate"):
        changed = deepcopy(data)
        changed["pcb_trial"]["origin"] = origin(f.sibling_candidate)
        assert fx.post(f.c, path, changed, f.headers)[0] == 409
    assert calls[n:] == [("/a/v1/responses", "answer")]
    assert f.queries.stat().st_size == queries+1
    fx.quiet(sock)
    if fault:
        assert view["status"] == "rejected" and view["reason"] == "verification_failed", fault
        native.no_files(f, rid)
        print(f"{fault} rejected with zero partial registrations", flush=True)
        return
    assert view["status"] == "preview_only" and view["confirmation_required"], view.get("reason")
    assert not view["write_supported"]
    item = view["candidate"]
    assert item["parent"] == dict(identity=p.item["identity"], manifest_sha256=digest(p.manifest))
    assert item["before_mm"] == p.depth
    assert item["after_mm"] == item["pocket_depth_mm"] == -item["floor_z_mm"] == p.depth+step
    assert abs(item["removed_mm3"]-f.case[0][5]*f.case[0][6]*step) < 1e-4
    assert item["identity"]["version"] == "rect-pocket-v2" and item["identity"]["model_uid"] == f.uid
    assert item["identity"]["geometry_sha256"] != p.item["identity"]["geometry_sha256"]
    assert len(item["artifacts"]) == 4
    manifest = b64decode(packet["native"]["manifest_base64"])
    content = b64decode(packet["native"]["fcstd_base64"])
    assert item["native_file"]["sha256"] == digest(content) != digest(p.content)
    assert item["manifest_sha256"] == digest(manifest) != digest(p.manifest)
    trial = f.path+"/pcb-trials/"+rid
    confirm = dict(project_id=f.project, manifest_sha256=digest(manifest), candidate_id=item["candidate_id"],
                   submission_id=str(uuid4()))
    download = dict(project_id=f.project, candidate_id=item["candidate_id"], manifest_sha256=digest(manifest),
                    native_sha256=digest(content), confirmation_id=p.receipt["confirmation_id"])
    native.request(f, trial+"/native-download", download, [409])
    q = SimpleNamespace(rid=rid, item=item, confirm=confirm, download=download, path=trial, content=content,
                        manifest=manifest, root_manifest=view["manifest_sha256"], answer=data, saved=saved)
    # A child can become a parent only after its own private confirmation.
    assert fx.post(f.c, path, message(f, q), f.headers)[0] == 409
    native.confirm(f, q, pool)
    native.verify(f, q)
    native.verify(f, p)
    native.conflicts(f, p, q)
    crossed = message(f, q)
    crossed["pcb_trial"]["origin"]["candidate_id"] = p.item["candidate_id"]
    assert fx.post(f.c, path, crossed, f.headers)[0] == 409
    assert len(calls) == n+1 and f.queries.stat().st_size == queries+1
    fx.quiet(sock)
    print(f"confirmed {p.depth:g} -> {p.depth+step:g}, removed {item['removed_mm3']:g} mm3, "
          f"Q sha256={digest(content)}, 1 proposal, 1 projection, 1 dispatch including replay", flush=True)
    return q


def refused(f, p, sock, calls, data=None, *, path=None, headers=None, expected=(409,), reason=None):
    prev = len(calls), f.queries.stat().st_size
    status, error = fx.post(f.c, (path or f.path)+"/messages", data or message(f, p),
                            f.headers if headers is None else headers)
    assert status in expected, (status, error.get("error"))
    if reason:
        assert error["error"]["code"] == reason
    assert (len(calls), f.queries.stat().st_size) == prev
    fx.quiet(sock)


def bad_submissions(f, p, s, sock, calls):
    refused(f, p, sock, calls, path=f.sibling, expected=(403, 409))
    refused(f, p, sock, calls, headers={**f.headers, "x-workbench-access": "incorrect"}, expected=(403,))
    refused(f, p, sock, calls, headers={**f.headers, "origin": "https://invalid.example"}, expected=(403,))
    for key, value in [("request_id", s.rid), ("candidate_id", s.item["candidate_id"]),
                       ("manifest_sha256", digest(s.manifest)), ("manifest_sha256", p.root_manifest)]:
        data = message(f, p)
        data["pcb_trial"]["origin"][key] = value
        refused(f, p, sock, calls, data)
    for key, value in [("project_id", str(uuid4())), ("manifest_sha256", digest(p.manifest)), ("reply_to", s.rid)]:
        data = message(f, p)
        data["pcb_trial"][key] = value
        refused(f, p, sock, calls, data, expected=(409, 422))
    data = message(f, p)
    data["source_context"]["expected_input_revision"] += 1
    refused(f, p, sock, calls, data)
    data = message(f, p)
    data["pcb_trial"]["origin"]["confirmation_id"] = p.receipt["confirmation_id"]
    refused(f, p, sock, calls, data, expected=(422,))
    for text in ("再深", "1毫米", "改成7毫米", "再深+1mm", "再深-1mm", "再深1mm或2mm", "取消", "再深1.001mm", "再深0毫米"):
        refused(f, p, sock, calls, message(f, p, text), expected=(422,))
    for text in ("再深5.01mm", "再深6mm"):
        refused(f, p, sock, calls, message(f, p, text), expected=(422,), reason="outside_driver_range")
    refused(f, p, sock, calls, fx.message(f, "再深1mm"), expected=(409, 422))
    pick = fx.annotation(f, f.face, [23.5, 16, -3.99])
    refused(f, p, sock, calls, fx.message(f, "这个槽再深一点", pick))
    refused(f, p, sock, calls, {**message(f, p), "attachments": [pick]}, expected=(409, 422))
    print("disallowed sources, ambiguous and out-of-range edits: zero proposals, projections and dispatch", flush=True)


def invalid_proposals(f, p, sock, calls):
    # Reuse a previous selection ID, lie about the operand, then actually time
    # out a loopback TLS read. Each durable failure survives the identical retry.
    path = f.path+"/messages"
    old = f.c.request("GET", path)
    queries = f.queries.stat().st_size
    for fault in ("stale", "value", "timeout"):
        f.fault_model = fault
        data = message(f, p)
        n = len(calls)
        code, body = fx.post(f.c, path, data, f.headers)
        if fault == "timeout":
            assert f.waiting.is_set()
            f.release.set()
            assert code == 409 and body["error"]["code"] == "selected_provider_uncertain"
        else:
            assert code == 422 and body["error"]["code"] == "invalid_selected_decision"
        assert fx.post(f.c, path, data, f.headers) == (code, body)
        assert len(calls) == n+1 and f.queries.stat().st_size == queries
        assert f.c.request("GET", path) == old
        fx.quiet(sock)
    f.fault_model = None
    print("stale selection, wrong amount and TLS read timeout: zero new messages or CAD, retries inert", flush=True)


def database(f, p, q):
    with closing(sqlite3.connect(f.c.data_dir/"state.sqlite3")) as db:
        assert db.execute("""SELECT parent_request_id,parent_id,parent_manifest_sha256,
              parent_native_sha256,confirmation_id FROM rect_pocket_parents WHERE request_id=?""", (q.rid,)
                          ).fetchone() == (p.rid, p.item["candidate_id"], digest(p.manifest), digest(p.content),
                                          p.receipt["confirmation_id"])
        assert db.execute("""SELECT root_manifest_sha256,before100,step100,after100
                FROM rect_pocket_lineage WHERE request_id=?""", (q.rid,)).fetchone() == (
            p.root_manifest, round(p.depth*100), 100, round(p.depth*100)+100)
        assert db.execute("""SELECT message_id=root_message_id, reply_to IS NULL
                FROM pcb_trials WHERE request_id=?""", (q.rid,)).fetchone() == (1, 1)
        for sql in ("UPDATE rect_pocket_parents SET parent_id=parent_id WHERE request_id=?",
                    "DELETE FROM rect_pocket_parents WHERE request_id=?",
                    "INSERT OR REPLACE INTO rect_pocket_parents SELECT * FROM rect_pocket_parents WHERE request_id=?"):
            try:
                db.execute(sql, (q.rid,))
            except sqlite3.IntegrityError:
                db.rollback()
            else:
                raise AssertionError("Mutable parent edge")
    messages = f.c.request("GET", f.path+"/messages")
    saved, = [m for m in messages if m["submission_id"] == q.answer["submission_id"]]
    assert saved["pcb_trial"]["origin"] == origin(p)
    for key in ["parent_archive", "manifest_base64", "fcstd_base64", "brep_base64", "index_base64",
                f.token, "fixture-only", str(f.base_dir)]:
        assert key not in json.dumps([messages, fx.state(f, q.rid)])


def uncertain(f, p, sock, calls):
    path = f.path+"/messages"
    n, queries = len(calls), f.queries.stat().st_size
    data = message(f, p)
    saved = send_lost(f, data)
    rid = saved["pcb_trial"]["request_id"]
    receive(f, sock, p, rid)
    sock.shutdown(socket.SHUT_RDWR)
    view = fx.state(f, rid)
    assert view["status"] == "rejected" and view["reason"] == "execution_uncertain"
    assert fx.post(f.c, path, data, f.headers) == (200, saved)
    native.no_files(f, rid)
    assert len(calls) == n+1 and f.queries.stat().st_size == queries+1
    return data, saved


def damaged_copies(f, p, s, q, lost):
    # Mutate only stopped disposable copies, never a live session's files.
    previous = f.c.data_dir
    queries = f.queries.stat().st_size
    for fault in ("unknown_mode", "unloaded", "restart", "root", "root_brep", "parent_file",
                  "parent_receipt", "edge"):
        f.c.data_dir = shutil.copytree(previous, previous.parent/("broken-"+fault))
        with closing(sqlite3.connect(f.c.data_dir/"state.sqlite3")) as db, db:
            if fault == "root":
                db.execute("UPDATE sessions SET input_revision=input_revision+1 WHERE id=?", (f.sid,))
            elif fault == "root_brep":
                db.execute("DROP TRIGGER immutable_artifact_update")
                db.execute("UPDATE snapshot_artifacts SET content=zeroblob(length(content)) "
                           "WHERE preview_id=? AND name='model.brep'", (f.base["id"],))
            elif fault == "parent_file":
                db.execute("DROP TRIGGER freeze_pcb_native")
                db.execute("UPDATE pcb_trial_native_files SET content=zeroblob(length(content)) WHERE request_id=?",
                           (p.rid,))
            elif fault == "parent_receipt":
                db.execute("DROP TRIGGER freeze_pcb_confirmation")
                db.execute("UPDATE pcb_trial_confirmations SET receipt=json_set(receipt,'$.candidate_id',?) "
                           "WHERE request_id=?", (s.item["candidate_id"], p.rid))
            elif fault == "edge":
                db.execute("DROP TRIGGER freeze_rect_pocket_parent")
                db.execute("UPDATE rect_pocket_parents SET confirmation_id=? WHERE request_id=?",
                           (s.receipt["confirmation_id"], q.rid))
        with TemporaryDirectory(dir=previous.parent) as tmp:
            f.base_dir = Path(tmp)
            mode = {"unknown_mode": "unsupported", "unloaded": "live-v1"}.get(fault, "resume-v1")
            with server(f, mode) as (sock, calls):
                if fault in ("unknown_mode", "unloaded", "root", "root_brep"):
                    assert "selected_pocket_continuation" not in f.c.request("GET", f.path)
                if fault == "restart":
                    assert fx.post(f.c, f.path+"/messages", lost[0], f.headers) == (200, lost[1])
                    assert fx.post(f.c, f.path+"/messages", q.answer, f.headers) == (200, q.saved)
                    native.verify(f, q)
                elif fault != "edge":
                    refused(f, p, sock, calls)
                if fault in ("edge", "parent_file", "parent_receipt", "root", "root_brep"):
                    native.request(f, q.path+"/confirm", q.confirm, [409])
                    native.request(f, q.path+"/native-download", q.download, [409])
                    if fault not in ("root", "root_brep"):
                        native.verify(f, s)
                assert not calls and f.queries.stat().st_size == queries
                fx.quiet(sock)
        f.c.data_dir = previous
    print("cold modes, stale R, damaged P and swapped Q confirmation rejected without repeating work after host loss", flush=True)


def run(args, case):
    cold = case == fx.ALPHA
    with TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=4) as pool:
        base = Path(tmp)
        with fx.workspace(args, base, case) as f:
            native.observe_cad(f, base)
            f.handles, f.fault_model = [], None
            with TemporaryDirectory(dir=base) as producer_dir:
                work = f.base_dir = Path(producer_dir)
                f.access = f.access.rename(work/"live-access")
                upload = fx.generate(work, f.case)
                with server(f, "live-v1") as (sock, calls):
                    assert "selected_pocket_continuation" not in f.c.request("GET", f.path)
                    key, _ = fx.accepted(f, sock, pool, upload)
                    capability(f, "live-v1")
                    p = f.parent = native.edit(f, pool, sock, calls)
                    save_evidence(f, p)
                    refused(f, p, sock, calls)
                    native.confirm(f, p, pool)
                    native.verify(f, p)
                    if not cold:
                        q = submit(f, sock, calls, pool, p)
                        database(f, p, q)
                        other = submit(f, sock, calls, pool, p, step=.5)
                        native.verify(f, q)
                        native.conflicts(f, q, other)
                        native.check_database(f, [p, q, other], 3)
                        return
                    f.case = (case[0], 1.5, 46400, 45800)
                    f.base_dir = work/"second"
                    f.base_dir.mkdir()
                    fx.generate(f.base_dir, f.case)
                    s = f.sibling_candidate = native.edit(f, pool, sock, calls)
                    native.confirm(f, s, pool)
                    save_evidence(f, s)
                    assert p.depth == 6 and s.depth == 5.5 and p.root_message != s.root_message
                    f.case = case
                    assert len(calls) == f.queries.stat().st_size == 4
            assert not work.exists() and not f.access.exists()
            del f.shape, upload
            previous = f.c.data_dir
            f.c.data_dir = shutil.copytree(previous, previous.parent/"cold")
            old_access = f.token
            f.token = secrets.token_hex(24)
            f.access = base/"new-access"
            f.access.write_text(f.token)
            f.access.chmod(0o600)
            with TemporaryDirectory(dir=base) as new_dir:
                f.base_dir = Path(new_dir)
                with server(f, "resume-v1") as (sock, calls):
                    capability(f, "resume-v1")
                    assert fx.put(f, key, b"untrusted upload")[0] == 409
                    native.request(f, p.path+"/native-download", p.download, [403], token=old_access)
                    refused(f, p, sock, calls, headers={**f.headers, "x-workbench-access": old_access}, expected=(403,))
                    native.verify(f, p)
                    native.verify(f, s)
                    assert not calls
                    fx.quiet(sock)
                    bad_submissions(f, p, s, sock, calls)
                    q = submit(f, sock, calls, pool, p)
                    database(f, p, q)
                    invalid_proposals(f, p, sock, calls)
                    for fault in ("missing", "sibling", "old_plane", "old_dims", "extra", "wire", "rollback"):
                        submit(f, sock, calls, pool, p, fault=fault)
                    assert len(calls) == 11 and f.queries.stat().st_size == 12
                    native.check_database(f, [p, s, q], 3)
                    lost = uncertain(f, p, sock, calls)
            assert not Path(new_dir).exists()
            with native.history(f) as info:
                assert info["selected_native_available"] and not info.get("pcb_trial_available")
                assert "selected_pocket_continuation" not in info
                assert fx.post(f.c, f.path+"/messages", q.answer, f.headers) == (200, q.saved)
                assert fx.post(f.c, f.path+"/messages", message(f, p), f.headers)[0] == 409
                for row in [p, s, q]:
                    native.verify(f, row)
                native.conflicts(f, q, s)
                native.check_database(f, [p, s, q], 3)
                assert f.c.request("GET", f.path+"/previews") == [f.base]
                database(f, p, q)
                print("cold history: exact receipts, independent P/S/Q downloads, R unchanged", flush=True)
            damaged_copies(f, p, s, q, lost)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    allow = ("PATH", "HOME", "TMPDIR", "LANG", "XDG_CACHE_HOME", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS")
    with patch.dict(os.environ, {k: os.environ[k] for k in allow if k in os.environ}, clear=True):
        run(args, fx.ALPHA)
        run(args, fx.BETA)


if __name__ == "__main__":
    main()

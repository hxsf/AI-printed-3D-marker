"""Private-import contract test. Real marker-api, local TLS and BREP projections.

The socket peer is a controlled producer. It compares the exact uploaded bytes,
but never parses them or opens an input document. Build all fixture geometry
from known test numbers before making any PUT. No production importer, browser,
online inference or printer is required.
"""
import argparse
from base64 import b64decode, b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import http_contract
from selected_agent_http import annotation, counts, message, post, quiet, seed, state
from selected_responses_wire import ASK, OUTSIDE, loopback
from cad_samples.freecad_pcb.archive import (
    artifacts, bbox, compare_parts, cq, digest, fingerprint, geometry_index, pin, section, write_json,
)
from cad_samples.freecad_pcb.selected import _current, lineage

ALPHA = ([80, 50, 12, 11, 8, 25, 16, 4.0], 2.0, 46400, 45600)
BETA = ([66, 42, 9, 27, 17, 19, 12, 3.25], 1.5, 24207, 23865)
KIND = "rect-pocket-v1"
MODE = "responses-v1"
MEDIA = "application/x-extension-fcstd"

# Only synthetic numbers from the two constants above. No openDocument, no
# filename arguments, external documents, executable attachments or GUI.
MAKE = """
import sys, json
sys.path.insert(0,"/usr/lib/freecad/lib")
import FreeCAD as App, Part, Sketcher
sys.path.insert(0,"/usr/share/freecad/Mod")
import PartDesign
from pathlib import Path
(L,W,T,x,y,dx,dy,d),step,v0,v1=json.load(sys.stdin)
for suffix in ("Input","Copy"):
    doc=App.newDocument("Synthetic"+suffix)
    is_input=suffix=="Input"
    body=doc.addObject("PartDesign::Body","PieceInput" if is_input else "Body")
    pad=body.newObject("PartDesign::AdditiveBox","StockInput" if is_input else "Stock")
    pad.Length=L
    pad.Width=W
    pad.Height=T
    pad.Placement=App.Placement(App.Vector(0,0,-T),App.Rotation())
    doc.recompute()
    sketch=body.newObject("Sketcher::SketchObject","OutlineInput" if is_input else "Sketch")
    corners=[(x,y),(x+dx,y),(x+dx,y+dy),(x,y+dy)]
    for p,q in zip(corners,corners[1:]+corners[:1]):
        sketch.addGeometry(Part.LineSegment(App.Vector(*p,0),App.Vector(*q,0)),False)
    doc.recompute()
    feature=body.newObject("PartDesign::Pocket","RecessInput" if is_input else "Pocket")
    feature.Profile=sketch
    feature.Length=d
    doc.recompute()
    if is_input:
        doc.saveAs(str(Path("same.FCStd").absolute()))
    else:
        for name,depth,vol in [("root",d,v0),("child",d+step,v1)]:
            if name=="child":
                feature.Length=depth
                doc.recompute()
            out=Path(name,"snapshot").absolute()
            out.mkdir(parents=True)
            assert feature.Shape.isValid() and len(feature.Shape.Solids)==1
            assert abs(feature.Shape.Volume-vol)<1e-4
            doc.saveAs(str(out/"model.FCStd"))
            feature.Shape.exportBrep(str(out/"model.brep"))
            floor,=[face for face in feature.Shape.Faces
                    if abs(face.Area-dx*dy)<1e-5 and abs(face.CenterOfMass.z+depth)<1e-5]
            assert floor.normalAt(0,0).z>0.99999
            observed=dict(type=feature.Type, part_id=body.Name, feature=feature.Name,
                          pocket_depth_mm=feature.Length.Value, floor_z_mm=floor.CenterOfMass.z,
                          kernel={"FreeCAD":".".join(App.Version()[:3]), "OCC":Part.OCC_VERSION})
            (out.parent/"observed.json").write_text(json.dumps(observed,allow_nan=False))
    App.closeDocument(doc.Name)
"""


def generate(base, case):
    subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", MAKE], input=json.dumps(case),
                   text=True, cwd=base, env={"HOME": str(base), "TMPDIR": str(base),
                   "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, timeout=45,
                   check=True, stdout=subprocess.DEVNULL)
    data = (base / "same.FCStd").read_bytes()
    assert 1 <= len(data) <= 32768
    return data


def package(f, job, parent=None):
    """Package only generated files with a synthetic producer attestation."""
    values, step, v0, v1 = f.case
    _, _, _, x, y, dx, dy, d = values
    folder = f.base_dir / ("child" if parent else "root")
    snapshot = folder / "snapshot"
    source = folder / "source"
    source.mkdir()
    depth = d + (step if parent else 0)
    native = digest(snapshot / "model.FCStd")
    geometry = digest(snapshot / "model.brep")
    params = {"units": "mm", "pocket_depth_mm": depth}
    (source / "model.py").write_text(f'ROOT_SHA256 = "{f.root_hash}"\n')
    write_json(source / "layout.json", params)
    inventory = artifacts(source)
    write_json(source / "inventory.json", inventory)
    identity = dict(model_uid=f.uid, part_id="Body", geometry_sha256=geometry,
                    preview_id="preview-" + fingerprint([geometry, native, f.uid]),
                    version="rect-pocket-v2" if parent else KIND)
    shape = cq.Shape.importBrep(str(snapshot / "model.brep"))
    assert shape.isValid() and len(shape.Solids()) == 1 and abs(shape.Volume() - (v1 if parent else v0)) < 1e-4
    index = geometry_index(shape, snapshot, identity, parts=["Body"])
    face, = [row["reference"] for row in index["faces"]
             if abs(row["description"]["area_mm2"]-dx*dy) < 1e-5
             and all(abs(z+depth) < 1e-5 for z in
                     (row["description"]["bbox_mm"][k][2] for k in ("min", "max")))]
    assert face["preview_id"] == identity["preview_id"]
    if not parent:
        f.top, = [row["reference"] for row in index["faces"]
                  if all(abs(row["description"]["bbox_mm"][k][2]) < 1e-5 for k in ("min", "max"))]
    if getattr(f, "fault", None) == "area":
        floor, = [row for row in index["faces"] if row["reference"] == face]
        floor["description"]["area_mm2"] += 1
        write_json(snapshot/"geometry-index.json", index)
    readback = json.loads((folder/"observed.json").read_text())
    readback["native_file_sha256"] = native
    if getattr(f, "fault", None) == "old_depth":
        readback["pocket_depth_mm"] += 0.01
    write_json(snapshot / "readback.json", readback)
    proof = dict(binding=f.binding, feature="Pocket", driver="Pocket.Length",
                 pocket_floor_reference=face, root_fcstd_sha256=f.root_hash, parent=parent, mark=None)
    if not parent:
        f.face, f.shape = face, shape
    else:
        diff = compare_parts([("Body", f.shape, shape)], parent["identity"], identity, snapshot / "diff")
        removed = diff["changes"][0]["regions"]["removed"]["volume_mm3"]
        assert abs(removed - (v0 - v1)) < 1e-4 and not diff["changes"][0]["regions"]["added"]
        pick = job["inspection"]
        edge = lineage(parent, parent, d, d, depth)
        site = dict(feature="Pocket", reference=f.face, normal=pick["normal"], anchor_mm=pick["anchor_mm"])
        mark = dict(scope="preview_only", source_version=parent, root_version=parent,
                    origin=None, decision=job["decision"], selection=site, job_sha256=fingerprint(job),
                    request_id=job["request_id"], inspection={k: pick[k] for k in
                    ("cad_reference", "anchor_mm", "manifest_sha256", "binding")}, **edge)
        proof.update(expected_old_mm=d, native_checks=dict(dependents=[], dims100=f.binding["dims100"]),
                     pocket_depth_mm=depth, floor_z_mm=-depth, removed_mm3=removed, mark=mark)
    write_json(snapshot / "provenance.json", proof)
    manifest = dict(schema="cad-sample-snapshot/v1", identity=identity, parameters=params,
                    base_preview_id=parent["identity"]["preview_id"] if parent else None,
                    source=dict(path="../source", sha256=fingerprint(inventory)),
                    units={"CAD": "mm", "STL": "mm", "GLB": "m"}, bbox_mm=bbox(shape),
                    volume_mm3=shape.Volume(), artifacts=artifacts(snapshot))
    write_json(snapshot / "manifest.json", manifest)
    cut = section(snapshot, folder/"section", section_id="pocket-center", revision=1,
                  origin=[0., y+dy/2, 0.], normal=[0., 1., 0.])
    assert cut["status"] == "intersected" and len(cut["edges"]) == 8
    (folder/"section").rename(snapshot/"section")
    manifest["artifacts"] = artifacts(snapshot)
    write_json(snapshot / "manifest.json", manifest)
    version = pin(snapshot)
    if not parent:
        f.version = version
        return {"result": dict(request_id=job["request_id"], status="prepared",
                               input_sha256=job["input_sha256"], version=version),
                "snapshot": seed.prepare(snapshot, source)[2]}
    result = dict(request_id=job["request_id"], status="preview_only", parent=parent, version=version,
                  job_sha256=mark["job_sha256"], driver_id="Pocket.Length", write_supported=False,
                  confirmation_required=True, candidate_id=identity["preview_id"], origin=None,
                  selection_id=job["decision"]["selection_id"], pocket_depth_mm=depth, floor_z_mm=-depth,
                  removed_mm3=removed, artifacts={k: manifest["artifacts"][k] for k in
                  ("model.brep", "model.glb", "model.stl", "geometry-index.json", "readback.json",
                   "provenance.json", "diff/diff.json", "section/section.json")}, **edge)
    return {"result": result,
            "files": {k: b64encode((snapshot / k).read_bytes()).decode("ascii") for k in
                      ("model.brep", "model.glb", "model.stl", "geometry-index.json", "readback.json",
                       "provenance.json", "diff/diff.json")}}


@contextmanager
def workspace(args, base, case):
    http_contract.BIN_DIR = args.bin_dir.resolve()
    c = http_contract.HttpContract("runTest")
    c.api_args = ("--single-worker", "--web-dir", str(args.web_dir.resolve()), "--cad-python", sys.executable)
    c.request_timeout = 55
    try:
        c.setUp()
        row = c.request("POST", "/v1/projects", dict(submission_id=str(uuid4()), start=dict(kind="blank")), 201)
        project, sid = row["project_id"], row["default_session_id"]
        sibling = c.request("POST", "/v1/projects/"+project+"/sessions", dict(submission_id=str(uuid4())), 201)
        path = "/v1/sessions/" + sid
        assert "selected_import_available" not in c.request("GET", path)
        assert not any(counts(c).values())
        c.stop(c.api)
        token = secrets.token_hex(24)
        access = base / "access"
        access.write_text(token)
        access.chmod(0o600)
        yield SimpleNamespace(c=c, base_dir=base, access=access, token=token, case=case, sid=sid, path=path,
                              project=project, sibling="/v1/sessions/"+sibling["session_id"])
    finally:
        c.doCleanups()


@contextmanager
def producer(f, endpoint):
    left, right = socket.socketpair()
    left.settimeout(50)
    env = dict(MARKER_SELECTED_AGENT_SESSION_ID=f.sid, MARKER_PROVIDER_ACCESS_FILE=str(f.access),
               MARKER_PCB_TRIAL_PROJECT_ID=f.project, MARKER_PCB_TRIAL_TRANSPORT="socketpair-v1",
               MARKER_SELECTED_AGENT_MODE=MODE, MARKER_SELECTED_IMPORT=KIND,
               SSL_CERT_FILE=str(f.base_dir/"fixture.crt"))
    with left, right:
        with patch.dict(os.environ, env), patch.object(subprocess, "Popen", partial(subprocess.Popen, stdin=right)):
            f.c.start_api()
        right.close()
        try:
            auth = {"x-workbench-access": f.token}
            status, reply = post(f.c, "/v1/provider", dict(action="save", base=endpoint+"/a/v1",
                                 key="fixture-only", model="demo"), auth)
            assert status == 200 and reply["selected_only"]
            f.headers = {**auth, "x-selected-agent": MODE, "x-provider-version": reply["version"]}
            yield left
        finally:
            f.c.stop(f.c.api)


def put(f, key, data, *, extra=None, path=None, headers=None):
    conn = HTTPConnection("127.0.0.1", urlsplit(f.c.url).port, timeout=60)
    try:
        conn.request("PUT", (path or f.path) + "/selected-imports/" + key, data,
                     {"content-type": MEDIA, "x-content-sha256": sha256(data).hexdigest(),
                      "origin": f.c.url, "sec-fetch-site": "same-origin",
                      **(headers if headers is not None else f.headers), **(extra or {})})
        with conn.getresponse() as response:
            payload = response.read()
            return response.status, json.loads(payload) if payload.startswith(b"{") else {}
    finally:
        conn.close()


def receive(sock):
    with sock.makefile("rb") as stream:
        line = stream.readline(65536)
    assert line.endswith(b"\n")
    return json.loads(line), sha256(line[:-1]).hexdigest()


def reply(sock, wire, packet):
    raw = json.dumps({"wire_sha256": wire, **packet}).encode() + b"\n"
    assert len(raw) <= 8*1024*1024
    sock.sendall(raw)


def response(f, data):
    assert data["feature"] == "Pocket"
    driver = data["driver"]
    values, step, *_ = f.case
    assert driver == dict(driver_id="Pocket.Length", current_mm=values[-1],
                          range_mm=[values[-1], values[2]-1], resolution_mm=.01,
                          frame="assembly", axis="Z", effect_sign=-1, ops=["add"])
    for forbidden in [f.uid, f.binding["input_sha256"], f.binding["chain_sha256"], f.sid,
                      f.project, "binding", "reference", "anchor_mm", "Face11", "model.FCStd", "PieceInput"]:
        assert forbidden not in json.dumps(data)
    if data["pending"] is None:
        f.selection = data["selection_id"]
        return ASK
    assert data["selection_id"] == f.selection
    if data["text"] == "4.76 mm":
        return OUTSIDE
    return dict(kind="edit", driver_id="Pocket.Length", op="add",
                selection_id=f.selection, operand_mm=step)


def bind(f, job, data):
    assert set(job) == {"kind", "request_id", "project_id", "session_id", "input_sha256", "bytes_base64"}
    assert job["kind"] == "import-pocket-v1" and job["project_id"] == f.project and job["session_id"] == f.sid
    assert job["input_sha256"] == sha256(data).hexdigest() and b64decode(job["bytes_base64"]) == data
    f.uid = "local-pocket-" + job["request_id"]
    f.root_hash = digest(f.base_dir / "root/snapshot/model.FCStd")
    f.binding = dict(kind=KIND, input_sha256=job["input_sha256"],
                     chain_sha256=fingerprint(["PieceInput", "StockInput", "OutlineInput", "RecessInput"]),
                     dims100=[round(n*100) for n in f.case[0]])


def accepted(f, sock, pool, data):
    path = f.path + "/messages"
    key = str(uuid4())
    info = f.c.request("GET", f.path)
    assert info["selected_import_available"] and info["pcb_trial_available"] and info["selected_agent_mode"] == MODE
    assert "selected_import_available" not in f.c.request("GET", f.sibling)
    assert put(f, "A"+key[1:], data)[0] == 422
    assert put(f, key, data, path=f.sibling)[0] == 409
    assert put(f, key, data, headers={})[0] == 409
    assert put(f, key, data, extra={"x-provider-version": "expired"})[0] == 409
    assert put(f, key, data, extra={"x-workbench-access": "invalid"})[0] == 403
    assert put(f, key, data, extra={"origin": "https://invalid.example"})[0] == 403
    assert put(f, key, data, extra={"sec-fetch-site": "cross-site"})[0] == 403
    assert put(f, key, data, extra={"content-type": "model/step"})[0] == 415
    status, error = put(f, key, b"x"*32769)
    assert status == 413 and error["error"]["code"] == "fcstd_too_large"
    assert put(f, key, b"")[0] == 422
    assert put(f, key, data, extra={"x-content-sha256": "0"*64})[0] == 422
    quiet(sock)

    bad_id = str(uuid4())
    rejected = pool.submit(put, f, bad_id, b"unrecognized fixture")
    job, wire = receive(sock)
    reply(sock, wire, dict(result=dict(request_id=job["request_id"], status="rejected", reason="unsupported_fcstd")))
    status, error = rejected.result()
    assert status == 422 and error["error"]["code"] == "unsupported_fcstd"
    assert put(f, bad_id, b"unrecognized fixture") == (status, error)
    assert f.c.request("GET", f.path)["selected_import_available"]
    quiet(sock)

    first = pool.submit(put, f, key, data)
    job, wire = receive(sock)
    # Poll while the native handoff is still in progress. Closing the upload
    # slot must not disconnect the CLI heartbeat or reset scoped UI settings.
    live = f.c.request("GET", f.path)
    assert live.get("pcb_trial_available") and live.get("selected_agent_mode") == MODE
    assert not live.get("selected_import_available") and "selected_root" not in live
    assert not live.get("current_preview_id") and live["input_revision"] == 0
    assert not f.c.request("GET", f.sibling).get("pcb_trial_available")
    bind(f, job, data)
    retry = pool.submit(put, f, key, data)
    assert put(f, key, data+b"changed")[0] == 409
    assert put(f, str(uuid4()), data)[0] == 409
    packet = package(f, job)
    reply(sock, wire, packet)
    result = first.result()
    assert result[0] == 201, result
    assert retry.result() == (200, result[1])
    assert put(f, key, data) == (200, result[1])
    assert put(f, str(uuid4()), data)[0] == 409
    quiet(sock)
    assert not f.c.request("GET", path)
    root = result[1]["selected_root"]
    info = f.c.request("GET", f.path)
    assert info["selected_root"] == root and not info.get("selected_import_available")
    assert info["current_preview_id"] == root["preview_id"] != f.version["identity"]["preview_id"]
    f.base, = f.c.request("GET", f.path+"/previews")
    forged = dict(input_revision=1, complete=True, snapshot=packet["snapshot"])
    status, error = post(f.c, "/v1/attempts/"+f.base["attempt_id"]+"/previews", forged)
    assert status == 422 and error["error"]["message"] == "Local pockets require a private import"
    values, _, v0, _ = f.case
    assert root == dict(kind=KIND, preview_id=f.base["id"], input_sha256=sha256(data).hexdigest(),
                        source_commit_id=f.base["source_commit_id"], input_revision=1,
                        cad_identity=f.version["identity"], manifest_sha256=f.version["manifest_sha256"],
                        depth_mm=values[-1], max_depth_mm=values[2]-1, floor_area_mm2=values[5]*values[6])
    assert root["cad_identity"] == f.base["cad_identity"] and info["model_uid"] != f.uid
    assert counts(f.c) == dict(attempts=1, previews=1, remote_worker_jobs=0,
                               model_approvals=0, print_queue=0, slice_jobs=0)
    print(f"root {v0} mm3: 201+200+200, concurrent replay, conflicts and rejection verified", flush=True)
    return key, result[1]


def edit(f, sock, calls):
    path = f.path + "/messages"
    values, step, v0, v1 = f.case
    _, _, _, x, y, dx, dy, depth = values
    point = [x+dx/2, y+dy/2, -depth+.01]
    pick = annotation(f, f.face, point)
    prompt = message(f, "想把选中的凹槽做得更深些", pick)
    f.pick = pick
    stale = {**prompt, "source_context": {**prompt["source_context"], "source_commit_id": "0"*40}}
    assert post(f.c, path, stale, f.headers)[0] == 409
    wrong = {**prompt, "pcb_trial": {**prompt["pcb_trial"], "manifest_sha256": "0"*64}}
    assert post(f.c, path, wrong, f.headers)[0] == 409
    status, error = post(f.c, path, message(f, "这处再加深一些"), f.headers)
    assert status == 422 and error["error"]["code"] == "invalid_reference"
    other_face = annotation(f, f.top, [1., 1., 0.])
    assert post(f.c, path, message(f, prompt["text"], other_face), f.headers)[0] == 422
    assert not calls and not f.c.request("GET", path)
    status, question = post(f.c, path, prompt, f.headers)
    assert status == 201, (status, question)
    qid = question["pcb_trial"]["request_id"]
    asked = state(f, qid)
    assert asked["missing"] == ["operand_mm"] and asked["status"] == "awaiting_input"
    assert asked["question"] == "请补充槽的加深量（毫米）。"
    assert post(f.c, path, prompt, f.headers) == (200, question)
    assert calls == [("/a/v1/responses", "first")]
    quiet(sock)
    answer = message(f, f"{step:g} 毫米", reply=qid)
    status, saved = post(f.c, path, answer, f.headers)
    assert status == 201, (status, saved)
    rid = saved["pcb_trial"]["request_id"]
    job, wire = receive(sock)
    assert job["request_id"] == rid and job["expected_old_mm"] == depth
    assert job["decision"]["operand_mm"] == step
    assert job["inspection"]["binding"] == f.binding and job["inspection"]["cad_reference"] == f.face
    assert _current(urlsplit(f.c.url).port, job["inspection"])
    packet = package(f, job, f.version)
    reply(sock, wire, packet)
    view = state(f, rid)
    assert view["status"] == "preview_only", view
    candidate = view["candidate"]
    assert candidate["parent"] == {k: f.version[k] for k in ("identity", "manifest_sha256")}
    assert candidate["before_mm"] == depth and candidate["after_mm"] == depth + step
    assert candidate["identity"]["version"] == "rect-pocket-v2" and candidate["identity"]["model_uid"] == f.uid
    assert abs(candidate["removed_mm3"]-(v0-v1)) < 1e-4
    assert len(candidate["artifacts"]) == 4
    assert {x["name"] for x in candidate["artifacts"]} == {
        "model.glb", "model.stl", "model.brep", "geometry-index.json"}
    for item in candidate["artifacts"]:
        actual = f.c.request("GET", item["download_url"], raw=True)
        assert sha256(actual).hexdigest() == item["sha256"] and len(actual) == item["byte_length"]
    trial = f.path+"/pcb-trials/"+rid
    f.c.reject("GET", trial+"/artifacts/model.FCStd", None, "not_found", 404)
    f.c.reject("GET", f.sibling+"/pcb-trials/"+rid, None, "not_found", 404)
    assert post(f.c, trial+"/confirm", dict(submission_id=str(uuid4()), project_id=f.project,
                candidate_id=candidate["candidate_id"], manifest_sha256=candidate["manifest_sha256"]))[0] == 409
    assert post(f.c, path, answer, f.headers) == (200, saved)
    assert state(f, rid) == view
    assert calls == [("/a/v1/responses", "first"), ("/a/v1/responses", "answer")]
    assert f.c.request("GET", f.path)["current_preview_id"] == f.base["id"]
    assert f.c.request("GET", f.path+"/previews") == [f.base]
    assert counts(f.c) == dict(attempts=1, previews=1, remote_worker_jobs=0,
                               model_approvals=0, print_queue=0, slice_jobs=0)
    quiet(sock)
    with sqlite3.connect(f"file:{f.c.data_dir}/state.sqlite3?mode=ro", uri=True) as db:
        rows = db.execute("SELECT before100,maximum100,step100,after100 FROM rect_pocket_lineage ORDER BY rowid").fetchall()
        assert rows == [(round(depth*100), (values[2]-1)*100, None, None),
                        (round(depth*100), (values[2]-1)*100, round(step*100), round((depth+step)*100))]
        assert db.execute("SELECT count(*) FROM pocket_trial_lineage").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM pcb_trial_confirmations").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM pcb_trial_artifacts").fetchone() == (4,)
        records = str(list(db.execute("SELECT * FROM selected_imports")))
        for forbidden in (f.token, "fixture-only", "same.FCStd", "PieceInput", "bytes_base64", "Document.xml"):
            assert forbidden not in records
    print(f"trial {depth} -> {depth+step} mm: {v0-v1} mm3 removed, 4 assets, 2 local HTTPS, one private edit", flush=True)
    return rid, view


def verify(args, case):
    with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=3) as pool:
        base = Path(directory)
        data = generate(base, case)
        with workspace(args, base, case) as f, loopback(base, lambda data, *_: response(f, data)) as transport:
            endpoint, calls, *_ = transport
            with producer(f, endpoint) as sock:
                key, original = accepted(f, sock, pool, data)
                assert not calls
                rid, item = edit(f, sock, calls)
                sock.shutdown(socket.SHUT_RDWR)
                attempt = message(f, "继续加深这个槽", f.pick)
                status, error = post(f.c, f.path+"/messages", attempt, f.headers)
                assert status == 409 and error["error"]["code"] == "pcb_trial_unavailable", (status, error)
                assert not f.c.request("GET", f.path).get("pcb_trial_available") and len(calls) == 2
                assert state(f, rid) == item
            with producer(f, endpoint) as sock:
                info = f.c.request("GET", f.path)
                assert info["selected_root"] == original["selected_root"]
                assert not info.get("selected_import_available") and not info.get("pcb_trial_available")
                assert put(f, key, data) == (200, original)
                assert state(f, rid) == item and len(calls) == 2
                quiet(sock)
            with patch.dict(os.environ, {"MARKER_PCB_TRIAL_PROJECT_ID": f.project,
                                         "MARKER_PCB_TRIAL_TRANSPORT": "history-v1"}):
                f.c.start_api()
            try:
                info = f.c.request("GET", f.path)
                assert info["selected_root"] == original["selected_root"] and info["pcb_trial_history_available"]
                assert not info.get("pcb_trial_available") and not info.get("selected_import_available")
                assert state(f, rid) == item and len(calls) == 2
                for a in item["candidate"]["artifacts"]:
                    assert sha256(f.c.request("GET", a["download_url"], raw=True)).hexdigest() == a["sha256"]
            finally:
                f.c.stop(f.c.api)
            assert data == (base/"same.FCStd").read_bytes()
            assert digest(base/"root/snapshot/model.FCStd") == f.root_hash


def lost_and_outside(args):
    # An independent session loses the HTTP connection after the sole private
    # handoff. Replaying the upload must recover the root without a new task.
    with TemporaryDirectory() as directory:
        base = Path(directory)
        data = generate(base, BETA)
        with workspace(args, base, BETA) as f, loopback(base, lambda data, *_: response(f, data)) as transport:
            endpoint, calls, *_ = transport
            key = str(uuid4())
            with producer(f, endpoint) as sock:
                conn = HTTPConnection("127.0.0.1", urlsplit(f.c.url).port, timeout=60)
                try:
                    conn.request("PUT", f.path+"/selected-imports/"+key, data,
                                 {**f.headers, "content-type": MEDIA, "origin": f.c.url,
                                  "x-content-sha256": sha256(data).hexdigest()})
                    job, wire = receive(sock)
                    bind(f, job, data)
                finally:
                    conn.close()
                reply(sock, wire, package(f, job))
                status, root = put(f, key, data)
                assert status == 200 and root["submission_id"] == key and not calls
                f.base, = f.c.request("GET", f.path+"/previews")
                assert f.base["id"] == root["selected_root"]["preview_id"]
                path = f.path+"/messages"
                picked = annotation(f, f.face, [36.5, 23., -3.25])
                status, ask = post(f.c, path, message(f, "想把选中的凹槽做得更深些", picked), f.headers)
                assert status == 201
                extra = message(f, "4.76 mm", reply=ask["pcb_trial"]["request_id"])
                status, rejected = post(f.c, path, extra, f.headers)
                assert status == 201
                outcome = state(f, rejected["pcb_trial"]["request_id"])
                assert outcome["status"] == "rejected" and outcome["reason"] == "outside_driver_range"
                assert post(f.c, path, extra, f.headers) == (200, rejected)
                assert len(calls) == 2 and counts(f.c)["previews"] == 1
                quiet(sock)
                print("Lost PUT -> 200, 3.25 + 4.76 > 8.00 rejected, no private edit", flush=True)


def interrupted(args, fault):
    # Once a request has crossed the socket, an uncertain result is durable.
    # Even a new process with a new authenticated socket must not claim it.
    with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as pool:
        base = Path(directory)
        data = generate(base, BETA)
        with workspace(args, base, BETA) as f, loopback(base, lambda *_: ASK) as transport:
            endpoint, calls, *_ = transport
            key = str(uuid4())
            with producer(f, endpoint) as sock:
                first = pool.submit(put, f, key, data)
                job, wire = receive(sock)
                bind(f, job, data)
                if fault == "disconnect":
                    sock.shutdown(socket.SHUT_RDWR)
                else:
                    f.fault = fault
                    packet = package(f, job)
                    if fault == "stale":
                        status, _ = post(f.c, f.path+"/messages", dict(
                            submission_id=str(uuid4()), text="另一条普通留言", attachments=[]))
                        assert status == 201, status
                    elif fault == "preview":
                        packet["result"]["version"]["identity"]["preview_id"] = "preview-"+"0"*64
                    elif fault == "generation":
                        status, _ = post(f.c, "/v1/provider", dict(action="clear"),
                                         {"x-workbench-access": f.token})
                        assert status == 200
                    elif fault not in ("area", "old_depth"):
                        raise AssertionError(fault)
                    reply(sock, wire, packet)
                status, error = first.result()
                assert status == 409 and error["error"]["code"] == "selected_import_uncertain", (status, error)
                assert not f.c.request("GET", f.path).get("pcb_trial_available")
            with producer(f, endpoint) as sock:
                info = f.c.request("GET", f.path)
                assert "selected_root" not in info and not info.get("selected_import_available")
                assert not info.get("pcb_trial_available") and not info.get("current_preview_id")
                assert put(f, key, data) == (status, error)
                assert put(f, key, data+b"changed")[0] == 409
                assert put(f, str(uuid4()), data)[0] == 409
                assert not any(counts(f.c).values()) and not calls
                quiet(sock)
            print(f"{fault}: no root, cold retry 409, no redispatch", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    print("Controlled socket producer, synthetic FreeCAD fixtures and loopback Responses only", flush=True)
    allow = ("PATH", "HOME", "TMPDIR", "LANG", "XDG_CACHE_HOME", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS")
    with patch.dict(os.environ, {k: os.environ[k] for k in allow if k in os.environ}, clear=True):
        lost_and_outside(args)
        for case in [ALPHA, BETA]:
            verify(args, case)
        for fault in ["disconnect", "preview", "generation", "stale", "area", "old_depth"]:
            interrupted(args, fault)


if __name__ == "__main__":
    main()

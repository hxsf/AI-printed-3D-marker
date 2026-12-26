"""Confirmed native pockets, explicit final depths via ordinary /messages.

Real marker-api, SQLite, private socket host, BREP and FreeCAD. Only the
Responses endpoint is scripted on loopback TLS. No uploads or preseeded CAD.
"""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import selected_continuation_api as ct
import selected_create_api as create
import selected_import_api as fx
import selected_native_api as native
import selected_pocket_question_api as turns
from cad_samples.freecad_pcb import bridge
from selected_native_export import VERIFIED_PACKAGE

TARGET = "把槽深改到6毫米"
OTHER = "槽深改为 6 mm"
RELATIVE = "再加深 0.23 毫米"


def decide(f, data, schema, waiting, release):
    if data["schema"] == create.SCHEMA:
        assert data["text"] == create.FULL
        return create.proposal(f.case)
    if data["driver"]["current_mm"] == 4:
        return fx.response(f, data)
    p = f.parent
    assert data["feature"] == "Pocket" and data["driver"] == dict(
        driver_id="Pocket.Length", current_mm=p.depth, range_mm=[p.depth, 12],
        resolution_mm=.01, frame="assembly", axis="Z", effect_sign=-1, ops=["add"])
    handle = data["selection_id"]
    assert handle not in [f.selection, *f.handles]
    f.handles.append(handle)
    if data["text"] == "再深一点":
        assert data["pending"] is None
        return fx.ASK
    # pending selects the edit schema. These are new commands without reply_to.
    assert data["pending"] == ["operand_mm"]
    step = {(5.5, TARGET): .5, (5.5, RELATIVE): .23, (5.73, OTHER): .27}[p.depth, data["text"]]
    proposal = dict(kind="edit", driver_id="Pocket.Length", op="add", selection_id=handle, operand_mm=step)
    return {**proposal, **f.fault}


def audit(f, data, schema, instructions, size):
    if data["text"] not in (TARGET, OTHER):
        return
    assert "最终槽深" in instructions and "current_mm" in instructions and "operand_mm" in instructions
    envelope = json.dumps([data, schema, instructions])
    for word in (f.token, f.sid, f.project, f.uid, f.parent.rid, f.parent.receipt["confirmation_id"],
                 f.parent.item["candidate_id"], f.parent.item["manifest_sha256"], "model.FCStd",
                 "parent_archive", "floor_reference", "source_context", "base64", str(f.base_dir)):
        assert word not in envelope


@contextmanager
def server(f, pool, *, resume=False):
    mode = "resume-v1" if resume else "live-v1"
    env = {"MARKER_SELECTED_POCKET_CONTINUATION": mode} if resume else create.LIVE
    with TemporaryDirectory(dir=f.base_dir) as tmp, patch.object(f, "base_dir", Path(tmp)), \
            fx.loopback(f.base_dir, lambda *a: decide(f, *a), audit_selected=lambda *a: audit(f, *a)) as local:
        endpoint, f.calls, _, _ = local
        owner = (bridge.PocketResume(f.project, f.sid) if resume else
                 bridge.PocketImport(f.base_dir/"producer", f.project, f.sid, VERIFIED_PACKAGE, create=True))
        with patch.dict(os.environ, env), fx.producer(f, endpoint) as sock:
            f.sock = sock
            sock.settimeout(None)
            host = pool.submit(bridge.serve, sock, owner, api_port=urlsplit(f.c.url).port,
                               output_root=f.base_dir/"trials", pocket_continuation=mode)
            if resume:
                f.tools = owner
                ct.capability(f, mode)
            yield owner
            assert not host.done()
        host.result(timeout=5)
    assert not Path(tmp).exists()


def candidate(f, pool, data, saved):
    rid = saved["pcb_trial"]["request_id"]
    state = fx.state(f, rid)
    assert state["status"] == "preview_only" and state["confirmation_required"], state.get("reason")
    item = state["candidate"]
    (manifest, content), = create.rows(f, "SELECT manifest,content FROM pcb_trial_native_files WHERE request_id=?",
                                      (rid,))
    assert native.digest(manifest) == item["manifest_sha256"]
    assert native.digest(content) == item["native_file"]["sha256"]
    pin = dict(project_id=f.project, candidate_id=item["candidate_id"], manifest_sha256=item["manifest_sha256"])
    obj = SimpleNamespace(rid=rid, item=item, manifest=manifest, content=content, saved=saved, answer=data,
                          path=f.path+"/pcb-trials/"+rid, root_manifest=state["manifest_sha256"],
                          confirm=dict(**pin, submission_id=str(uuid4())),
                          download=dict(**pin, native_sha256=native.digest(content)))
    ct.save_evidence(f, obj)
    # A valid, deeper target still requires this exact candidate's confirmation.
    ct.refused(f, obj, f.sock, f.calls, ct.message(f, obj, "槽深改为7mm"), reason="stale_selection")
    native.confirm(f, obj, pool)
    native.verify(f, obj)
    return obj


def first(f, pool, owner):
    create.blank(f)
    request = create.message(f, create.FULL)
    code, record = turns.post(f, request)
    assert code == 201, (code, record)
    create.receipt(f, request, record)
    f.base, = f.c.request("GET", f.path+"/previews")
    f.tools = owner.tools
    f.face = f.tools.inspect()["reference"]
    f.uid, f.binding = f.face["model_uid"], f.tools.binding
    pick = fx.annotation(f, f.face, [42, 27, -3.99])
    code, asked = turns.post(f, fx.message(f, "想把选中的凹槽做得更深些", pick))
    assert code == 201
    question = asked["pcb_trial"]["request_id"]
    assert fx.state(f, question)["missing"] == ["operand_mm"]
    data = fx.message(f, "1.5 毫米", reply=question)
    code, saved = turns.post(f, data)
    assert code == 201
    p = candidate(f, pool, data, saved)
    assert p.depth == 5.5 and p.item["before_mm"] == 4
    assert f.calls == [("/a/v1/responses", "create"), turns.ASK, turns.ANSWER]
    return p


def counts(f):
    return len(f.calls), f.queries.stat().st_size, len(f.tools.diagnostics)


def edit(f, pool, p, text, step):
    f.parent = p
    before = counts(f)
    request = ct.message(f, p, text)
    saved = ct.send_lost(f, request)
    obj = candidate(f, pool, request, saved)
    turns.check_binding(f, p, obj)
    turns.repeat(f, obj)
    state = fx.state(f, obj.rid)
    assert saved["text"] == text and saved["source_context"] == request["source_context"]
    assert state["origin"] == ct.origin(p) and state["reply_to"] is None
    assert state["decision"] == dict(kind="edit", driver_id="Pocket.Length", op="add",
                                     selection_id=f.handles[-1], operand_mm=step)
    before100, step100 = round(p.depth*100), round(step*100)
    after100 = before100+step100
    assert state["lineage"] == dict(root_id=f.base["id"], parent_id=p.item["candidate_id"],
                                    before_mm=p.depth, step_mm=step, after_mm=after100/100,
                                    total_mm=(after100-400)/100)
    (start, delta, end, decision), = create.rows(f, """SELECT before100,step100,after100,decision
        FROM rect_pocket_lineage WHERE request_id=?""", (obj.rid,))
    assert (start, delta, end) == (before100, step100, after100) and json.loads(decision) == state["decision"]
    assert obj.item["parent"] == dict(identity=p.item["identity"], manifest_sha256=native.digest(p.manifest))
    assert obj.depth == obj.item["pocket_depth_mm"] == -obj.item["floor_z_mm"] == after100/100
    assert abs(obj.item["removed_mm3"]-468*step) < 1e-4
    events = f.tools.diagnostics[before[2]:]
    assert all(e["request_id"] == obj.rid and e["outcome"] == "ok" for e in events)
    stages = Counter(e["stage"] for e in events)
    assert stages.pop("recompute") > 0
    assert stages == Counter(["reproject", "restore", "native_inspect", "edit", "freecad_process", "verify"])
    # One API projection plus the host's own /pcb-inspect recheck.
    assert f.calls[before[0]:] == [turns.ANSWER] and f.queries.stat().st_size == before[1]+2
    print(f"{text} from {p.depth:g} -> {obj.depth:g}, add {step:g}, removed {obj.item['removed_mm3']:g} mm3, "
          "one TLS proposal, API + host checks, one native edit including replay", flush=True)
    return obj


def invalid_inputs(f, p, h):
    history = turns.history_bytes(f)
    messages = f.c.request("GET", f.path+"/messages")
    before = counts(f)
    for text in ("槽深改为 5.50 mm", "把槽深改到5.49毫米", "把槽深改到6", "改到6mm", "槽宽改为 6 mm",
                 "槽偏移6毫米", "槽深改为6或7毫米", "槽深改为6mm，宽7mm", "6mm", "槽深改为6.001mm"):
        ct.refused(f, p, f.sock, f.calls, ct.message(f, p, text), expected=(422,),
                   reason="unsupported_selected_request")
    ct.refused(f, p, f.sock, f.calls, ct.message(f, p, "槽深改为12.01毫米"), expected=(422,),
               reason="outside_driver_range")
    ct.refused(f, p, f.sock, f.calls, fx.message(f, TARGET), expected=(422,), reason="invalid_reference")
    wrong = ct.message(f, p, TARGET)
    wrong["pcb_trial"]["origin"]["manifest_sha256"] = p.root_manifest
    stale = ct.message(f, p, TARGET)
    stale["source_context"]["expected_input_revision"] += 1
    attached = ct.message(f, p, TARGET)
    attached["source_context"]["clarification_of"] = h.rid
    for data in (wrong, stale, attached, turns.answer(f, p, h, TARGET)):
        ct.refused(f, p, f.sock, f.calls, data, reason="stale_selection")
    assert f.c.request("GET", f.path+"/messages") == messages and history == turns.history_bytes(f)
    assert fx.state(f, h.rid)["status"] == "awaiting_input" and counts(f) == before
    print("Invalid targets, origins, contexts and replies caused no calls, CAD or durable changes", flush=True)


def invalid_decisions(f, p, text, faults):
    f.parent = p
    before = counts(f)
    history = turns.history_bytes(f)
    messages = f.c.request("GET", f.path+"/messages")
    for fault in faults:
        f.fault = fault
        data = ct.message(f, p, text)
        status, error = turns.post(f, data)
        assert status == 422 and error["error"]["code"] == "invalid_selected_decision", (fault, status, error)
        assert turns.post(f, data) == (status, error)
        assert create.rows(f, "SELECT outcome FROM selected_provider_calls WHERE submission_id=?",
                           (data["submission_id"],)) == [("invalid",)]
    f.fault = {}
    assert f.calls[before[0]:] == [turns.ANSWER]*len(faults) and counts(f)[1:] == before[1:]
    # Only the final ledger (selected_provider_calls) may gain rows.
    assert f.c.request("GET", f.path+"/messages") == messages and history[:-1] == turns.history_bytes(f)[:-1]
    print(f"Rejected {len(faults)} invalid decisions with no messages, CAD or candidate changes", flush=True)


def replay(f, p, q, other):
    before = counts(f)
    history = turns.history_bytes(f)
    turns.repeat(f, q)
    row, = [m for m in f.c.request("GET", f.path+"/messages") if m["id"] == q.saved["id"]]
    assert row == q.saved
    turns.check_binding(f, p, q)
    native.verify(f, q)
    # Neither a paraphrase, the same effective increment nor another valid
    # confirmed origin may reuse a submission with a different request.
    swapped = deepcopy(q.answer)
    swapped["pcb_trial"]["origin"] = ct.origin(other)
    moved = deepcopy(q.answer)
    moved["source_context"]["expected_input_revision"] += 1
    for data in (swapped, moved, dict(q.answer, text=OTHER), dict(q.answer, text="再深0.5mm")):
        assert turns.post(f, data)[0] == 409
    assert counts(f) == before and turns.history_bytes(f) == history
    assert f.c.request("GET", f.path)["current_preview_id"] == f.base["id"]


def run(args, pool):
    with create.session(args) as f:
        f.handles, f.fault = [], {}
        with server(f, pool) as owner:
            p = f.parent = first(f, pool, owner)
            h = turns.ask(f, p, f.sock, f.calls, pool)
            invalid_inputs(f, p, h)
            invalid_decisions(f, p, TARGET, [dict(operand_mm=6), dict(operand_mm=2), dict(op="set"),
                                             dict(driver_id="Pocket.Width"), dict(selection_id=f.handles[-1])])
            q = edit(f, pool, p, TARGET, .5)
            turns.consumed(f, h)
            ct.refused(f, p, f.sock, f.calls, turns.answer(f, p, h, TARGET), reason="stale_selection")
            assert q.depth == 6
            create.reopen(f.case, q.content, q.item["native_file"]["sha256"], 6)
        assert not owner.root.exists()
        with server(f, pool, resume=True):
            replay(f, p, q, q)
            assert not f.calls and not f.tools.diagnostics
            # An older P is still selectable. A decimal parent also exposes
            # accidental floating subtraction (6 - 5.73 is not exactly .27).
            s = edit(f, pool, p, RELATIVE, .23)
            assert s.depth == 5.73
            wrong = ct.message(f, s, OTHER)
            wrong["pcb_trial"]["origin"]["candidate_id"] = p.item["candidate_id"]
            ct.refused(f, s, f.sock, f.calls, wrong, reason="stale_selection")
            invalid_decisions(f, s, OTHER, [dict(operand_mm=.5), dict(operand_mm=6-s.depth)])
            t = edit(f, pool, s, OTHER, .27)
            assert t.depth == q.depth and q.item["parent"] != t.item["parent"]
            native.request(f, q.path+"/native-download", t.download, [409])
            native.request(f, t.path+"/native-download", q.download, [409])
            replay(f, p, q, s)
            assert fx.counts(f.c) == dict(attempts=1, previews=1, remote_worker_jobs=0, model_approvals=0,
                                          slice_jobs=0, print_queue=0)
            print("Cold exact replay inert, distinct confirmed parents retained, formal root unchanged", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    allow = ("PATH", "HOME", "TMPDIR", "LANG", "XDG_CACHE_HOME", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS")
    with patch.dict(os.environ, {k: os.environ[k] for k in allow if k in os.environ}, clear=True), \
            ThreadPoolExecutor(5) as pool:
        run(args, pool)


if __name__ == "__main__":
    main()

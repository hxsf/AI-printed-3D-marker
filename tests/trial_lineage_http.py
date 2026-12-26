"""Real X16/X15 imports and cold review on the same DB without the producer."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import http_contract
from pcb_chat_http import counts, post
from pcb_chat_journey import (ENVELOPE, GAP, bridge, connected, prepared, readback,
                              rearchive, state, unchanged, write_snapshot)


def root_message(f):
    pid = f.base["id"]
    ref = {"preview_id": pid, "kind": "face",
           "entity_id": "Board/" + f.site["reference"]["element_id"]}
    aid = f.c.annotate(f.base, ref)["id"]
    pick = {"id": aid, "preview_id": pid, "source": {"kind": "annotation", "annotation_id": aid,
                                                      "view": {"point": [19, 11, 12.61]}}}
    return {"text": f"把选中的控制板沿装配 X 负方向移动 4 毫米，{ENVELOPE}，{GAP}",
            "submission_id": str(uuid4()), "attachments": [pick],
            "source_context": {"base_preview_id": pid, "source_commit_id": f.base["source_commit_id"],
                               "expected_input_revision": f.base["input_revision"]},
            "pcb_trial": {"project_id": f.project, "manifest_sha256": f.base["snapshot"]["manifest_sha256"]}}


def follow(root, text, **binding):
    return {**root, "text": text, "submission_id": str(uuid4()), "attachments": [],
            "pcb_trial": {**root["pcb_trial"], **binding}}


def origin(candidate):
    return {"kind": "candidate", **{key: candidate[key] for key in
                                    ("request_id", "candidate_id", "manifest_sha256")}}


def check_origins(f, root, receipt, p16, p15, sibling):
    """Capture the actual private channel, explicitly refusing any child build."""
    c = f.c
    route = f.path + "/messages"
    selected = origin(p16)
    relative = "再沿装配 X 负方向移 1 mm"
    move = follow(root, relative, origin=selected)
    prior = state(f, p15["request_id"])
    absolute = {"root_id": f.base["id"], "parent_id": f.base["id"],
                "before_mm": 20, "step_mm": -5, "after_mm": 15, "total_mm": -5}
    incremental = {**absolute, "parent_id": p16["candidate_id"], "before_mm": 16, "step_mm": -1}
    assert prior["lineage"] == absolute and "origin" not in prior
    assert prior["decision"]["op"] == "set" and prior["decision"]["operand_mm"] == 15
    assert prior["reply_to"] == p16["request_id"]
    assert c.request("GET", f.path)["pcb_trial_history_available"]
    captured = []

    def refuse(tools, api_port, job, output_root):
        captured.append(job)
        return {"result": {"request_id": job["request_id"], "status": "rejected",
                           "reason": "lineage_check_only"}}

    with patch.object(bridge, "_reply", refuse):
        for key in ("candidate_id", "request_id", "manifest_sha256"):
            c.reject("POST", route, follow(root, relative, origin={**selected, key: p15[key]}),
                     "stale_selection")
        c.reject("POST", route.replace(f.sid, sibling), move, "stale_selection")
        c.reject("POST", route, {**move, "attachments": root["attachments"]}, "invalid_reference", 422)
        c.reject("POST", route, {**move, "source_context": {**root["source_context"],
                 "base_preview_id": p16["candidate_id"]}}, "stale_selection")
        for invalid in (None, {**selected, "kind": "latest"}, {**selected, "current_mm": 20}):
            c.reject("POST", route, follow(root, relative, origin=invalid), "bad_input", 422)
        c.reject("POST", route, follow(root, relative, origin=selected, reply_to=p15["request_id"]),
                 "stale_selection")
        c.reject("POST", route, follow(root, relative, reply_to=p16["request_id"]), "stale_selection")
        c.reject("POST", route, follow(root, relative, origin=selected, driver_id="Layout.BoardX"),
                 "bad_input", 422)
        c.reject("POST", route, follow(root, "沿装配 X 负方向总位移5毫米", origin=selected),
                 "invalid_pcb_intent", 422)
        result = c.request("POST", route, move, 201)
        rid = result["pcb_trial"]["request_id"]
        assert result["pcb_trial"]["origin"] == selected
        assert result["pcb_trial"]["root_message_id"] == receipt["id"]
        view = state(f, rid)
        assert view["status"] == "rejected" and view["reason"] == "lineage_check_only", view
        assert view["origin"] == selected and view["lineage"] == incremental and view["reply_to"] is None
        assert view["root_message_id"] == receipt["id"]
        assert len(captured) == 1
        job, = captured
        assert job["request_id"] == rid and job["origin"] == selected
        assert job["lineage"] == incremental and job["expected_old_mm"] == 16 and job["delta_x_mm"] == -1
        assert job["inspection"]["message_id"] == receipt["id"] and relative not in json.dumps(job, ensure_ascii=False)
        assert job["decision"] == view["decision"] == {
            "kind": "edit", "op": "add", "driver_id": "Layout.BoardX",
            "operand_mm": -1, "selection_id": view["decision"]["selection_id"]}
        assert job["decision"]["selection_id"] != prior["decision"]["selection_id"]
        assert c.request("POST", route, move) == result
        c.reject("POST", route, {**move, "pcb_trial": {**move["pcb_trial"], "origin": origin(p15)}},
                 "submission_conflict")
        ask = follow(root, "再向左 6 mm", origin=selected)
        question = c.request("POST", route, ask, 201)
        qid = question["pcb_trial"]["request_id"]
        pending = state(f, qid)
        assert pending["status"] == "awaiting_input" and pending["missing"] == ["direction"], pending
        assert pending["decision"] == {"kind": "ask", "missing": ["direction"]}
        assert pending["origin"] == selected and pending["lineage"]["before_mm"] == 16
        assert pending["lineage"]["after_mm"] is None
        answer = "沿装配 X 负方向"
        c.reject("POST", route, follow(root, answer, reply_to=qid, origin=origin(p15)), "stale_selection")
        body = follow(root, answer, reply_to=qid)
        resolved = c.request("POST", route, body, 201)
        assert resolved["pcb_trial"]["origin"] == selected
        refused = state(f, resolved["pcb_trial"]["request_id"])
        assert refused["reply_to"] == qid and refused["origin"] == selected
        assert refused["status"] == "rejected" and refused["reason"] == "outside_driver_range", refused
        assert refused["decision"] == {"kind": "reject", "reason": "outside_driver_range"}
        assert refused["lineage"]["before_mm"] == 16 and refused["lineage"]["after_mm"] is None
        assert c.request("POST", route, body) == resolved and c.request("POST", route, ask) == question
        c.reject("POST", route, follow(root, answer, reply_to=qid), "stale_selection")
        again = follow(root, "再沿装配 X 负方向移", origin=selected)
        interrupted = c.request("POST", route, again, 201)["pcb_trial"]["request_id"]
        assert state(f, interrupted)["missing"] == ["magnitude_mm"]
        note = {"text": "普通留言", "attachments": [], "submission_id": str(uuid4())}
        assert "pcb_trial" not in c.request("POST", route, note, 201)
        assert state(f, interrupted)["reason"] == "stale_selection"
        c.reject("POST", route, follow(root, "1", reply_to=interrupted), "stale_selection")
        assert c.request("POST", route, root) == receipt and c.request("POST", route, move) == result
        assert len(captured) == 1
    summary = {"absolute_native": absolute, "controlled_relative_job": incremental,
               "private_jobs": len(captured), "child_cad": 0, "range": refused["reason"]}
    return summary, (move, result)


def files(c, meta):
    actual = {}
    for item in meta["artifacts"]:
        data = c.request("GET", item["download_url"], raw=True, media_type=item["media_type"])
        assert len(data) == item["byte_length"] and sha256(data).hexdigest() == item["sha256"]
        actual[item["name"]] = sha256(data).hexdigest()
    assert set(actual) == {"model.glb", "model.stl", "model.brep", "geometry-index.json"}
    return actual


@contextmanager
def cold(f, project=None, mode="history-v1"):
    c = f.c
    with patch.dict(os.environ, {"MARKER_PCB_TRIAL_TRANSPORT": mode,
                                 "MARKER_PCB_TRIAL_PROJECT_ID": project or f.project}):
        c.start_api()
    try:
        yield
    finally:
        c.stop(c.api)


def check_sql(c, confirmations):
    with closing(sqlite3.connect(f"file:{c.data_dir}/state.sqlite3?mode=ro", uri=True)) as db:
        assert db.execute("SELECT count(*) FROM pcb_trial_confirmations").fetchone()[0] == confirmations
        assert db.execute("SELECT count(*) FROM pcb_trial_artifacts").fetchone()[0] == 8
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return list(db.execute("SELECT request_id,status,result FROM pcb_trials ORDER BY message_id"))


def review(f, root, receipt, p16, p15, sibling, digests, child, messages):
    c = f.c
    rid = p16["request_id"]
    base = f.path + "/pcb-trials/" + rid
    confirm = base + "/confirm"
    body = {"submission_id": str(uuid4()), "project_id": f.project,
            "candidate_id": p16["candidate_id"], "manifest_sha256": p16["manifest_sha256"]}
    # Remove access to both the old source directory and the host's trial files.
    f.source.parent.rename(f.work / "offline-source")
    f.output.rename(f.work / "offline-trials")
    assert not f.source.exists() and not f.output.exists()
    # Record invocations while still delegating the genuine startup import to
    # the configured Python. Review must not start even a CAD projection.
    log = f.work / "cold-invocations.jsonl"
    monitor = f.work / "python-observer"
    monitor.write_text(f"""#!{sys.executable}
import json, os, sys
with open({str(log)!r}, 'a') as trace:
    print(json.dumps(sys.argv[1:]), file=trace)
os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
""")
    monitor.chmod(0o700)
    c.api_args = (*c.api_args[:-1], str(monitor))
    with cold(f, mode="off"):
        assert "pcb_trial_history_available" not in c.request("GET", f.path)
        c.request("GET", base, expected=404, raw=True)
        c.request("POST", confirm, body, expected=404, raw=True)
    with cold(f, project=str(uuid4())):
        assert "pcb_trial_history_available" not in c.request("GET", f.path)
        c.reject("GET", base, None, "not_found", 404)
        c.reject("POST", confirm, body, "not_found", 404)
    with cold(f):
        original = c.request("GET", f.path)
        assert original["pcb_trial_history_available"] and "pcb_trial_available" not in original
        assert "pcb_trial_history_available" not in c.request("GET", "/v1/sessions/" + f.other)
        assert original["current_preview_id"] == f.base["id"] and counts(c) == f.before
        snapshot = check_sql(c, 0)
        assert c.request("GET", f.path + "/messages") == messages
        assert c.request("POST", f.path + "/messages", root) == receipt
        assert c.request("POST", f.path + "/messages", child[0]) == child[1]
        assert child[1] in messages and child[1]["pcb_trial"]["origin"] == origin(p16)
        c.reject("POST", f.path + "/messages", {**root, "text": "改文"}, "submission_conflict")
        c.reject("POST", f.path + "/messages", {**root, "submission_id": str(uuid4())},
                 "pcb_trial_unavailable")
        c.reject("POST", f.path + "/messages", follow(root, "再沿装配 X 负方向移 1 mm", origin=origin(p16)),
                 "pcb_trial_unavailable")
        prior = state(f, rid)
        assert prior["candidate"] == p16 and files(c, p16) == digests and prior["confirmation_required"]
        assert prior["lineage"] == {"root_id": f.base["id"], "parent_id": f.base["id"],
                                    "before_mm": 20, "step_mm": -4, "after_mm": 16, "total_mm": -4}
        assert state(f, p15["request_id"])["candidate"] == p15
        for wrong in (sibling, f.other):
            c.reject("GET", base.replace(f.sid, wrong), None, "not_found", 404)
            c.reject("POST", confirm.replace(f.sid, wrong), body, "not_found", 404)
            for asset in p16["artifacts"]:
                c.reject("GET", asset["download_url"].replace(f.sid, wrong), None, "not_found", 404)
        for key, value in (("project_id", str(uuid4())), ("manifest_sha256", p15["manifest_sha256"]),
                           ("candidate_id", p15["candidate_id"]), ("manifest_sha256", "0"*64)):
            c.reject("POST", confirm, {**body, key: value}, "stale_selection")
        c.reject("POST", confirm, {**body, "path": "arbitrary"}, "bad_input", 422)
        assert check_sql(c, 0) == snapshot
        with ThreadPoolExecutor(max_workers=4) as pool:
            repeated = list(pool.map(lambda _: post(c, confirm, body), range(4)))
        assert sorted(code for code, _ in repeated) == [200, 200, 200, 201], repeated
        selection = repeated[0][1]
        assert all(result == selection for _, result in repeated)
        assert selection["status"] == "confirmed" and not selection["write_supported"]
        assert str(UUID(selection["confirmation_id"])) == selection["confirmation_id"]
        assert selection["request_id"] == rid and selection["session_id"] == f.sid
        assert all(selection[k] == v for k, v in body.items())
        assert state(f, rid)["confirmation"] == selection
        assert not state(f, rid)["confirmation_required"]
        assert "confirmation" not in state(f, p15["request_id"])
        c.reject("POST", confirm, {**body, "manifest_sha256": "a"*64}, "submission_conflict")
        c.reject("POST", confirm.replace(rid, p15["request_id"]), body, "submission_conflict")
        assert c.request("GET", f.path) == original and counts(c) == f.before
        assert c.request("GET", f.path + "/messages") == messages
        assert check_sql(c, 1) == snapshot
    with cold(f):
        assert c.request("POST", confirm, body) == selection
        assert state(f, rid)["confirmation"] == selection and files(c, p16) == digests
        assert c.request("POST", f.path + "/messages", root) == receipt
        assert c.request("POST", f.path + "/messages", child[0]) == child[1]
        assert c.request("GET", f.path) == original and counts(c) == f.before
        assert check_sql(c, 1) == snapshot
        newer = rearchive(c, f.sid, f.base, f.snapshot)
        assert newer["cad_identity"] == f.base["cad_identity"] and newer["id"] != f.base["id"]
        assert state(f, rid)["reason"] == "stale_selection"
        for item in p16["artifacts"]:
            c.reject("GET", item["download_url"], None, "stale_selection")
        c.reject("POST", confirm, {**body, "submission_id": str(uuid4())}, "stale_selection")
        c.reject("POST", confirm.replace(rid, p15["request_id"]), {
            **body, "submission_id": str(uuid4()), "candidate_id": p15["candidate_id"],
            "manifest_sha256": p15["manifest_sha256"]}, "stale_selection")
        assert check_sql(c, 1) == snapshot and counts(c) == {**f.before, "attempts": 2, "previews": 2}
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(calls) == 4 and all("-c" in args and "import cadquery" in args[-1] for args in calls), calls
    return {"history": "passed", "candidate_id": p16["candidate_id"], "hashes": digests,
            "confirmed": 1, "parallel": sorted(code for code, _ in repeated), "cold_cad": 0,
            "rearchive": "stale_selection", "production_before_rearchive": f.before}


def verify(args):
    initial = SimpleNamespace(bin_dir=args.previous_bin_dir or args.bin_dir, web_dir=args.web_dir)
    with prepared(initial) as f, patch("cad_samples.freecad_pcb.write_snapshot", wraps=write_snapshot) as builds:
        c = f.c
        route = f.path + "/messages"
        with connected(f):
            sibling = c.request("POST", f"/v1/projects/{f.project}/sessions",
                                {"submission_id": str(uuid4())}, expected=201)["session_id"]
            root = root_message(f)
            receipt = c.request("POST", route, root, 201)
            first = receipt["pcb_trial"]["request_id"]
            p16 = readback(f, first, 16)
            assert c.request("POST", route, root) == receipt and builds.call_count == 1
        http_contract.BIN_DIR = args.bin_dir.resolve()
        with connected(f):
            assert c.request("POST", route, root) == receipt and builds.call_count == 1
            correction = follow(root, "总位移改成 5 毫米", reply_to=first)
            second = c.request("POST", route, correction, 201)["pcb_trial"]["request_id"]
            p15 = readback(f, second, 15)
            checks, child = check_origins(f, root, receipt, p16, p15, sibling)
            messages = c.request("GET", route)
            assert builds.call_count == 2
            digests = files(c, p16)
            unchanged(f)
        result = review(f, root, receipt, p16, p15, sibling, digests, child, messages)
        assert builds.call_count == 2
        print(json.dumps({**result, **checks, "native_builds": builds.call_count}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    parser.add_argument("--previous-bin-dir", type=Path)
    with patch.dict(os.environ):
        for name in ("MARKER_PCB_TRIAL_PROJECT_ID", "MARKER_PCB_TRIAL_TRANSPORT",
                     "MARKER_PROVIDER_ACCESS_FILE", "MARKER_SLICE_SCRATCH"):
            os.environ.pop(name, None)
        verify(parser.parse_args())

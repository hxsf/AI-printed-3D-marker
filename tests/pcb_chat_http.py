"""Real single-worker API and frozen BREP pick. No host, model calls or trial CAD."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
from functools import partial
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import http_contract
from pcb_inspect_http import PcbTools, rearchive, seed

SWEEP = "harness_insertion_envelope_mm"
GAP = "minimum_gap_mm"
PROJECT = "MARKER_PCB_TRIAL_PROJECT_ID"


def counts(client):
    with sqlite3.connect(f"file:{client.data_dir}/state.sqlite3?mode=ro", uri=True) as db:
        return {key: db.execute(f"SELECT count(*) FROM {key}").fetchone()[0] for key in
                ("attempts", "previews", "remote_worker_jobs", "model_approvals", "slice_jobs", "print_queue")}


def post(client, path, body, headers=None):
    conn = HTTPConnection("127.0.0.1", urlsplit(client.url).port, timeout=55)
    try:
        conn.request("POST", path, json.dumps(body),
                     {"Content-Type": "application/json", **(headers or {})})
        response = conn.getresponse()
        return response.status, json.load(response)
    finally:
        conn.close()


def verify(c):
    def restart(project):
        c.stop(c.api)
        # Hold a real private channel open without answering or starting CAD.
        # Production has no switch to announce an absent producer.
        paused, child = socket.socketpair()
        c.addCleanup(paused.close)
        with child, patch.dict(os.environ, {PROJECT: project, "MARKER_PCB_TRIAL_TRANSPORT": "socketpair-v1"}), \
                patch.object(subprocess, "Popen", partial(subprocess.Popen, stdin=child)):
            c.start_api()

    def project():
        return c.request("POST", "/v1/projects", {"submission_id": str(uuid4()),
                         "start": {"kind": "blank"}}, expected=201)

    original = project()
    pid, sid = original["project_id"], original["default_session_id"]
    foreign = project()
    other = foreign["default_session_id"]
    sibling = c.request("POST", f"/v1/projects/{pid}/sessions", {"submission_id": str(uuid4())},
                        expected=201)["session_id"]
    session = f"/v1/sessions/{sid}"
    route = session + "/messages"
    trials = session + "/pcb-trials/"
    with TemporaryDirectory() as directory:
        root = Path(directory)
        site = PcbTools(root).inspect()["selections"]["Board"]
        prepared = seed.prepare(root / "base/snapshot", root / "base/source")
        _, preview = seed.archive(c.url, prepared, sid)
    version = preview["id"]
    reference = {"preview_id": version, "kind": "face",
                 "entity_id": "Board/" + site["reference"]["element_id"]}
    aid = c.annotate(preview, reference)["id"]
    pick = {"id": aid, "preview_id": version,
            "source": {"kind": "annotation", "annotation_id": aid, "view": {"point": [19, 11, 12.61]}}}
    source = {"base_preview_id": version, "source_commit_id": preview["source_commit_id"],
              "expected_input_revision": preview["input_revision"]}
    target = {"project_id": pid, "manifest_sha256": preview["snapshot"]["manifest_sha256"]}

    def message(text, reply=None):
        return {"submission_id": str(uuid4()), "text": text, "source_context": source,
                "attachments": [] if reply else [pick],
                "pcb_trial": {**target, **({"reply_to": reply} if reply else {})}}

    def read(req):
        state = c.request("GET", trials + req)
        assert state["request_id"] == req and state["session_id"] == sid
        assert state["project_id"] == pid and state["source_context"] == source
        assert not state["write_supported"] and "candidate" not in state
        return state

    def check(receipt, missing, root_id=None):
        trial = receipt["pcb_trial"]
        assert set(trial) == {"request_id", "root_message_id"}
        assert trial["root_message_id"] == (root_id or receipt["id"])
        assert receipt["source_context"] == source and receipt["source_dispatch"] == {"status": "no_action"}
        req = trial["request_id"]
        assert str(UUID(req)) == req
        state = read(req)
        assert state["message_id"] == receipt["id"] and state["root_message_id"] == trial["root_message_id"]
        assert state["missing"] == missing and state["status"] in (("awaiting_input",) if missing else ("queued", "running"))
        if missing:
            assert ("包络" in state["question"]) == (SWEEP in missing)
            assert ("最小间隙" in state["question"]) == (GAP in missing)
            assert "原值" not in state["question"] and "20" not in state["question"]
        return req

    def reject(body, code="stale_selection", status=409, path=route):
        before = c.request("GET", route)
        c.reject("POST", path, body, code, status)
        assert before == c.request("GET", route)

    start = message("把选中的控制板沿装配 X 负方向移动 4 毫米")
    assert "pcb_trial_available" not in c.request("GET", session)
    reject(start, "pcb_trial_unavailable")
    ordinary = {"submission_id": str(uuid4()), "text": "普通留言", "attachments": []}
    plain = c.request("POST", route, ordinary, expected=201)
    assert "pcb_trial" not in plain and "source_dispatch" not in plain
    restart(pid)
    assert c.request("POST", route, ordinary) == plain
    before = c.request("GET", session)
    assert before["pcb_trial_available"] is True
    assert "pcb_trial_available" not in c.request("GET", f"/v1/sessions/{other}")
    baseline = counts(c)
    assert baseline == dict(attempts=1, previews=1, remote_worker_jobs=0, model_approvals=0,
                            slice_jobs=0, print_queue=0)
    for key, value in (("project_id", foreign["project_id"]), ("manifest_sha256", "0" * 64)):
        reject({**start, "pcb_trial": {**target, key: value}})
    for key, value in (("source_commit_id", "0" * 40), ("expected_input_revision", 0),
                       ("clarification_of", str(uuid4()))):
        reject({**start, "source_context": {**source, key: value}})
    for key in ("driver", "script", "path", "expected_old_mm", "inspection", "minimum_gap_mm"):
        reject({**start, "pcb_trial": {**target, key: "untrusted"}}, "bad_input", 422)
    reject({**start, "attachments": []}, "invalid_reference", 422)
    no_point = deepcopy(start)
    del no_point["attachments"][0]["source"]["view"]["point"]
    reject(no_point, "invalid_reference", 422)
    reject({**start, "attachments": [pick, {**pick, "id": "extra"}]}, "invalid_reference", 422)
    off = deepcopy(start)
    off["attachments"][0]["source"]["view"]["point"][2] = 16
    reject(off, "pick_unresolved", 422)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: post(c, route, start), range(4)))
    assert sorted(code for code, _ in results) == [200, 200, 200, 201], results
    receipt = results[0][1]
    assert all(r == receipt for _, r in results)
    first = check(receipt, [SWEEP, GAP])
    root_id = receipt["id"]
    assert c.request("GET", route) == [plain, receipt]
    inspect = c.request("POST", session + "/pcb-inspect", {
        "message_id": root_id, "attachment_id": aid, "reference": reference,
        "manifest_sha256": target["manifest_sha256"]})
    assert inspect["anchor_mm"] == [19, 11, 12.6] and inspect["driver"]["value_mm"] == 20
    reject({**start, "text": "改成 6 毫米"}, "submission_conflict")
    reject({**start, "pcb_trial": {**target, "project_id": foreign["project_id"]}}, "submission_conflict")
    c.reject("GET", f"/v1/sessions/{sibling}/pcb-trials/{first}", None, "not_found", 404)
    c.request("POST", trials + first, {}, expected=405, raw=True)
    reject(message("1毫米", first), "invalid_pcb_intent", 422)
    reject(message("最小间隙 2 毫米", first), "unknown_clearance_basis", 422)
    reject(message("包络 17×6×6 mm", first), "unknown_clearance_basis", 422)
    reject(message("最小间隙1mm", str(uuid4())))
    reject(message("最小间隙1mm", first), path=f"/v1/sessions/{sibling}/messages")
    reject({**message("最小间隙1mm", first), "attachments": [pick]}, "invalid_reference", 422)

    # Lose a committed HTTP response, restart the API and resend the exact bytes.
    envelope = message("线束插拔包络沿 +X 方向 18×6×6 毫米", first)
    conn = HTTPConnection("127.0.0.1", urlsplit(c.url).port, timeout=45)
    try:
        conn.request("POST", route, json.dumps(envelope), {"Content-Type": "application/json"})
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            history = c.request("GET", route)
            if history[-1]["submission_id"] == envelope["submission_id"]:
                break
            time.sleep(.1)
        else:
            raise AssertionError("message not stored")
    finally:
        conn.close()  # No getresponse().
    restart(pid)
    second_receipt = c.request("POST", route, envelope)
    assert second_receipt == history[-1] and c.request("GET", route) == history
    second = check(second_receipt, [GAP], root_id)
    assert read(first)["reason"] == "stale_selection"
    reject(message("1", first))
    gap = message("1", second)
    code, gap_receipt = post(c, route, gap, {"X-Provider-Version": "not-authorized"})
    assert code == 201, (code, gap_receipt)
    third = check(gap_receipt, [], root_id)
    assert c.request("POST", route, gap) == gap_receipt
    reject(message("5mm", third), "invalid_pcb_intent", 422)
    corrected = message("改成 5 毫米", third)
    fourth = check(c.request("POST", route, corrected, expected=201), [], root_id)
    assert read(third)["reason"] == "stale_selection" and read(fourth)["reply_to"] == third
    # Compare the server's immutable handoff against a fresh production CAD
    # projection of the original message, including IDs and the exact point.
    with sqlite3.connect(f"file:{c.data_dir}/state.sqlite3?mode=ro", uri=True) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        rows = db.execute("SELECT request_id,inspection,intent FROM pcb_trials ORDER BY message_id").fetchall()
        assert [row[0] for row in rows] == [first, second, third, fourth]
        assert all(json.loads(row[1]) == inspect for row in rows)
        assert [json.loads(row[2])["magnitude_mm"] for row in rows] == [4, 4, 4, 5]
    reject(message("改成 6 毫米", third))
    assert c.request("POST", route, start) == receipt

    fresh = message("沿装配 X 轴负方向移动 1 mm，最小间隙 1 毫米")
    request = check(c.request("POST", route, fresh, expected=201), [SWEEP])
    note = {**ordinary, "submission_id": str(uuid4()), "source_context": source}
    saved = c.request("POST", route, note, expected=201)
    assert saved["source_dispatch"]["status"] == "disabled" and "pcb_trial" not in saved
    reject(message("18×6×6毫米", request))
    assert read(request)["reason"] == "stale_selection"
    complete = message("把控制板沿装配X负方向移动4mm，包络18×6×6mm，最小间隙1mm")
    final = check(c.request("POST", route, complete, expected=201), [])
    assert counts(c) == baseline and c.request("GET", session) == before
    history = c.request("GET", route)
    restart(foreign["project_id"])
    assert "pcb_trial_available" not in c.request("GET", session)
    assert c.request("POST", route, start) == receipt
    reject(message("改成5毫米", final))
    c.reject("GET", trials + final, None, "not_found", 404)
    restart(pid)
    assert read(final)["status"] in ("queued", "running")
    newer = rearchive(c, sid, preview, prepared)
    assert newer["id"] != version and newer["cad_identity"] == preview["cad_identity"]
    reject(message("改成5毫米", final))
    reject(message("沿装配X负方向移动4毫米"))
    assert read(final)["reason"] == "stale_selection"
    assert c.request("POST", route, start) == receipt and c.request("GET", route) == history
    assert counts(c) == {**baseline, "attempts": 2, "previews": 2}
    print(json.dumps({"status": "passed", "messages": len(history), "concurrent": sorted(k for k, _ in results),
                      "lost_response_and_restart": True, "same_geometry_new_version": "stale_selection",
                      "pick_mm": inspect["anchor_mm"], "original_x_mm": inspect["driver"]["value_mm"],
                      "before_rearchive": baseline, "trial_cad": False}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    client = http_contract.HttpContract()
    client.request_timeout = 55
    client.api_args = ("--single-worker", "--cad-python", sys.executable,
                       "--web-dir", str(args.web_dir.resolve()))
    with patch.dict(os.environ):
        for key in (PROJECT, "MARKER_PROVIDER_ACCESS_FILE", "MARKER_SLICE_SCRATCH"):
            os.environ.pop(key, None)
        try:
            client.setUp()
            verify(client)
        finally:
            client.doCleanups()

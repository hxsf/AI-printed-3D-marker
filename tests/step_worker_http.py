"""Raw STEP over loopback, real Worker process, native CAD, durable readback."""
import argparse
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from urllib.parse import urlsplit

import cadquery as cq

import http_contract as http
from step_origin_http import counts, uid, verify
from step_units import reopen_units, verify_units


def wait_for(check, seconds=40):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.04)
    raise AssertionError(f"did not observe {check}")


def ingest(client, pid, other, submission, step, old_assets):
    request = client.request
    work = Path(client.temp.name) / "worker"

    def route(key, owner=pid):
        return f"/v1/projects/{owner}/step-sessions/{key}"

    def put(key, data, status=202, owner=pid, media="model/step", chunks=False):
        address = urlsplit(client.url)
        conn = HTTPConnection(address.hostname, address.port, timeout=10)
        try:
            payload = iter((data[:1024], data[1024:])) if chunks else data
            conn.request("PUT", route(key, owner), payload, {"Content-Type": media}, encode_chunked=chunks)
            response = conn.getresponse()
            value = json.loads(response.read())
            assert response.status == status, (response.status, value)
            return value
        finally:
            conn.close()

    def start_worker(timeout=30):
        proc = subprocess.Popen([sys.executable, str(http.ROOT / "deploy/worker-entrypoint.py"),
                                 "--api", client.url, "--work-dir", str(work), "--producer-dir", str(http.ROOT),
                                 "--poll-seconds", "0.05", "--task-timeout", str(timeout)])
        client.processes.append(proc)
        return proc

    def settled(row, state):
        aid = row["attempt_id"]
        history = work / "journals" / (aid + ".json")
        wait_for(history.is_file)
        journal = json.loads(history.read_bytes())
        assert journal["phase"] == "settled" and journal["child_group_exited"]
        assert journal["job"]["step"] == {k: row[k] for k in
            ("attempt_id", "session_id", "project_id", "sha256", "byte_length")}
        assert not (work / "attempts" / aid / "scratch").exists()
        with sqlite3.connect(f"file:{client.data_dir}/state.sqlite3?mode=ro", uri=True) as db:
            assert db.execute("SELECT state,step_bytes FROM remote_worker_jobs WHERE attempt_id=?",
                              (aid,)).fetchone() == ("settled", None)
        result = request("GET", route(row["submission_id"]))
        assert result["state"] == state, (result, journal)
        if state != "ready":
            assert result["preview_id"] is None
            assert request("GET", "/v1/sessions/" + row["session_id"] + "/previews") == []
        return journal

    baseline = counts(client)
    for data in (b"", b"/tmp/input.step", b"https://example.invalid/a", b"import os", step[:-100],
                 old_assets["model.stl"]):
        put(uid(), data, 422)
    put(uid(), step, 415, media="text/plain")
    for chunks in (False, True):
        put(uid(), b"x" * (512 * 1024 + 1), 413, chunks=chunks)
    assert put(uid(), step, 409, owner=other["project_id"])["error"]["code"] == "project_busy"
    assert counts(client) == baseline
    print("PASS media, length and chunked limits, project lock, no pre-admission writes")

    key = uid()
    queued = put(key, step)
    assert put(key, step, 200) == queued and queued["state"] == "queued"
    assert put(key, step.replace(b"Author", b"Person"), 409)["error"]["code"] == "submission_conflict"
    assert put(key, step, 409, owner=other["project_id"])["error"]["code"] == "submission_conflict"
    request("DELETE", route(key, other["project_id"]), expected=404)
    assert put(uid(), step, 409)["error"]["active_session_id"] == queued["session_id"]
    client.reject("POST", f"/v1/attempts/{queued['attempt_id']}/previews",
                  dict(client.preview_body(queued), complete=True), "step_claim_required")
    client.reject("POST", f"/v1/attempts/{queued['attempt_id']}/finish",
                  dict(input_revision=1, outcome="completed"), "step_claim_required")
    cancelled = request("DELETE", route(key))
    assert cancelled["state"] == "cancelled" and request("DELETE", route(key)) == cancelled
    assert put(key, step, 200) == cancelled
    print("PASS duplicate/conflict, generic producer fenced, queued cancellation")

    key = uid()
    timed = put(key, step)
    client.stop(client.api)
    client.start_api()
    assert request("GET", route(key)) == timed
    worker = start_worker(0.15)
    assert settled(timed, "failed")["exit_reason"] == "timeout"
    client.stop(worker)
    assert worker.returncode == 0
    print("PASS queued restart and Worker timeout without publication")

    key = uid()
    running = put(key, step)
    worker = start_worker()
    active = work / "active.json"

    def running_job():
        job = json.loads(active.read_bytes()) if active.is_file() else {}
        return job["job"] if job.get("phase") == "running" else None

    job = wait_for(running_job)
    path = "/v1/worker/jobs/" + running["attempt_id"]
    claim = {k: job[k] for k in ("worker_id", "input_revision", "step")}
    client.reject("POST", path + "/step-input", dict(claim, worker_id=uid()), "worker_owner_mismatch")
    for field in ("attempt_id", "session_id", "project_id", "sha256"):
        wrong = dict(claim, step=dict(claim["step"], **{field: uid()}))
        client.reject("POST", path + "/step-input", wrong, "step_claim_mismatch")
        client.reject("POST", path + "/step-result", dict(claim=wrong, outcome="failed"), "step_claim_mismatch")
    client.reject("POST", path + "/step-input", dict(claim, input_revision=2), "stale_attempt")
    assert request("DELETE", route(key))["state"] == "cancelled"
    journal = settled(running, "cancelled")
    assert journal["exit_reason"] == "cancelled"
    client.reject("POST", path + "/step-result", dict(claim=claim, outcome="failed"), "step_claim_mismatch")
    print("PASS owner, scope, digest and attempt fences, live child cancelled, late result refused")

    pair = cq.Compound.makeCompound([cq.Solid.makeBox(1, 1, 1), cq.Solid.makeBox(1, 1, 1, (4, 0, 0))])
    file = Path(client.temp.name) / "synthetic.step"
    pair.exportStep(str(file))
    assert len(cq.importers.importStep(str(file)).solids().vals()) == 2
    for bad in (step.replace(b"#1 = APPLICATION_PROTOCOL_DEFINITION", b"#1 = INVALID"),
                step.replace(b"CARTESIAN_POINT('',(0.,0.,0.))", b"CARTESIAN_POINT('',(#999999))", 1),
                step.replace(b"Author", b"https://example.invalid/linked.step"), file.read_bytes(), step + step):
        row = put(uid(), bad)
        assert settled(row, "failed")["exit_code"] != 0
        assert put(row["submission_id"], bad, 200)["state"] == "failed"
    assert counts(client)["snapshot_artifacts"] == baseline["snapshot_artifacts"]
    print("PASS malformed topology, external link, two solids and concatenation never publish")

    # A new, non-allowlisted solid goes through the same real converter.
    cq.Solid.makeBox(5, 6, 7).exportStep(str(file))
    box = file.read_bytes()
    assert box != step
    extra = put(uid(), box)
    assert settled(extra, "ready")["exit_code"] == 0
    [obj] = request("GET", "/v1/sessions/" + extra["session_id"] + "/previews")
    assert request("GET", f"/v1/previews/{obj['id']}/artifacts/origin.step", raw=True) == box
    manifest = json.loads(request("GET", f"/v1/previews/{obj['id']}/artifacts/manifest.json", raw=True))
    assert abs(manifest["volume_mm3"] - 210) < 1e-6
    print("PASS generated box 210 mm³", sha256(box).hexdigest())

    unit_annotations = verify_units(client, put, settled)
    queued = put(submission, step, chunks=True)
    assert settled(queued, "ready")["exit_code"] == 0
    ready = put(submission, step, 200)
    assert ready == request("GET", route(submission))
    assert ready["attempt_id"] == queued["attempt_id"] and ready["state"] == "ready"
    client.reject("DELETE", route(submission), None, "step_terminal")
    client.stop(worker)
    assert worker.returncode == 0 and not active.exists()
    assert counts(client)["preview_source_commits"] == baseline["preview_source_commits"]
    client.stop(client.api)
    client.start_api()
    reopen_units(client, unit_annotations)
    row = request("GET", f"/v1/projects/{pid}/sessions/{ready['session_id']}")
    assert row["step_import"] == ready and row["origin"]["preview_id"] == ready["preview_id"]
    print("PASS real Worker, idempotent release", ready)
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http.BIN_DIR)
    parser.add_argument("--chromium")
    args = parser.parse_args()
    http.BIN_DIR = args.bin_dir.resolve()
    client = http.HttpContract(methodName="runTest")
    client.api_args = ("--cad-python", sys.executable, "--single-worker", "--web-dir", str(http.ROOT / "web/dist"))
    client.request_timeout = 40
    try:
        client.setUp()
        verify(client, args.chromium, ingest)
    finally:
        client.doCleanups()

"""Race two project sessions against another project using real single-worker CAD.

After building marker-api, cad-agent and web/dist, run
python3 tests/worker_project_writes.py target/debug web/dist
"""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from uuid import uuid4

from cad_snapshot_contract import encode
from fixtures.initial_project_decision import COMPLETE
from project_sessions_http import ROOT, api, race, snapshots, submit


def initial():
    return submit(text=COMPLETE, attachments=[], source_context=dict(
        expected_input_revision=0, base_preview_id=None, source_commit_id=None))


def edit(get, base):
    pid = base["id"]
    index = get(f"/v1/previews/{pid}/artifacts/geometry-index.json")
    wall, = [f for f in index["faces"] if f["description"]["geometry_type"] == "CYLINDER"]
    reference = dict(preview_id=pid, kind="face", entity_id="square-washer/" + wall["element_id"])
    note = get(f"/v1/previews/{pid}/annotations", dict(text="安装孔", reference=reference), 201)
    tag = dict(id=str(uuid4()), preview_id=pid, source=dict(kind="annotation", annotation_id=note["id"]))
    return submit(text="只改这个孔，直径改为 8.8 mm", attachments=[tag], source_context=dict(
        expected_input_revision=base["input_revision"], base_preview_id=pid,
        source_commit_id=base["source_commit_id"]))


def archived_input(get, preview):
    files = {a["name"]: get(a["download_url"], raw=True) for a in preview["snapshot"]["artifacts"]}
    manifest = files["manifest.json"]
    return dict(input_revision=preview["input_revision"], complete=True, snapshot=dict(
        manifest_base64=encode(manifest),
        artifacts={name: encode(files[name]) for name in json.loads(manifest)["artifacts"]},
        source_files={k.removeprefix("source/"): encode(v) for k, v in files.items() if k.startswith("source/")}))


def session(sid):
    return "/v1/sessions/" + sid


def session_state(get, data, members, sid):
    root = session(sid)
    return (get(root), get(members + "/" + sid), get(root + "/messages"), get(root + "/events"),
            snapshots(get, sid), set((data / "workspaces" / sid).glob("*")))


def check(binaries, web, tmp):
    data = tmp / "data"
    options = ("--single-worker", "--web-dir", web, "--cad-python", sys.executable,
               "--worker-initial-project-decision", ROOT / "tests/fixtures/initial_project_decision.py")
    worker = dict(worker_id=str(uuid4()))
    claim = "/v1/worker/jobs/claim"

    def complete(get, job):
        result = get(f"/v1/worker/jobs/{job['id']}/complete", dict(worker, input_revision=job["input_revision"]))
        assert result["released"] and result["job"]["state"] == "settled"

    def build(get, url, job):
        # Drive claim and settlement separately so the post-archive window is deterministic.
        assert job["state"] == "reserved"
        confirmation = dict(worker, input_revision=job["input_revision"], journal_id=str(uuid4()))
        assert get(f"/v1/worker/jobs/{job['id']}/confirm", confirmation)["job"]["state"] == "claimed"
        scratch = tmp / job["id"]
        scratch.mkdir()
        subprocess.run([binaries / "cad-agent", "--api", url, "--attempt", job["id"],
                        "--workspace", scratch, "--python", sys.executable, "--worker-initial-project",
                        "--worker-id", worker["worker_id"]], cwd=ROOT, check=True, timeout=60,
                       stdout=subprocess.DEVNULL)
        assert get("/v1/attempts/" + job["id"])["state"] == "completed"
        assert get(session(job["session_id"]))["state"] == "idle"

    def claim_for(get, url, message):
        # The other project may precede either contender in the single Worker's FIFO.
        job = get(claim, worker)["job"]
        if job["session_id"] == third:
            assert job["id"] == accepted[third]["source_dispatch"]["attempt_id"]
            build(get, url, job)
            complete(get, job)
            job = get(claim, worker)["job"]
        assert job["id"] == message["source_dispatch"]["attempt_id"]
        assert job["session_id"] == message["session_id"]
        return job

    with api(binaries, data, *options) as (get, url):
        project, other = [get("/v1/projects", submit(start=dict(kind="blank")), 201) for _ in range(2)]
        members = f"/v1/projects/{project['project_id']}/sessions"
        parallel = f"/v1/projects/{other['project_id']}/sessions"
        first, third = project["default_session_id"], other["default_session_id"]
        second = get(members, submit(), 201)["session_id"]
        seed = get(session(first) + "/messages", initial(), 201)
        job = get(claim, worker)["job"]
        assert job["id"] == seed["source_dispatch"]["attempt_id"]
        build(get, url, job)
        complete(get, job)
        (base, source), = snapshots(get, first)
        bodies = {first: edit(get, base), second: initial(), third: initial()}
        calls = {sid: (session(sid) + "/messages", body) for sid, body in bodies.items()}
        before = {sid: session_state(get, data, members, sid) for sid in (first, second)}
        results = race(get, calls.values())
        assert [status for status, _ in results] == [201, 201, 409], results
        accepted = {msg["session_id"]: msg for status, msg in results if status == 201}
        owner, = accepted.keys() - {third}
        idle, = {first, second} - {owner}
        assert third in accepted and get(parallel)["active_session_id"] == third

        def blocked(get):
            assert get(members)["active_session_id"] == owner
            error = get(*calls[idle], 409)["error"]
            assert error["code"] == "project_busy" and error["active_session_id"] == owner
            assert session_state(get, data, members, idle) == before[idle]

        denied = results[-1][1]["error"]
        assert denied["code"] == "project_busy" and denied["active_session_id"] == owner
        blocked(get)
        with sqlite3.connect(f"file:{data}/state.sqlite3?mode=ro", uri=True) as db:
            pending = db.execute("SELECT attempt_id FROM remote_worker_jobs WHERE state='queued'").fetchall()
            assert {aid for aid, in pending} == {m["source_dispatch"]["attempt_id"] for m in accepted.values()}
            assert db.execute("SELECT count(*) FROM attempts").fetchone() == (3,)
        print("PASS same-project 201/409, other project 201, two durable jobs, no rejected write")

        job = claim_for(get, url, accepted[owner])
        settle = f"/v1/worker/jobs/{job['id']}/complete"
        ack = dict(worker, input_revision=job["input_revision"])
        assert get(settle, ack, 409)["error"]["code"] == "worker_job_running"
        blocked(get)
        build(get, url, job)
        blocked(get)
        published = snapshots(get, owner)
        replay = archived_input(get, published[-1][0])

    with api(binaries, data, *options) as (get, url):
        resumed = get(claim, worker)
        assert resumed["resumed"] and resumed["job"]["id"] == job["id"]
        assert resumed["job"]["attempt_state"] == "completed"
        assert get(settle, dict(ack, worker_id=str(uuid4())), 409)["error"]["code"] == "worker_owner_mismatch"
        assert get(settle, dict(ack, input_revision=0), 409)["error"]["code"] == "revision_conflict"
        blocked(get)
        assert get(*calls[owner]) == accepted[owner]
        complete(get, job)
        assert get(members)["active_session_id"] is None
        retry = get(*calls[idle], 201)
        assert get(members)["active_session_id"] == idle
        late = get(f"/v1/attempts/{job['id']}/previews", replay, 409,
                   headers={"x-marker-worker-id": worker["worker_id"]})
        assert late["error"]["code"] == "stale_attempt"
        assert snapshots(get, owner) == published
        print("PASS claim retained after archive and restart, explicit retry, late CAD rejected")

        job = claim_for(get, url, retry)
        build(get, url, job)
        complete(get, job)
        assert get(claim, worker)["job"] is None
        assert get(members)["active_session_id"] is None and get(parallel)["active_session_id"] is None
        original, (child, version) = snapshots(get, first)
        assert original == (base, source) and child["base_preview_id"] == base["id"]
        assert base["parameters"]["hole_diameter_mm"] == 8
        assert child["parameters"]["hole_diameter_mm"] == 8.8
        assert version["parent_commit_id"] == base["source_commit_id"]
        commits = {base["source_commit_id"], child["source_commit_id"]}
        for sid in (second, third):
            (root, version), = snapshots(get, sid)
            assert root["session_id"] == sid and version["parent_commit_id"] is None
            commits.add(root["source_commit_id"])
        assert len(commits) == 4
        with sqlite3.connect(f"file:{data}/state.sqlite3?mode=ro", uri=True) as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.execute("SELECT state,count(*) FROM remote_worker_jobs GROUP BY state").fetchall() == [
                ("settled", 4)]
            assert {row[0] for row in db.execute("SELECT commit_id FROM preview_source_commits")} == commits
        print("PASS four distinct source commits, original parent and all archived byte digests intact")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="marker-project-workers-") as folder:
        check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(folder).resolve())

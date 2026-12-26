#!/usr/bin/env python3
"""Exercise two-level project admission against a real loopback API and disposable data."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import selectors
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from cad_snapshot_contract import bundle

ROOT = Path(__file__).resolve().parents[1]


def submit(**fields):
    return {"submission_id": str(uuid4()), **fields}


@contextmanager
def api(binaries, data, *options):
    proc = subprocess.Popen([str(binaries / "marker-api"), "--data-dir", str(data), "--bind", "127.0.0.1:0", *options],
                            stdout=subprocess.PIPE, text=True)
    try:
        with selectors.DefaultSelector() as ready:
            ready.register(proc.stdout, selectors.EVENT_READ)
            assert ready.select(15), "API startup timeout"
        line = proc.stdout.readline().strip()
        assert line.startswith("LISTENING http://127.0.0.1:"), line
        origin = line.removeprefix("LISTENING ")

        def request(path, body=None, status=200, raw=False, headers=None):
            req = Request(origin + path, data=None if body is None else json.dumps(body).encode(),
                          headers={"Content-Type": "application/json", **(headers or {})})
            try:
                result = build_opener(ProxyHandler({})).open(req, timeout=15)
            except HTTPError as error:
                result = error
            with result:
                payload = result.read()
                if path.startswith(("/v1/projects", "/v1/unassigned-sessions")):
                    assert result.headers["Cache-Control"] == "no-store", (path, result.status)
                if status is None:
                    return result.status, json.loads(payload)
                assert result.status == status, (path, result.status, payload[:300])
                return payload if raw else json.loads(payload)
        yield request, origin
    finally:
        proc.terminate()
        assert proc.wait(timeout=15) == 0
        proc.stdout.close()


def race(request, calls):
    gate = Barrier(len(calls))

    def run(call):
        gate.wait(timeout=10)
        return request(*call, status=None)

    with ThreadPoolExecutor(len(calls)) as pool:
        return sorted(pool.map(run, calls), key=lambda row: row[0])


def archive_revision(request, root, variant, base=None):
    """Upload a frozen test archive without dispatching a modeling command."""
    session = request(root)
    attempt = request(root + "/attempts", dict(
        expected_input_revision=session["input_revision"], base_preview_id=base,
        goal="Import review archive"), 201)
    return request(f"/v1/attempts/{attempt['id']}/previews", dict(
        input_revision=attempt["input_revision"], snapshot=bundle(variant), complete=True), 201)


def snapshots(request, sid):
    records = []
    for preview in request(f"/v1/sessions/{sid}/previews"):
        pid = preview["id"]
        version = request(f"/v1/previews/{pid}/source-version")["source"]
        assert version["source_commit_id"] == preview["source_commit_id"]
        for item in preview["snapshot"]["artifacts"]:
            content = request(item["download_url"], raw=True)
            assert len(content) == item["byte_length"]
            assert hashlib.sha256(content).hexdigest() == item["sha256"]
        records.append((preview, version))
    return records


def active(row):
    assert row["name"] and row["last_active_at"].endswith("Z")
    instant = datetime.fromisoformat(row["last_active_at"].replace("Z", "+00:00"))
    assert instant.tzinfo == timezone.utc
    return instant


def check(binaries, data):
    root = "/v1/projects"
    with api(binaries, data) as (get, url):
        assert get(root) == {"items": [], "next_before": None}
        subprocess.run([sys.executable, str(ROOT / "web/scripts/seed-review.py"),
                        "--api", url, "--bin-dir", str(binaries), "--create-project",
                        "--registry", str(data / "workbench-sessions.json")], check=True)
        [project] = get(root)["items"]
        pid, first = project["project_id"], project["default_session_id"]
        assert pid != first
        assert get(f"{root}/{pid}") == project
        published = snapshots(get, first)
        (old, _), (latest, _) = published
        assert old["id"] != latest["id"] and latest["base_preview_id"] == old["id"]
        assert get(f"/v1/sessions/{first}")["current_preview_id"] == latest["id"]
        blank = submit(start={"kind": "blank"}, name="另一个项目")
        [(code, other), (created, again)] = race(get, [(root, blank)] * 2)
        assert (code, created) == (200, 201) and other == again
        other_id, third = other["project_id"], other["default_session_id"]
        assert len({pid, first, other_id, third}) == 4
        assert get(root, {**blank, "name": "冲突"}, 409)["error"]["code"] == "submission_conflict"
        assert get(f"/v1/sessions/{third}")["input_revision"] == 0
        assert get("/v1/unassigned-sessions") == {"items": [], "next_before": None}
        assert get(root, {**blank, "session_name": "重命名"}, 409)["error"]["code"] == "submission_conflict"
        [initial] = get(f"{root}/{other_id}/sessions")["items"]
        assert initial["name"] == "会话 1" and initial["created_at"] == initial["last_active_at"]
        for path in ("events", "messages", "previews"):
            assert get(f"/v1/sessions/{third}/{path}") == []
        members = f"{root}/{pid}/sessions"
        add = submit(name="另一种思路")
        [(code, child), (created, again)] = race(get, [(members, add)] * 2)
        assert (code, created) == (200, 201) and child == again
        second = child["session_id"]
        assert child["project_id"] == pid and second != first
        get(f"{root}/{other_id}/sessions", add, 409)
        get(members, {"submission_id": blank["submission_id"]}, 409)
        get(members + "/" + third, status=404)
        get(f"{root}/{first}/sessions", status=404)
        assert get(members + "/" + second) == child
        assert get(members)["default_session_id"] == first
        assert child["name"] == "另一种思路" and child["last_active_at"] == child["created_at"]
        assert get(members + "/" + first)["name"] == "风扇座评审"
        get(members, {**add, "name": "意外改名"}, 409)
        page = get(members + "?limit=1")
        assert page["items"] == [child] and page["active_session_id"] is None
        assert get(members + f"?limit=1&before={page['next_before']}")["items"][0]["session_id"] == first
        assert {v["session_id"] for v in get(members)["items"]} == {first, second}
        for path in (root, members):
            for query, status in (("limit=0", 422), ("limit=51", 422), ("before=0", 422),
                                  ("before=bad", 400), ("other=1", 400), ("limit=2&limit=1", 400)):
                get(path + "?" + query, status=status)
        start = {"kind": "archive", "source_project_id": pid, "source_session_id": first,
                 "preview_id": old["id"], "manifest_sha256": old["snapshot"]["manifest_sha256"],
                 "source_commit_id": old["source_commit_id"]}
        frozen = submit(start=start, name="从明确选定的旧版开始")
        page = get(root + "?limit=1")
        independent = get(root, frozen, 201)
        assert independent["start"] == start
        assert get(root, frozen) == independent
        assert get(root + f"?limit=1&before={page['next_before']}") == {"items": [project], "next_before": None}
        assert get(f"/v1/sessions/{independent['default_session_id']}/previews") == []
        assert get(root, {**frozen, "start": {"kind": "blank"}}, 409)["error"]["code"] == "submission_conflict"
        for patch in ({"source_session_id": second}, {"source_project_id": other_id}, {"source_project_id": None},
                      {"source_commit_id": latest["source_commit_id"]}, {"manifest_sha256": "0" * 64},
                      {"preview_id": str(uuid4())}):
            assert get(root, submit(start={**start, **patch}), 422)["error"]["code"] == "invalid_reference"
        for invalid in ({"kind": "file", "path": "local.stl"}, {"kind": "script", "source": "pass"},
                        {"kind": "blank", "url": "file:///tmp/example"}, {**start, "bytes": "AA=="}):
            get(root, submit(start=invalid), 422)
        get(root, submit(name="   ", start={"kind": "blank"}), 422)
        get(root, submit(name="x" * 4096, start={"kind": "blank"}), 413)
        assert len(get(root)["items"]) == 3
        print("PASS project and session pagination, idempotency, scoped archive", pid, first, second, start)
        rev = {sid: get(f"/v1/sessions/{sid}")["input_revision"] for sid in (first, second, third)}

        def command(sid):
            return f"/v1/sessions/{sid}/attempts", {"expected_input_revision": rev[sid],
                                                  "goal": "isolated public fixture", "base_preview_id": None}

        get(command(second)[0], {**command(second)[1], "base_preview_id": old["id"]}, 422)
        before = {sid: get(f"/v1/sessions/{sid}") for sid in (first, second)}
        [(ok, running), (blocked, denied)] = race(get, [command(first), command(second)])
        assert (ok, blocked) == (201, 409)
        owner = running["session_id"]
        idle = second if owner == first else first
        assert denied["error"]["code"] == "project_busy" and denied["error"]["active_session_id"] == owner
        assert get(members)["active_session_id"] == owner
        assert get(f"/v1/sessions/{idle}") == before[idle]
        assert get(f"/v1/sessions/{owner}/attempts",
                   {**command(owner)[1], "expected_input_revision": running["input_revision"]}, 409
                   )["error"]["active_session_id"] == owner
        prior = {sid: get(members + "/" + sid) for sid in (first, second)}
        message = submit(text="切换后保存", attachments=[])
        path = f"/v1/sessions/{idle}/messages"
        delivered = get(path, message, 201)
        assert delivered["attachments"] == []
        idle_row = get(members + "/" + idle)
        assert active(idle_row) > active(prior[idle])
        assert get(path, message) == delivered and get(members + "/" + idle) == idle_row
        assert get(members + "/" + owner) == prior[owner]
        get(f"/v1/attempts/{running['id']}/events",
            {"input_revision": running["input_revision"], "message": "已收到"}, 201)
        owner_row = get(members + "/" + owner)
        assert active(owner_row) > active(prior[owner])
        latest_rows = {idle: idle_row, owner: owner_row}
        assert get(members)["items"] == [latest_rows[second], latest_rows[first]]
        print("PASS persisted UTC user and Agent activity, polling and retries are read-only", latest_rows)
        assert snapshots(get, first) == published
        parallel = get(*command(third), 201)
        for row in (running, parallel):
            folder = Path(row["workspace_path"])
            assert folder.is_dir() and folder == data / "workspaces" / row["session_id"] / row["id"]
            (folder / "owned.txt").write_text(row["session_id"])
        assert Path(running["workspace_path"]) != Path(parallel["workspace_path"])
        assert (Path(running["workspace_path"]) / "owned.txt").read_text() == owner
        listing = get(root)
        print("PASS one winner, no supersession, separate on-disk workspaces", owner, third)
    with api(binaries, data) as (get, url):
        assert get(root) == listing and get(root, frozen) == independent and get(root, blank) == other
        assert get(members, add) == latest_rows[second] and get(members)["active_session_id"] == owner
        assert get(members + "/" + second) == latest_rows[second]
        assert get(members)["items"] == [latest_rows[second], latest_rows[first]]
        assert get(f"/v1/sessions/{idle}/messages")[0]["text"] == "切换后保存"
        assert get(*command(idle), 409)["error"]["active_session_id"] == owner
        assert get(f"/v1/sessions/{idle}") == before[idle]
        for row in (running, parallel):
            get(f"/v1/attempts/{row['id']}/finish", {"input_revision": row["input_revision"], "outcome": "failed"})
        assert get(members)["active_session_id"] is None
        assert get(f"/v1/sessions/{idle}") == before[idle]
        next_attempt = get(*command(idle), 201)
        get(f"/v1/attempts/{next_attempt['id']}/finish",
            {"input_revision": next_attempt["input_revision"], "outcome": "failed"})
        assert get(members)["active_session_id"] is None
        assert snapshots(get, first) == published
        print("PASS restart, exact retry, manual admission after release, unchanged Git and asset digests")
    with sqlite3.connect(data / "state.sqlite3") as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM projects").fetchone() == (3,)
        assert db.execute("SELECT count(*) FROM sessions").fetchone() == (4,)
        assert db.execute("SELECT count(*) FROM previews").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM remote_worker_jobs").fetchone() == (0,)
        assert db.execute("SELECT count(*) FROM attempts").fetchone() == (5,)
    print("PASS rollback counts and referential integrity")
    # Deliberately damage only the temporary fixture, keeping the stored digest intact.
    with sqlite3.connect(data / "state.sqlite3") as db:
        db.execute("DROP TRIGGER immutable_artifact_update")
        assert db.execute("UPDATE snapshot_artifacts SET content=zeroblob(length(content)) "
                          "WHERE preview_id=? AND name='model.glb'", (old["id"],)).rowcount == 1
    with api(binaries, data) as (get, _):
        assert get(root, submit(start=start), 409)["error"]["code"] == "archive_unavailable"
        assert get(root) == listing
        standalone = [get("/v1/sessions", {}, 201)["id"] for _ in range(2)]
        legacy = "/v1/unassigned-sessions"
        page = get(legacy + "?limit=1")
        end = get(legacy + "?limit=1&before=" + page["next_before"])
        assert end["next_before"] is None
        assert [item["session_id"] for item in page["items"] + end["items"]] == sorted(standalone, reverse=True)
        for item in get(legacy)["items"]:
            assert item["name"] and item["created_at"] == item["last_active_at"]
            assert set(item) == {"session_id", "name", "created_at", "last_active_at"}
    print("PASS corrupt archive rejected and unassigned sessions isolated")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="marker-project-test-") as folder:
        check(args.bin_dir.resolve(), Path(folder).resolve())

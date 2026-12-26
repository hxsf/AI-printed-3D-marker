"""Loopback API and disposable store. Optional --previous-bin-dir seeds v17 or v18."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from threading import Barrier
from urllib.parse import urlsplit
from uuid import uuid4

import http_contract as http
from current_cold_start import database_state, files
from cad_snapshot_contract import fixture_dir


def uid():
    return str(uuid4())


def check_state(data, version, *, migrated=False):
    state = database_state(data / "state.sqlite3")
    assert state["user_version"] == version
    with closing(sqlite3.connect(f"file:{data}/state.sqlite3?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        # Normalize only the widened CHECK and the newly added empty name. Include indexes, triggers,
        # original rowids, all receipt fields, content digests and unrelated rows.
        definition, = db.execute("SELECT sql FROM sqlite_schema WHERE name='conversation_files'").fetchone()
        maximum = 524288 if version == 18 else 1048576
        assert f"BETWEEN 1 AND {maximum}" in definition
        if migrated:
            assert version == 23
            # No Worker ran during migration. A legacy job must never be
            # backfilled as an unconfirmed reservation.
            reservations = state["tables"].pop("remote_worker_reservations")
            assert reservations["rows"] == 0
            assert not db.execute("SELECT 1 FROM conversation_files WHERE display_name IS NOT NULL").fetchone()
            definition = definition.replace(""", display_name TEXT
                    CHECK(display_name IS NULL OR (typeof(display_name)='text'
                        AND length(CAST(display_name AS BLOB)) BETWEEN 1 AND 255))""", "")
        state["tables"]["conversation_files"]["schema_sha256"] = sha256(
            definition.replace(f"BETWEEN 1 AND {maximum}", "BETWEEN 1 AND MAX").encode()).hexdigest()
        state["objects"] = db.execute("""SELECT type,name,sql FROM sqlite_schema
            WHERE name!='conversation_files' ORDER BY type,name""").fetchall()
        # The worker job-kind CHECK changed independently of attachment storage.
        # Keep the exact column definitions, foreign keys and row digests.
        jobs = json.dumps([db.execute(f"PRAGMA {pragma}(remote_worker_jobs)").fetchall()
                           for pragma in ("table_info", "foreign_key_list")])
        state["tables"]["remote_worker_jobs"]["schema_sha256"] = sha256(jobs.encode()).hexdigest()
        state["objects"] = [(typ, name, jobs if name == "remote_worker_jobs" else sql)
                            for typ, name, sql in state["objects"]]
        if migrated:
            for extra in ("parameter_proposals", "parameter_confirmations"):
                if extra in state["tables"]:
                    assert state["tables"].pop(extra)["rows"] == 0
                    added = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE tbl_name=?", (extra,))}
                    state["objects"] = [obj for obj in state["objects"] if obj[1] not in added]
            for number, column in enumerate(("attempt_id", "journal_id"), 1):
                index = f"sqlite_autoindex_remote_worker_reservations_{number}"
                assert db.execute("SELECT name FROM pragma_index_info(?)", (index,)).fetchall() == [(column,)]
                state["objects"].remove(("index", index, None))
            state["objects"].remove(next(obj for obj in state["objects"] if obj[:2] == (
                "table", "remote_worker_reservations")))
            state["objects"].remove(next(obj for obj in state["objects"] if obj[:2] == (
                "trigger", "freeze_conversation_file_name")))
        # Compare rowid bindings separately from the hash of all original fields.
        state["ids"] = db.execute("SELECT rowid,session_id,file_id FROM conversation_files ORDER BY rowid").fetchall()
        if migrated:
            original = [row[:-1] for row in db.execute("SELECT * FROM conversation_files")]
            encoded = sorted(json.dumps(row, default=lambda b: {"blob_hex": b.hex()}) for row in original)
            state["tables"]["conversation_files"]["rows_sha256"] = sha256(json.dumps(encoded).encode()).hexdigest()
    return state["tables"], state["objects"], state["ids"], files(data / "model-sources")


def refuses(binary, data, reason, *flags):
    result = subprocess.run([str(binary / "marker-api"), "--data-dir", str(data),
                             "--bind", "127.0.0.1:0", *flags], capture_output=True, timeout=10)
    assert result.returncode != 0 and reason in result.stderr, result.stderr[:300]


def upgrade_copy(c, binaries, sid, expired, step):
    # Model an elapsed day without sleeping, changing the clock or disabling guards.
    backup = c.data_dir
    with closing(sqlite3.connect(backup / "state.sqlite3")) as db, db:
        db.execute("""INSERT INTO conversation_files
            (session_id,file_id,version,sha256,byte_length,content,expires_at)
            VALUES(?,?,?,?,?,?,unixepoch()-1)""",
            (sid, expired["file_id"], expired["version"], expired["sha256"], len(step), step))
    before = check_state(backup, 18)
    for case in ("bad_digest", "unknown_schema", "inbound", "late_failure"):
        bad = shutil.copytree(backup, backup.parent / case)
        with closing(sqlite3.connect(bad / "state.sqlite3")) as db, db:
            if case == "bad_digest":
                db.execute("""INSERT INTO conversation_files
                    (session_id,file_id,version,sha256,byte_length,content) VALUES(?,?,?,?,?,?)""",
                    (sid, uid(), uid(), "0" * 64, len(step), step))
            elif case == "unknown_schema":
                db.execute("CREATE INDEX unrecognized ON conversation_files(file_id)")
            elif case == "inbound":
                db.execute("CREATE VIEW receipt_ids AS SELECT file_id FROM conversation_files")
            else:
                # Budget initialization follows file DDL and copy in the same transaction.
                db.execute("""CREATE TRIGGER fail_after_copy BEFORE UPDATE ON feedback_budget_settings
                    BEGIN SELECT RAISE(ABORT,'injected test failure'); END""")
        original = check_state(bad, 18)
        if case == "bad_digest":
            refuses(binaries, bad, b"Invalid v18 conversation file receipt")
        elif case == "unknown_schema":
            refuses(binaries, bad, b"Unexpected v18 conversation file schema")
        elif case == "inbound":
            refuses(binaries, bad, b"Unexpected v18 conversation file dependency")
        else:
            refuses(binaries, bad, b"Feedback storage", "--feedback-storage-bytes", "67108864")
        assert check_state(bad, 18) == original
    c.data_dir = shutil.copytree(backup, backup.parent / "upgrade")
    http.BIN_DIR = binaries
    c.start_api()
    assert check_state(c.data_dir, 23, migrated=True) == before
    print("PASS v18 -> v23 on stopped copy, rollback on bad digest, schema drift and late failure, unchanged",
          len(before[0]), "tables and", len(before[2]), "receipts, exact Git, integrity and foreign keys")
    return backup, before


def check(c, binaries, previous, public_slide):
    request = c.request

    def create():
        return request("POST", "/v1/projects", dict(submission_id=uid(), start={"kind": "blank"}), 201)

    project = create()
    sid = project["default_session_id"]
    members = f"/v1/projects/{project['project_id']}/sessions"
    sibling = request("POST", members, {"submission_id": uid()}, 201)["session_id"]
    other = create()["default_session_id"]
    root = f"/v1/sessions/{sid}"
    messages = root + "/messages"
    attempt = c.start(request("GET", root), 0)
    preview = request("POST", f"/v1/attempts/{attempt['id']}/previews",
                      dict(c.preview_body(attempt), complete=True), 201)
    assets = preview["snapshot"]["artifacts"]

    def archive():
        return {a["name"]: request("GET", a["download_url"], raw=True) for a in assets}

    original = archive()
    annotation = c.annotate(preview)
    edge = next(r for r in preview["geometry_refs"] if r["kind"] == "edge")
    anchor = dict(kind="model", reference=dict(edge, preview_id=preview["id"]))
    frame = dict(kind="model", pose=dict(position=[0, 0, 1], target=[0, 0, 0], zoom=1),
                 glb_sha256=sha256(original["model.glb"]).hexdigest())
    ink = dict(kind="view_ink", drawing="text", text="edge", points=[[0.2, 0.2]],
               aspect=1.5, anchors=[anchor], frame=frame)
    marks = [dict(id=uid(), preview_id=preview["id"], source=source)
             for source in (dict(kind="annotation", annotation_id=annotation["id"]), ink)]
    legacy = dict(submission_id=uid(), attachments=marks, text="Keep the original reference")
    old = request("POST", messages, legacy, 201)
    ref = old["attachments"][1]["source"]["anchors"][0]["cad_reference"]
    assert ref["preview_id"] == preview["cad_identity"]["preview_id"]

    def unchanged():
        return [request("GET", root + suffix) for suffix in ("", "/previews", "/events")] + [
            request("GET", f"/v1/previews/{preview['id']}/annotations")]

    def sql(statement, parameters=()):
        with closing(sqlite3.connect(f"file:{c.data_dir}/state.sqlite3?mode=ro", uri=True)) as conn:
            return conn.execute(statement, parameters).fetchall()

    def counts():
        return [sql(f"SELECT count(*) FROM {table}")[0][0] for table in (
            "projects", "sessions", "attempts", "remote_worker_jobs", "conversation_source_inputs")]

    baseline, before = counts(), unchanged()
    initial, = sql("PRAGMA user_version")[0]
    assert initial in ((17, 18) if previous else (23,))
    assert not public_slide or initial == 18
    old_bin = http.BIN_DIR
    if initial == 17:
        c.stop(c.api)
        http.BIN_DIR = binaries
        c.start_api()
        assert sql("PRAGMA user_version") == [(23,)]
    assert request("POST", messages, legacy) == old
    print("PASS initial schema", initial, "old message replay", preview["id"])

    def exchange(method, path, data=None, headers=None, chunks=False):
        addr = urlsplit(c.url)
        conn = HTTPConnection(addr.hostname, addr.port, timeout=10)
        try:
            body = iter((data[:1024], data[1024:])) if chunks else data
            conn.request(method, path, body, headers or {}, encode_chunked=chunks)
            res = conn.getresponse()
            return res.status, res.headers, res.read()
        finally:
            conn.close()

    step = (fixture_dir("v2") / "model.step").read_bytes()
    digest = sha256(step).hexdigest()
    assert original["model.step"] != step

    def upload(fid, data=step, status=201, owner=sid, media="model/step", checksum=None, chunks=False):
        headers = {"Content-Type": media, "X-Content-SHA256": checksum or sha256(data).hexdigest()}
        result, h, raw = exchange("PUT", f"/v1/sessions/{owner}/message-files/{fid}", data, headers, chunks)
        assert result == status and h.get("Cache-Control") == "no-store", (result, raw[:250])
        return json.loads(raw)

    def cancel(fid, status=204):
        result, _, body = exchange("DELETE", root + "/message-files/" + fid)
        assert result == status, (result, body[:200])

    def message(*files):
        return dict(submission_id=uid(), text="请修改标注的模型", attachments=[], files=list(files))

    key = uid()
    assert exchange("PUT", root + "/message-files/" + key, step, {"Content-Type": "model/step"})[0] == 422
    upload(key, status=415, media="text/plain")
    upload(key, status=422, checksum="0"*64)
    upload(key, b"", 422)
    upload(key, owner=uid(), status=404)
    cap = 1024 * 1024
    for path, maximum in ((root + "/message-files/" + key, cap // 2 if initial == 18 else cap),
                          (f"/v1/projects/{project['project_id']}/step-sessions/{uid()}", 512 * 1024)):
        oversized = b"x" * (maximum + 1)
        headers = {"Content-Type": "model/step", "X-Content-SHA256": sha256(oversized).hexdigest()}
        # The fixed-length case must fail on headers alone. Sending the rejected
        # body can race server close. The chunked case must enforce while reading.
        for data, fields, chunked in ((None, {**headers, "Content-Length": str(len(oversized))}, False),
                                       (oversized, headers, True)):
            result, metadata, body = exchange("PUT", path, data, fields, chunked)
            if "/message-files/" in path:
                assert metadata.get("Cache-Control") == "no-store"
            detail = json.loads(body)["error"]
            assert result == 413 and detail["code"] == "step_too_large"
            assert detail["message"] == ("STEP exceeds 1 MiB" if maximum == cap else "STEP exceeds 512 KiB")
    assert sql("SELECT count(*) FROM conversation_files") == [(0,)]
    saved = upload(key, chunks=True)
    assert saved["session_id"] == sid and saved["file_id"] == key and saved["sha256"] == digest
    assert saved["byte_length"] == len(step) and saved["version"]
    assert upload(key, status=200) == saved
    upload(key, original["model.step"], 409)
    assert sql("SELECT count(*),sum(length(content)) FROM conversation_files") == [(1, len(step))]
    assert request("GET", messages) == [old] and unchanged() == before and counts() == baseline
    print("PASS bounded upload, replay, failed replacement preserves draft", len(step), digest)

    # An upload can finish after cancellation, but must never restore that selection.
    late = uid()
    cancel(late)
    upload(late, status=410)
    discarded = upload(uid())
    cancel(discarded["file_id"])
    cancel(discarded["file_id"])
    upload(discarded["file_id"], status=410)
    c.reject("POST", messages, message(discarded), "invalid_reference", 422)
    unchecked = upload(uid(), original["model.step"])
    text = dict(message(), text="No files selected")
    plain = request("POST", messages, text, 201)
    assert "files" not in plain
    c.reject("POST", messages, dict(text, files=[unchecked]), "submission_conflict")
    for owner in (sibling, other):
        path = f"/v1/sessions/{owner}/messages"
        c.reject("POST", path, message(saved), "invalid_reference", 422)
        c.reject("POST", path, message(dict(saved, session_id=owner)), "invalid_reference", 422)
        assert request("GET", path) == []
    for change in (dict(version=uid()), dict(sha256="0"*64), dict(byte_length=1),
                   dict(session_id=sibling), dict(media_type="text/plain"), dict(file_id=uid())):
        c.reject("POST", messages, message(dict(saved, **change)), "invalid_reference", 422)
    for extra in (dict(path="/tmp/example.step"), dict(url="https://example.invalid")):
        c.reject("POST", messages, message(dict(saved, **extra)), "bad_input", 422)
    c.reject("POST", messages, message(saved, unchecked), "bad_input", 422)
    c.reject("POST", messages, dict(message(saved), source_context={"expected_input_revision": 1}),
             "bad_input", 422)
    assert request("GET", messages) == [old, plain]
    print("PASS cancel before/after PUT, unchecked, foreign session/project, stale receipt and dispatch refusal")

    payload = dict(message(saved), attachments=marks)

    def send(_):
        status, _, body = exchange("POST", messages, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        return status, json.loads(body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(send, range(2))
    assert sorted([first[0], second[0]]) == [200, 201] and first[1] == second[1], (first, second)
    receipt = first[1]
    assert receipt["files"] == [saved] and receipt["attachments"] == old["attachments"]
    assert "source_dispatch" not in receipt
    c.reject("POST", messages, message(saved), "invalid_reference", 422)
    c.reject("POST", messages, dict(payload, files=[]), "submission_conflict")
    cancel(key, 409)
    assert upload(key, status=200) == saved
    assert sql("SELECT count(*),sum(length(content)) FROM conversation_files WHERE submission_id IS NOT NULL") == [(1, len(step))]
    assert sql("SELECT file_id FROM conversation_files WHERE submission_id IS NULL AND content IS NOT NULL") == [(unchecked["file_id"],)]
    print("PASS concurrent send 201/200, one bound BLOB, preserved cad_reference and one message", receipt["id"])

    # Reuse a client UUID in a different session, with identical bytes. It must get a distinct version.
    separate = upload(key, owner=sibling)
    assert separate["version"] != saved["version"]
    blank = f"/v1/sessions/{sibling}/messages"
    c.reject("POST", blank, message(dict(saved, session_id=sibling)), "invalid_reference", 422)
    pending = dict(message(separate), text="")
    if initial == 18:
        # Pending in another session, distinct from the unchecked selection.
        selected = upload(uid(), owner=other)
    # Simulate a client that loses the reply after committing a file-only message.
    assert exchange("POST", blank, json.dumps(pending).encode(), {"Content-Type": "application/json"})[0] == 201
    c.stop(c.api)
    if initial == 18:
        expired = dict(saved, file_id=uid(), version=uid())
        backup, prior = upgrade_copy(c, binaries, sid, expired, step)
        c.reject("POST", messages, message(expired), "invalid_reference", 422)
        upload(expired["file_id"], status=410)
        upload(late, status=410)
        upload(discarded["file_id"], status=410)
        cancel(key, 409)
        assert upload(key, status=200) == saved
        assert upload(unchecked["file_id"], original["model.step"], 200) == unchecked
        prior_selection = dict(message(selected), text="")
        target = f"/v1/sessions/{other}/messages"
        accepted = request("POST", target, prior_selection, 201)
        assert accepted["files"] == [selected] and accepted["session_id"] == other
    else:
        c.start_api()
    recovered = request("POST", blank, pending)
    assert recovered["files"] == [separate] and request("GET", blank) == [recovered]
    assert request("GET", f"/v1/sessions/{sibling}/previews") == []
    assert request("POST", messages, payload) == receipt
    assert request("GET", messages) == [old, plain, receipt]
    assert request("GET", messages + f"?after={plain['id']}") == [receipt]
    path = messages + f"/{receipt['id']}/files/{key}"
    status, headers, raw = exchange("GET", path)
    assert status == 200 and raw == step and headers["Content-Type"] == "application/octet-stream"
    assert headers["Cache-Control"] == "no-store" and headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Content-Disposition"] == "attachment"
    for wrong in (path.replace(sid, sibling), path.replace(sid, other),
                  messages + f"/{old['id']}/files/{key}", path.replace(key, unchecked["file_id"])):
        request("GET", wrong, expected=404)
    # The unchecked item still occupies one slot. A full draft never evicts it.
    extras = [upload(uid()) for _ in range(15)]
    assert upload(uid(), status=409)["error"]["code"] == "draft_files_full"
    assert upload(unchecked["file_id"], original["model.step"], 200) == unchecked
    for item in extras:
        cancel(item["file_id"])
    print("PASS 16 pending per session, replay at capacity, no eviction")

    # Opaque bytes, including the exact upper bound. Compete for the last MiB.
    cancel(unchecked["file_id"])
    block = b"x" * cap
    saved_blocks = [upload(uid(), block, chunks=i == 0) for i in range(7)]
    ready = Barrier(2)

    def competing(index):
        data = bytes([index]) * cap
        ready.wait(timeout=5)
        return exchange("PUT", root + "/message-files/" + uid(), data,
                        {"Content-Type": "model/step", "X-Content-SHA256": sha256(data).hexdigest()})

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(pool.map(competing, [1, 2]), key=lambda item: item[0])
    assert [r[0] for r in outcomes] == [201, 409]
    assert json.loads(outcomes[1][2])["error"]["code"] == "draft_files_full"
    winner = json.loads(outcomes[0][2])

    def capacity():
        return sql("""SELECT count(*), sum(length(content)) FROM conversation_files
                      WHERE session_id=? AND submission_id IS NULL AND content IS NOT NULL""", (sid,))[0]

    assert capacity() == (8, 8 * cap)
    assert upload(uid(), b"x", 409)["error"]["code"] == "draft_files_full"
    assert capacity() == (8, 8 * cap)
    full = saved_blocks.pop()
    assert upload(full["file_id"], block, 200) == full
    upload(uid(), block, owner=other)
    cancel(winner["file_id"])
    assert capacity() == (7, 7 * cap)
    # Seed an already expired version in the disposable store without changing its clock or guards.
    stale = dict(full, file_id=uid(), version=uid())
    with closing(sqlite3.connect(c.data_dir / "state.sqlite3")) as db, db:
        db.execute("""INSERT INTO conversation_files
                      (session_id,file_id,version,sha256,byte_length,content,expires_at)
                      VALUES(?,?,?,?,?,?,unixepoch()-1)""",
                   (sid, stale["file_id"], stale["version"], full["sha256"], cap, block))
    assert capacity() == (8, 8 * cap)
    c.reject("POST", messages, message(stale), "invalid_reference", 422)
    replacement = upload(uid(), block)
    assert capacity() == (8, 8 * cap)
    upload(stale["file_id"], block, 410)
    attachment_only = dict(message(full), text="")
    bound = request("POST", messages, attachment_only, 201)
    assert capacity() == (7, 7 * cap)
    next_file = upload(uid(), block)
    assert capacity() == (8, 8 * cap)
    c.stop(c.api)
    c.start_api()
    assert request("POST", messages, attachment_only) == bound
    assert upload(full["file_id"], block, 200) == full
    assert request("GET", messages + f"/{bound['id']}/files/{full['file_id']}", raw=True) == block
    assert request("GET", path, raw=True) == step
    assert request("GET", messages) == [old, plain, receipt, bound]
    assert capacity() == (8, 8 * cap)
    for item in saved_blocks + [replacement, next_file]:
        cancel(item["file_id"])
    print("PASS per-session 8 MiB, competing writes 201/409, replay, isolation, expiry, cancel, consume, restart")

    # One receipt cannot be both sent and canceled, regardless of the winning transaction.
    raced = upload(uid())
    command = message(raced)
    with ThreadPoolExecutor(max_workers=2) as pool:
        sending = pool.submit(exchange, "POST", messages, json.dumps(command).encode(),
                              {"Content-Type": "application/json"})
        removing = pool.submit(exchange, "DELETE", root + "/message-files/" + raced["file_id"])
        sent, removed = sending.result()[0], removing.result()[0]
    assert (sent, removed) in ((201, 409), (422, 204)), (sent, removed)
    request("POST", messages, command, 200 if sent == 201 else 422)
    assert len(request("GET", messages)) == 4 + (sent == 201)
    print("PASS atomic send/cancel race", sent, removed)
    assert archive() == original and unchanged() == before and counts() == baseline
    check_state(c.data_dir, 23)
    if initial == 18:
        data = public_slide or b"opaque" * 90000
        new = upload(uid(), data)
        new_payload = dict(message(new), text="")
        new_record = request("POST", messages, new_payload, 201)
        new_path = messages + f"/{new_record['id']}/files/{new['file_id']}"
        history = request("GET", messages)
        assert history[:3] == [old, plain, receipt] and history[-1] == new_record
        c.stop(c.api)
        stable = check_state(c.data_dir, 23)
        refuses(old_bin, c.data_dir, b"Unsupported database schema")
        c.start_api()
        assert check_state(c.data_dir, 23) == stable
        assert request("POST", target, prior_selection) == accepted
        assert request("POST", messages, new_payload) == new_record
        assert request("POST", messages, payload) == receipt
        assert request("GET", messages) == history
        assert request("GET", path, raw=True) == step
        assert request("GET", new_path, raw=True) == data
        assert archive() == original and unchanged() == before and counts() == baseline
        print("PASS", "pinned STEP" if public_slide else "synthetic", len(data), new["sha256"],
              "v22 restart and exact downloads, v18 refused new schema")
        c.stop(c.api)
        c.data_dir = backup
        http.BIN_DIR = old_bin
        assert check_state(backup, 18) == prior
        c.start_api()
        assert request("GET", messages) == [old, plain, receipt]
        assert request("GET", target) == []
        assert upload(selected["file_id"], owner=other, status=200) == selected
        assert request("POST", messages, payload) == receipt
        assert request("GET", path, raw=True) == step
        assert archive() == original and unchanged() == before and check_state(backup, 18) == prior
        print("PASS untouched backup reopened by v18 with matching messages, download and Git")

    print("PASS restart, uncertain retry, scope, empty session, all", len(original),
          "archived assets unchanged, no new job/session, GLB", sha256(original["model.glb"]).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http.BIN_DIR)
    parser.add_argument("--previous-bin-dir", type=Path)
    parser.add_argument("--public-slide", type=Path, help="Pinned FreeCAD-library MGN7 block for v18 upgrade")
    args = parser.parse_args()
    slide = None
    if args.public_slide:
        assert args.previous_bin_dir and args.public_slide.stat().st_size == 524445
        slide = args.public_slide.read_bytes()
        assert sha256(slide).hexdigest() == "6f23dfc9c79141debbe9cd0bf540bc7e7e8cae0240dc65c9c467e1d4fa8d9c52"
    http.BIN_DIR = (args.previous_bin_dir or args.bin_dir).resolve()
    client = http.HttpContract(methodName="runTest")
    client.api_args = ("--single-worker", "--web-dir", str(http.ROOT / "web/dist"), "--cad-python", sys.executable)
    try:
        client.setUp()
        check(client, args.bin_dir.resolve(), bool(args.previous_bin_dir), slide)
    finally:
        client.doCleanups()

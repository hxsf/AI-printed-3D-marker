"""Native child registration, private selection and cold retrieval.

Real marker-api, SQLite, BREP projection and synthetic FreeCAD documents.
Only a controlled anonymous socket and loopback HTTPS responder. No external
provider, production host, uploaded scripts or opening arbitrary documents.
"""
import argparse
from base64 import b64decode, b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import selected_import_api as fixture


def observe_cad(f, base):
    # The process also performs a startup import. Count only real CAD queries.
    observer = base / "observed-python"
    f.queries = base / "queries"
    f.queries.touch()
    observer.write_text(f"""#!{sys.executable}
import os, sys
if 'cad_samples.review' in sys.argv:
    with open({str(f.queries)!r}, 'ab') as events:
        events.write(b'1')
os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
""")
    observer.chmod(0o700)
    assert f.c.api_args[-2] == "--cad-python"
    f.c.api_args = (*f.c.api_args[:-1], str(observer))


def digest(data):
    return sha256(data).hexdigest()


def request(f, path, body, expected, *, token=None, extra=(), raw=None, child=None):
    # Deliberately do not follow redirects or accept attachments on errors.
    conn = HTTPConnection("127.0.0.1", urlsplit(f.c.url).port, timeout=30)
    data = json.dumps(body).encode() if raw is None else raw
    with closing(conn):
        conn.putrequest("POST", path)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(data)))
        if token != "":
            conn.putheader("X-Workbench-Access", f.token if token is None else token)
        for key, value in extra:
            conn.putheader(key, value)
        conn.endheaders(data)
        with conn.getresponse() as r:
            payload = r.read()
            assert r.status in expected, (path, r.status, expected, r.getheader("Content-Type"))
            assert not r.getheader("Location") and r.getheader("Cache-Control") == "no-store"
            if r.status == 200 and child is not None:
                assert r.getheader("Content-Type") == "application/octet-stream"
                assert r.getheader("X-Content-Type-Options") == "nosniff"
                assert r.getheader("ETag") == '"' + digest(payload) + '"'
                assert r.getheader("Content-Disposition") == f'attachment; filename="candidate-{child.rid}.FCStd"'
                assert payload == child.content
                return payload
            assert not r.getheader("Content-Disposition") and not r.getheader("ETag")
            assert r.getheader("Content-Type") == "application/json"
            value = json.loads(payload)
            if r.status >= 400:
                assert value["error"]["code"]
            return r.status, value


def no_files(f, rid):
    with closing(sqlite3.connect(f.c.data_dir / "state.sqlite3")) as db:
        for table in ("pcb_trial_artifacts", "pcb_trial_native_files", "pcb_trial_confirmations"):
            assert db.execute(f"SELECT count(*) FROM {table} WHERE request_id=?", (rid,)).fetchone() == (0,)


def damage(packet, fault, replacement):
    native = packet["native"]
    if fault == "null":
        packet["native"] = None
    elif fault == "partial":
        del native["manifest_base64"]
    elif fault == "root":
        native["fcstd_base64"] = b64encode(replacement).decode()
    elif fault == "sibling":
        native["manifest_base64"] = b64encode(replacement.manifest).decode()
        native["fcstd_base64"] = b64encode(replacement.content).decode()
    else:
        result = packet["result"]
        manifest = json.loads(b64decode(native["manifest_base64"]))
        if fault == "wrong_parent":
            manifest["base_preview_id"] = result["candidate_id"]
        elif fault == "inventory":
            manifest["artifacts"]["readback.json"]["bytes"] += 1
        elif fault == "binding":
            key = "provenance.json"
            proof = json.loads(b64decode(packet["files"][key]))
            del proof["mark"]["inspection"]["binding"]
            changed = json.dumps(proof).encode()
            packet["files"][key] = b64encode(changed).decode()
            result["artifacts"][key] = manifest["artifacts"][key] = dict(bytes=len(changed), sha256=digest(changed))
        else:
            raise AssertionError(fault)
        changed = json.dumps(manifest).encode()
        result["version"]["manifest_sha256"] = digest(changed)
        native["manifest_base64"] = b64encode(changed).decode()


def edit(f, pool, sock, calls, *, fault=None, replacement=None):
    values, step, v0, v1 = f.case
    _, _, _, x, y, dx, dy, depth = values
    path = f.path + "/messages"
    n = len(calls)
    count = f.queries.stat().st_size
    pick = fixture.annotation(f, f.face, [x+dx/2, y+dy/2, -depth+.01])
    prompt = fixture.message(f, "想把选中的凹槽做得更深些", pick)
    status, asked = fixture.post(f.c, path, prompt, f.headers)
    assert status == 201, status
    qid = asked["pcb_trial"]["request_id"]
    assert fixture.state(f, qid)["missing"] == ["operand_mm"]
    answer = fixture.message(f, f"{step:g} 毫米", reply=qid)
    replies = sorted(pool.map(lambda _: fixture.post(f.c, path, answer, f.headers), range(2)), key=lambda x: x[0])
    assert [status for status, _ in replies] == [200, 201] and replies[0][1] == replies[1][1]
    saved = replies[0][1]
    rid = saved["pcb_trial"]["request_id"]
    job, wire = fixture.receive(sock)
    assert job["request_id"] == rid and job["inspection"]["binding"] == f.binding
    assert job["inspection"]["cad_reference"] == f.face and job["expected_old_mm"] == depth
    assert job["decision"]["operand_mm"] == step and "origin" not in job
    packet = fixture.package(f, job, f.version)
    snapshot = f.base_dir / "child/snapshot"
    manifest = (snapshot / "manifest.json").read_bytes()
    content = (snapshot / "model.FCStd").read_bytes()
    assert digest(content) not in (f.root_hash, f.binding["input_sha256"])
    packet["native"] = dict(schema="rect-pocket-native/v1", manifest_base64=b64encode(manifest).decode(),
                            fcstd_base64=b64encode(content).decode())
    if fault == "rollback":
        # Force a failure *after* the four inserts with an otherwise valid
        # packet. Only this disposable API instance ever sees the trigger.
        with closing(sqlite3.connect(f.c.data_dir / "state.sqlite3")) as db, db:
            db.execute("""CREATE TRIGGER test_native_abort BEFORE INSERT ON pcb_trial_native_files
                       WHEN (SELECT COUNT(*) FROM pcb_trial_artifacts WHERE request_id=NEW.request_id)=4
                       BEGIN SELECT RAISE(ABORT,'Simulated native archive failure'); END""")
    elif fault:
        damage(packet, fault, replacement)
    fixture.reply(sock, wire, packet)
    view = fixture.state(f, rid)
    if fault == "rollback":
        with closing(sqlite3.connect(f.c.data_dir / "state.sqlite3")) as db, db:
            db.execute("DROP TRIGGER test_native_abort")
    assert fixture.post(f.c, path, answer, f.headers) == (200, saved)
    assert calls[n:] == [("/a/v1/responses", "first"), ("/a/v1/responses", "answer")]
    fixture.quiet(sock)
    assert f.queries.stat().st_size == count+2
    if fault:
        assert view["status"] == "rejected" and view["reason"] == "verification_failed", (fault, view["status"])
        no_files(f, rid)
        print(f"{fault}: rejected, zero partial registrations", flush=True)
        return
    assert view["status"] == "preview_only" and view["confirmation_required"], view.get("reason")
    item = view["candidate"]
    assert item["request_id"] == rid and item["manifest_sha256"] == digest(manifest)
    assert item["native_file"] == dict(name="model.FCStd", media_type="application/octet-stream",
                                       byte_length=len(content), sha256=digest(content))
    assert item["before_mm"] == depth and item["after_mm"] == depth + step
    assert abs(item["removed_mm3"] - (v0-v1)) <= 1e-4
    assert len(item["artifacts"]) == 4 and item["identity"]["version"] == "rect-pocket-v2"
    assert item["parent"]["manifest_sha256"] == view["manifest_sha256"] != digest(manifest)
    for forbidden in ("manifest_base64", "fcstd_base64", "model.py", str(f.base_dir), f.token, "fixture-only"):
        assert forbidden not in json.dumps(view)
    trial = f.path+"/pcb-trials/"+rid
    f.c.reject("GET", trial+"/artifacts/model.FCStd", None, "not_found", 404)
    confirm = dict(project_id=f.project, manifest_sha256=digest(manifest), candidate_id=item["candidate_id"],
                   submission_id=str(uuid4()))
    download = dict(project_id=f.project, candidate_id=item["candidate_id"], manifest_sha256=digest(manifest),
                    native_sha256=digest(content), confirmation_id=confirm["submission_id"])
    request(f, trial+"/native-download", download, [409])
    print(f"{rid} {depth:g}->{depth+step:g} mm {len(content)}B sha256={digest(content)}", flush=True)
    return SimpleNamespace(rid=rid, item=item, confirm=confirm, download=download, path=trial, content=content,
                           manifest=manifest, root_manifest=view["manifest_sha256"], answer=answer)


def confirm(f, child, pool):
    path = child.path + "/confirm"
    request(f, path, {**child.confirm, "manifest_sha256": child.root_manifest}, [409])
    replies = list(pool.map(lambda _: request(f, path, child.confirm, [200, 201]), range(2)))
    assert sorted(code for code, _ in replies) == [200, 201] and replies[0][1] == replies[1][1]
    receipt = replies[0][1]
    key = receipt["confirmation_id"]
    assert str(UUID(key)) == key != child.confirm["submission_id"]
    assert receipt == dict(**child.confirm, confirmation_id=key, request_id=child.rid, session_id=f.sid,
                           status="confirmed", write_supported=False)
    child.receipt = receipt
    child.download["confirmation_id"] = key
    request(f, path, {**child.confirm, "submission_id": str(uuid4())}, [409])


def verify(f, child):
    view = fixture.state(f, child.rid)
    assert view["candidate"] == child.item and not view["confirmation_required"] and view["confirmation"] == child.receipt
    assert request(f, child.path+"/confirm", child.confirm, [200]) == (200, child.receipt)
    for item in child.item["artifacts"]:
        content = f.c.request("GET", item["download_url"], raw=True)
        assert digest(content) == item["sha256"] and len(content) == item["byte_length"]
    for headers in [(), (("Origin", f.c.url), ("Sec-Fetch-Site", "same-origin"))]:
        request(f, child.path+"/native-download", child.download, [200], child=child, extra=headers)


def denied(f, child):
    for suffix, data in [("/confirm", child.confirm), ("/native-download", child.download)]:
        path = child.path + suffix
        for bad in ("", "bad-workbench-access"):
            request(f, path, data, [403], token=bad)
        for key, value in [("Origin", "https://invalid.example"), ("Sec-Fetch-Site", "cross-site"),
                           ("X-Workbench-Access", f.token)]:
            request(f, path, data, [403], extra=[(key, value)])
        request(f, f.sibling+"/pcb-trials/"+child.rid+suffix, data, [404])


def conflicts(f, child, other):
    path = child.path+"/native-download"
    body = child.download
    for key in ("candidate_id", "manifest_sha256", "native_sha256", "confirmation_id"):
        assert body[key] != other.download[key]
        request(f, path, {**body, key: other.download[key]}, [409])
    request(f, path, other.download, [409])
    request(f, path, dict(body, project_id=str(uuid4())), [409])
    request(f, path, dict(body, manifest_sha256=child.root_manifest), [409])
    request(f, path, dict(body, native_sha256=f.root_hash), [409])
    request(f, path, dict(body, native_sha256=f.binding["input_sha256"]), [409])
    request(f, path, dict(body, confirmation_id=child.confirm["submission_id"]), [409])
    request(f, f.path+"/pcb-trials/"+str(uuid4())+"/native-download", body, [404])
    request(f, path, dict(body, name="model.FCStd"), [422])
    request(f, path+"?name=model.FCStd", body, [422])
    request(f, path, body, [422], extra=[("Content-Type", "application/json")])
    f.c.reject("GET", path, None, "method_not_allowed", 405)
    request(f, path, {k: v for k, v in body.items() if k != "confirmation_id"}, [422])
    request(f, path, list(body.values()), [422])
    duplicate = b'{"project_id":"x",' + json.dumps(body).encode()[1:]
    request(f, path, None, [422], raw=duplicate)
    request(f, path, None, [413], raw=json.dumps(body).encode().ljust(2049))
    request(f, path, None, [200], raw=json.dumps(body).encode().ljust(2048), child=child)
    request(f, other.path+"/confirm", dict(other.confirm, submission_id=child.confirm["submission_id"]), [409])


@contextmanager
def history(f, *, plain=False, sid=None, without=None):
    count = f.queries.stat().st_size
    env = dict(MARKER_PCB_TRIAL_PROJECT_ID=f.project, MARKER_PCB_TRIAL_TRANSPORT="history-v1")
    if not plain:
        env.update(MARKER_SELECTED_AGENT_MODE=fixture.MODE, MARKER_SELECTED_AGENT_SESSION_ID=sid or f.sid,
                   MARKER_SELECTED_IMPORT=fixture.KIND, MARKER_PROVIDER_ACCESS_FILE=str(f.access))
    if without:
        del env[without]
    with patch.dict(os.environ, env):
        f.c.start_api()
    try:
        yield f.c.request("GET", f.path)
    finally:
        f.c.stop(f.c.api)
    assert f.queries.stat().st_size == count


def check_database(f, children, confirmed):
    with closing(sqlite3.connect(f.c.data_dir / "state.sqlite3")) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT COUNT(*) FROM pcb_trial_confirmations").fetchone() == (confirmed,)
        assert db.execute("SELECT COUNT(*) FROM pcb_trial_native_files").fetchone() == (len(children),)
        assert db.execute("SELECT COUNT(*) FROM pcb_trial_artifacts").fetchone() == (4*len(children),)
        for child in children:
            stored = db.execute("""SELECT candidate_id,manifest_sha256,manifest,sha256,content
                    FROM pcb_trial_native_files WHERE request_id=?""", (child.rid,)).fetchone()
            assert stored == (child.item["candidate_id"], digest(child.manifest), child.manifest,
                              digest(child.content), child.content)
            for sql in ["UPDATE pcb_trial_native_files SET content=content WHERE request_id=?",
                        "DELETE FROM pcb_trial_native_files WHERE request_id=?",
                        "INSERT OR REPLACE INTO pcb_trial_native_files SELECT * FROM pcb_trial_native_files WHERE request_id=?"]:
                try:
                    db.execute(sql, (child.rid,))
                except sqlite3.IntegrityError:
                    db.rollback()
                else:
                    raise AssertionError("Native registration is mutable")
        for line, in db.execute("SELECT result FROM pcb_trials WHERE result IS NOT NULL"):
            assert all(k not in line for k in ["manifest_base64", "fcstd_base64", "model.py", f.token, "fixture-only"])
    assert fixture.counts(f.c) == dict(attempts=1, previews=1, remote_worker_jobs=0,
                                       model_approvals=0, print_queue=0, slice_jobs=0)


def broken_copies(f, first, second):
    saved = f.c.data_dir
    for fault in ("bytes", "manifest", "missing", "review", "answer", "receipt", "parent", "root_revision"):
        # Only disposable, stopped copies. Simulate disk damage with the
        # normal immutability triggers disabled for that individual write.
        f.c.data_dir = shutil.copytree(saved, saved.parent/("broken-"+fault))
        with closing(sqlite3.connect(f.c.data_dir / "state.sqlite3")) as db, db:
            if fault == "root_revision":
                db.execute("UPDATE sessions SET input_revision=input_revision+1 WHERE id=?", (f.sid,))
            elif fault == "parent":
                db.execute("DROP TRIGGER immutable_artifact_update")
                db.execute("UPDATE snapshot_artifacts SET content=zeroblob(length(content)) "
                           "WHERE preview_id=? AND name='model.FCStd'", (f.base["id"],))
            elif fault == "answer":
                db.execute("DROP TRIGGER freeze_pcb_message")
                db.execute("UPDATE conversation_messages SET text='3 毫米' WHERE id="
                           "(SELECT message_id FROM pcb_trials WHERE request_id=?)", (first.rid,))
            elif fault == "receipt":
                db.execute("DROP TRIGGER freeze_pcb_confirmation")
                db.execute("UPDATE pcb_trial_confirmations SET receipt=json_set(receipt,'$.candidate_id',?) "
                           "WHERE request_id=?", (second.item["candidate_id"], first.rid))
            elif fault == "review":
                db.execute("DROP TRIGGER freeze_pcb_artifact")
                db.execute("UPDATE pcb_trial_artifacts SET content=zeroblob(length(content)) "
                           "WHERE request_id=? AND name='geometry-index.json'", (first.rid,))
            elif fault == "missing":
                db.execute("DROP TRIGGER keep_pcb_native")
                db.execute("DELETE FROM pcb_trial_native_files WHERE request_id=?", (first.rid,))
            else:
                db.execute("DROP TRIGGER freeze_pcb_native")
                column = "content" if fault == "bytes" else "manifest"
                db.execute(f"UPDATE pcb_trial_native_files SET {column}=zeroblob(length({column})) WHERE request_id=?",
                           (first.rid,))
        with history(f) as info:
            if fault == "root_revision":
                assert "selected_native_available" not in info
            else:
                if fault == "parent":
                    assert "selected_native_available" not in info
                else:
                    verify(f, second)
                view = fixture.state(f, first.rid)
                assert "native_file" not in view["candidate"] and "confirmation" not in view
            request(f, first.path+"/confirm", first.confirm, [409])
            request(f, first.path+"/native-download", first.download, [409])
        f.c.data_dir = saved
        print(f"cold {fault}: confirmation replay and download both rejected", flush=True)


def cold(f, first, second, original):
    # No socket or producer directory survives. Use a new local secret,
    # no provider settings and only a copy of the isolated API data.
    original_data = f.c.data_dir
    f.c.data_dir = shutil.copytree(original_data, original_data.parent/"cold")
    old = f.token
    f.token = secrets.token_hex(24)
    f.access = original_data.parent/"cold-access"
    f.access.write_text(f.token)
    f.access.chmod(0o600)
    for override in [dict(plain=True), dict(sid=f.sibling.rsplit("/", 1)[1]),
                     dict(without="MARKER_SELECTED_IMPORT"), dict(without="MARKER_PROVIDER_ACCESS_FILE")]:
        with history(f, **override) as info:
            assert info["pcb_trial_history_available"] and not info.get("selected_native_available")
            for row in first.item["artifacts"]:
                assert digest(f.c.request("GET", row["download_url"], raw=True)) == row["sha256"]
            request(f, first.path+"/confirm", first.confirm, [404])
            request(f, first.path+"/native-download", first.download, [404])
    with history(f) as info:
        assert info["selected_native_available"] and info["pcb_trial_history_available"]
        assert info["selected_root"] == original["selected_root"] and info["current_preview_id"] == f.base["id"]
        for field in ("selected_import_available", "pcb_trial_available", "selected_agent_mode"):
            assert field not in info
        assert not f.c.request("GET", f.sibling).get("selected_native_available")
        assert fixture.post(f.c, "/v1/provider", dict(action="read"), {"X-Workbench-Access": f.token}) == (
            200, dict(configured=False, selected_only=True))
        request(f, first.path+"/native-download", first.download, [403], token=old)
        denied(f, first)
        for child in (second, first):
            verify(f, child)
        conflicts(f, first, second)
        assert f.c.request("GET", f.path+"/previews") == [f.base]
        check_database(f, [first, second], 2)
        print("cold history: fresh access, no model settings, exact receipts and both files verified", flush=True)
    broken_copies(f, first, second)


def run(args):
    with TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=4) as pool:
        base = Path(tmp)
        with fixture.workspace(args, base, fixture.ALPHA) as f:
            observe_cad(f, base)
            with TemporaryDirectory(dir=base) as producer_dir:
                work = f.base_dir = Path(producer_dir)
                upload = fixture.generate(work, f.case)
                with fixture.loopback(work, lambda data, *_: fixture.response(f, data)) as transport:
                    endpoint, calls, *_ = transport
                    with fixture.producer(f, endpoint) as sock:
                        assert not f.c.request("GET", f.path).get("selected_native_available")
                        _, original = fixture.accepted(f, sock, pool, upload)
                        assert f.c.request("GET", f.path)["selected_native_available"]
                        assert not f.c.request("GET", f.sibling).get("selected_native_available")
                        first = edit(f, pool, sock, calls)
                        denied(f, first)
                        check_database(f, [first], 0)
                        confirm(f, first, pool)
                        verify(f, first)
                        # A second same-named sibling on exactly the same frozen
                        # root and face. A separate synthetic fixture supplies its bytes.
                        f.case = (fixture.ALPHA[0], 2.5, 46400, 45400)
                        f.base_dir = work/"second"
                        f.base_dir.mkdir()
                        fixture.generate(f.base_dir, f.case)
                        second = edit(f, pool, sock, calls)
                        check_database(f, [first, second], 1)
                        verify(f, first)
                        request(f, second.path+"/native-download",
                                dict(second.download, confirmation_id=first.receipt["confirmation_id"]), [409])
                        root = (work/"root/snapshot/model.FCStd").read_bytes()
                        faults = ("binding", "inventory", "wrong_parent", "root", "sibling", "null", "partial", "rollback")
                        for fault in faults:
                            f.base_dir = work/("bad-"+fault)
                            f.base_dir.mkdir()
                            fixture.generate(f.base_dir, f.case)
                            edit(f, pool, sock, calls, fault=fault, replacement=root if fault == "root" else first)
                        count = len(calls)
                        continuation = fixture.message(f, "从这个候选再加深 0.5 毫米")
                        continuation["pcb_trial"]["origin"] = dict(kind="candidate", request_id=first.rid,
                            candidate_id=first.item["candidate_id"], manifest_sha256=digest(first.manifest))
                        assert fixture.post(f.c, f.path+"/messages", continuation, f.headers)[0] == 409
                        assert fixture.post(f.c, "/v1/provider", dict(action="clear"), {"X-Workbench-Access": f.token}) == (
                            200, dict(configured=False, selected_only=True))
                        confirm(f, second, pool)
                        verify(f, second)
                        verify(f, first)
                        denied(f, first)
                        conflicts(f, first, second)
                        assert f.c.request("GET", f.path+"/previews") == [f.base]
                        assert root == (work/"root/snapshot/model.FCStd").read_bytes()
                        assert upload == (work/"same.FCStd").read_bytes()
                        check_database(f, [first, second], 2)
                        edits = 2 + len(faults)
                        assert len(calls) == count == f.queries.stat().st_size == 2*edits
                        fixture.quiet(sock)
                        print(f"2 siblings, 7 bad replies, 1 SQL rollback, {count} loopback proposals,"
                              f" {count} CAD queries, {edits} edit requests, zero extra dispatch on confirm/download",
                              flush=True)
            assert not work.exists()
            cold(f, first, second, original)


def first_cold_confirmation(args):
    # A different root, size, floor, step and upload with the very same filename.
    with TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=4) as pool:
        base = Path(tmp)
        with fixture.workspace(args, base, fixture.BETA) as f:
            observe_cad(f, base)
            with TemporaryDirectory(dir=base) as producer_dir:
                work = f.base_dir = Path(producer_dir)
                upload = fixture.generate(work, f.case)
                with fixture.loopback(work, lambda data, *_: fixture.response(f, data)) as transport:
                    endpoint, calls, *_ = transport
                    with fixture.producer(f, endpoint) as sock:
                        fixture.accepted(f, sock, pool, upload)
                        child = edit(f, pool, sock, calls)
                        assert len(calls) == f.queries.stat().st_size == 2
                        check_database(f, [child], 0)
                        fixture.quiet(sock)
            assert not work.exists()
            with history(f) as info:
                assert info["selected_native_available"] and not info.get("pcb_trial_available")
                denied(f, child)
                request(f, child.path+"/native-download", child.download, [409])
                confirm(f, child, pool)
                verify(f, child)
                check_database(f, [child], 1)
                print("Beta: first selection without the producer, 2 HTTPS proposals, 2 CAD queries, 1 edit", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    allow = ("PATH", "HOME", "TMPDIR", "LANG", "XDG_CACHE_HOME", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS")
    with patch.dict(os.environ, {k: os.environ[k] for k in allow if k in os.environ}, clear=True):
        run(args)
        first_cold_confirmation(args)


if __name__ == "__main__":
    main()

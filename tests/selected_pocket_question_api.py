"""Selected pocket H -> Q. Real API, SQLite, TLS and archived BREP projections.

The HTTPS responder and the socket host are controlled fixtures. Geometry is
generated independently from trusted dimensions, never by opening an upload.
Optionally supply a 15bb106 --legacy-bin-dir to create the old database.
"""
import argparse
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import selected_continuation_api as ct
import selected_import_api as fx
import selected_native_api as native
from selected_native_api import digest


SIDE = (fx.ALPHA[0], 1.5, 46400, 45800)
DIRECT = ct.decide
ASK = ("/a/v1/responses", "first")
ANSWER = ("/a/v1/responses", "answer")
# Exact 15bb106 guard for single-binary CI, installed on a stopped disposable copy.
LEGACY = """CREATE TRIGGER IF NOT EXISTS register_rect_pocket_parent BEFORE INSERT ON rect_pocket_parents
WHEN EXISTS(SELECT 1 FROM rect_pocket_parents
            WHERE request_id IN (NEW.request_id, NEW.parent_request_id))
 OR NOT EXISTS(
    SELECT 1 FROM pcb_trials q JOIN rect_pocket_lineage e ON e.request_id=q.request_id
    JOIN pcb_trials p ON p.request_id=NEW.parent_request_id
    JOIN rect_pocket_lineage a ON a.request_id=p.request_id
    JOIN pcb_trial_native_files n ON n.request_id=p.request_id
    JOIN pcb_trial_confirmations c ON c.request_id=p.request_id
    WHERE q.request_id=NEW.request_id AND q.status='queued' AND q.reply_to IS NULL
      AND p.status='preview_only' AND p.message_id<q.message_id
      AND p.project_id=q.project_id AND p.session_id=q.session_id AND p.inspection=q.inspection
      AND a.root_id=e.root_id AND a.root_manifest_sha256=e.root_manifest_sha256
      AND a.after100=e.before100 AND e.after100 IS NOT NULL
      AND n.candidate_id=NEW.parent_id AND n.manifest_sha256=NEW.parent_manifest_sha256
      AND n.sha256=NEW.parent_native_sha256
      AND c.project_id=p.project_id AND c.session_id=p.session_id
      AND json_extract(c.receipt,'$.confirmation_id')=NEW.confirmation_id
      AND json_extract(c.receipt,'$.candidate_id')=NEW.parent_id
      AND json_extract(c.receipt,'$.manifest_sha256')=NEW.parent_manifest_sha256)
BEGIN SELECT RAISE(ABORT,'Expected a confirmed first-generation pocket'); END;"""


def connect(f):
    return closing(sqlite3.connect(f.c.data_dir/"state.sqlite3"))


def schema(f):
    with connect(f) as db:
        version = db.execute("PRAGMA schema_version").fetchone()
        triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
        guard = triggers.pop("register_rect_pocket_parent")
        return version, guard, triggers


def history_bytes(f):
    tables = ("pcb_trials", "rect_pocket_lineage", "rect_pocket_parents", "pcb_trial_native_files",
              "pcb_trial_artifacts", "pcb_trial_confirmations", "selected_provider_calls")
    with connect(f) as db:
        return [db.execute(f"SELECT * FROM {table} ORDER BY request_id").fetchall()
                for table in tables]


def post(f, body):
    return fx.post(f.c, f.path+"/messages", body, f.headers)


def repeat(f, obj):
    assert post(f, obj.answer) == (200, obj.saved)


def send(f, pool, data, concurrent=False):
    if not concurrent:
        return ct.send_lost(f, data)
    rows = sorted(pool.map(lambda _: post(f, data), range(2)), key=lambda r: r[0])
    assert [code for code, _ in rows] == [200, 201] and rows[0][1] == rows[1][1]
    return rows[0][1]


def decide(f, data, waiting, release):
    text = data["text"]
    if text in ("再深1mm", "再加深 0.5 毫米"):
        return DIRECT(f, data, waiting, release)
    assert set(data) == {"schema", "text", "pending", "selection_id", "feature", "driver", "required"}
    assert data["feature"] == "Pocket" and data["required"] == ["operand_mm"]
    assert data["driver"] == dict(driver_id="Pocket.Length", current_mm=6, range_mm=[6, 11],
                                  resolution_mm=.01, frame="assembly", axis="Z", effect_sign=-1, ops=["add"])
    sid = data["selection_id"]
    edit = dict(kind="edit", driver_id="Pocket.Length", op="add", selection_id=sid, operand_mm=1)
    if text == "再深一点":
        assert data["pending"] is None and sid not in [f.selection, *f.handles]
        f.handles.append(sid)
        return edit if f.fault_model == "guessed" else fx.ASK
    assert data["pending"] == ["operand_mm"] and sid == f.handles[-1]
    if text == f.block:
        waiting.set()
        assert release.wait(20)
    edit["operand_mm"] = {"1 mm": 1, "5": 5, "0.5 毫米": .5}[text]
    if f.fault_model == "stale":
        edit["selection_id"] = f.handles[0]
    if f.fault_model == "wrong":
        edit["operand_mm"] = 7
    return fx.ASK if f.fault_model == "ask_again" else edit


def answer(f, p, h, text="1 mm"):
    data = ct.message(f, p, text)
    data["pcb_trial"]["reply_to"] = h.rid
    return data


def check_binding(f, p, obj, h=None):
    row, = [m for m in f.c.request("GET", f.path+"/messages") if m["id"] == obj.saved["id"]]
    for item in (obj.saved["pcb_trial"], row["pcb_trial"], fx.state(f, obj.rid)):
        assert item["request_id"] == obj.rid and item["root_message_id"] == p.root_message
        assert item["origin"] == ct.origin(p) and item.get("reply_to") == (h.rid if h else None)
    with connect(f) as db:
        stored = db.execute("""SELECT t.message_id,t.root_message_id,t.reply_to,
            p.parent_request_id,p.parent_id,p.parent_manifest_sha256,p.parent_native_sha256,p.confirmation_id
            FROM pcb_trials t JOIN rect_pocket_parents p USING(request_id) WHERE t.request_id=?""",
                            (obj.rid,)).fetchone()
        assert stored == (obj.saved["id"], (h or obj).saved["id"], h.rid if h else None, p.rid,
                          p.item["candidate_id"], digest(p.manifest), digest(p.content), p.receipt["confirmation_id"])


def ask(f, p, sock, calls, pool, concurrent=False, *, text="再深一点"):
    n, queries = len(calls), f.queries.stat().st_size
    data = ct.message(f, p, text)
    saved = send(f, pool, data, concurrent)
    h = SimpleNamespace(rid=saved["pcb_trial"]["request_id"], answer=data, saved=saved)
    check_binding(f, p, h)
    view = fx.state(f, h.rid)
    assert view["status"] == "awaiting_input" and view["missing"] == ["operand_mm"]
    assert view["decision"] == fx.ASK and view["question"] == "请补充槽的加深量（毫米）。"
    assert view["lineage"] == dict(root_id=f.base["id"], parent_id=p.item["candidate_id"],
                                   before_mm=p.depth, step_mm=None, after_mm=None, total_mm=None)
    assert not {"candidate", "confirmation", "confirmation_required", "native_file"} & view.keys()
    native.no_files(f, h.rid)
    repeat(f, h)
    assert calls[n:] == [ASK] and f.queries.stat().st_size == queries
    fx.quiet(sock)
    return h


def consumed(f, h):
    view = fx.state(f, h.rid)
    assert view["status"] == "rejected" and view["reason"] == "stale_selection"
    native.no_files(f, h.rid)
    repeat(f, h)


def finish(f, p, h, sock, pool, data, saved, step):
    rid = saved["pcb_trial"]["request_id"]
    job, wire = ct.receive(f, sock, p, rid, step)
    packet = ct.controlled_child(f, p, job, None)
    fx.reply(sock, wire, packet)
    view = fx.state(f, rid)
    assert view["status"] == "preview_only" and view["confirmation_required"], view.get("reason")
    assert view["lineage"] == job["lineage"] and view["decision"] == job["decision"]
    assert view["manifest_sha256"] == p.root_manifest and not view["write_supported"]
    item = view["candidate"]
    assert item["parent"] == dict(identity=p.item["identity"], manifest_sha256=digest(p.manifest))
    assert item["before_mm"] == p.depth
    assert item["after_mm"] == item["pocket_depth_mm"] == -item["floor_z_mm"] == p.depth+step
    assert abs(item["removed_mm3"]-f.case[0][5]*f.case[0][6]*step) < 1e-4
    manifest = b64decode(packet["native"]["manifest_base64"])
    content = b64decode(packet["native"]["fcstd_base64"])
    assert item["native_file"]["sha256"] == digest(content) != digest(p.content)
    path = f.path+"/pcb-trials/"+rid
    identity = dict(project_id=f.project, manifest_sha256=digest(manifest), candidate_id=item["candidate_id"])
    download = dict(**identity, native_sha256=digest(content), confirmation_id=p.receipt["confirmation_id"])
    native.request(f, path+"/native-download", download, [409])
    q = SimpleNamespace(rid=rid, item=item, path=path, answer=data, saved=saved, download=download,
                        confirm=dict(**identity, submission_id=str(uuid4())), root_manifest=p.root_manifest,
                        manifest=manifest, content=content)
    if h:
        consumed(f, h)
    check_binding(f, p, q, h)
    native.confirm(f, q, pool)
    native.verify(f, q)
    native.conflicts(f, p, q)
    repeat(f, q)
    fx.quiet(sock)
    return q


def invalid_answers(f, p, s, h, sock, calls):
    before = f.c.request("GET", f.path+"/messages")
    missing = answer(f, p, h)
    del missing["pcb_trial"]["origin"]
    stale = answer(f, p, h)
    stale["source_context"]["expected_input_revision"] += 1
    bad_hash = answer(f, p, h)
    bad_hash["pcb_trial"]["manifest_sha256"] = digest(p.manifest)
    bad_target = answer(f, p, h)
    bad_target["pcb_trial"]["origin"]["manifest_sha256"] = digest(s.manifest)
    for data in [missing, stale, bad_hash, bad_target, answer(f, s, h), answer(f, p, p), answer(f, p, s),
                 answer(f, p, SimpleNamespace(rid=str(uuid4()))), answer(f, p, h, "再深1mm"),
                 answer(f, p, h, "再深一点")]:
        ct.refused(f, p, sock, calls, data, reason="stale_selection")
    ct.refused(f, p, sock, calls, answer(f, p, h), path=f.sibling, expected=(403, 409))
    for field in ("base_preview_id", "source_commit_id", "clarification_of", "project_id"):
        data = answer(f, p, h)
        data["pcb_trial" if field == "project_id" else "source_context"][field] = str(uuid4())
        ct.refused(f, p, sock, calls, data, reason="stale_selection")
    for field, value in (("confirmation_id", p.receipt["confirmation_id"]), ("selection_id", f.handles[-1]),
                         ("expected_old_mm", 6), ("path", "input.FCStd")):
        data = answer(f, p, h)
        data["pcb_trial"]["origin"][field] = value
        ct.refused(f, p, sock, calls, data, expected=(422,))
    for parent in (p, s):
        ct.refused(f, p, sock, calls, ct.message(f, parent, "1 mm"), expected=(422,),
                   reason="unsupported_selected_request")
    for text in ("取消", "也看看", "改成7mm", "再深一点，1 或 2", "0", "-1", "+1", "1e0", "1.001mm", "1 mm 2 mm"):
        ct.refused(f, p, sock, calls, answer(f, p, h, text), expected=(422,),
                   reason="unsupported_selected_request")
    for text in ("5.01 mm", "6 毫米"):
        ct.refused(f, p, sock, calls, answer(f, p, h, text), expected=(422,), reason="outside_driver_range")
    for text in ("取消", "这个槽", "改成7mm", "再深一点或浅一点", "再深一点，1mm"):
        ct.refused(f, p, sock, calls, ct.message(f, p, text), expected=(422,))
    assert f.c.request("GET", f.path+"/messages") == before
    assert fx.state(f, h.rid)["status"] == "awaiting_input"
    print("swapped or missing P/H, wrong session, stale revision, ambiguous and out of range: "
          "zero new proposals, queries, messages or dispatches", flush=True)


def replay_conflicts(f, p, s, h, q, sock, calls):
    for row in (h, q):
        other = deepcopy(row.answer)
        other["pcb_trial"]["origin"] = ct.origin(s)
        ct.refused(f, p, sock, calls, other)
        ct.refused(f, p, sock, calls, dict(row.answer, text="再深1mm"))
    orphan = deepcopy(q.answer)
    del orphan["pcb_trial"]["reply_to"]
    ct.refused(f, p, sock, calls, orphan)
    mixed = ct.message(f, q, "再深一点")
    mixed["pcb_trial"]["origin"]["manifest_sha256"] = digest(p.manifest)
    for data in [answer(f, p, h), answer(f, p, q), answer(f, q, h), mixed]:
        ct.refused(f, p, sock, calls, data, reason="stale_selection")


def bad_decisions(f, p, sock, calls, pool):
    for fault in ("guessed", "ask_again", "wrong", "stale"):
        if fault == "ask_again":
            h = ask(f, p, sock, calls, pool)
        f.fault_model = fault
        data = ct.message(f, p, "再深一点") if fault == "guessed" else answer(f, p, h)
        before = f.c.request("GET", f.path+"/messages")
        n, queries = len(calls), f.queries.stat().st_size
        status, error = post(f, data)
        assert status == 422 and error["error"]["code"] == "invalid_selected_decision", (fault, status, error)
        assert post(f, data) == (status, error)
        assert f.c.request("GET", f.path+"/messages") == before
        assert len(calls) == n+1 and f.queries.stat().st_size == queries
        fx.quiet(sock)
        f.fault_model = None
    print("guessed edit, fake ask, wrong operand and stale selection rejected, retries inert", flush=True)
    return h


def branch(f, p, s, h, old, sock, calls, pool):
    # A separate, explicit command on S may supersede H. P+0.5 and S+1
    # reach 6.5, but the archive, root pick and confirmation must not cross.
    f.parent, f.case = s, SIDE
    other = ct.submit(f, sock, calls, pool, s)
    f.parent, f.case = p, fx.ALPHA
    assert other.item["after_mm"] == old.item["after_mm"] == 6.5
    assert other.item["parent"] != old.item["parent"]
    assert "reply_to" not in other.saved["pcb_trial"]
    consumed(f, h)
    ct.refused(f, p, sock, calls, answer(f, p, h), reason="stale_selection")
    native.conflicts(f, old, other)
    return other


def while_answer_pending(f, p, h, pool, action, reason):
    # Pause only the simulated HTTPS response. Requests still use the
    # production writer locks, provider generations and submission records.
    f.block = "0.5 毫米"
    f.waiting.clear()
    f.release.clear()
    late = answer(f, p, h, f.block)
    future = pool.submit(post, f, late)
    try:
        assert f.waiting.wait(10)
        result = action()
    finally:
        f.release.set()
        f.block = None
    status, error = future.result()
    assert status == 409 and error["error"]["code"] == reason
    assert post(f, late) == (status, error)
    return result


def concurrent(f, p, sock, calls, pool):
    n, queries = len(calls), f.queries.stat().st_size
    h = ask(f, p, sock, calls, pool, concurrent=True)
    data = answer(f, p, h, "5")
    q = finish(f, p, h, sock, pool, data, send(f, pool, data, concurrent=True), 5)
    assert calls[n:] == [ASK, ANSWER] and f.queries.stat().st_size == queries+1
    print("same IDs in parallel: one H, one Q, 6 + 5 = 11 mm, two TLS, one projection and dispatch", flush=True)
    h = ask(f, p, sock, calls, pool)
    n, queries = len(calls), f.queries.stat().st_size
    first = answer(f, p, h)
    code, saved = while_answer_pending(f, p, h, pool, lambda: post(f, first), "stale_selection")
    assert code == 201
    winner = finish(f, p, h, sock, pool, first, saved, 1)
    with connect(f) as db:
        assert db.execute("SELECT request_id FROM pcb_trials WHERE reply_to=?", (h.rid,)).fetchall() == [(winner.rid,)]
    assert calls[n:] == [ANSWER, ANSWER] and f.queries.stat().st_size == queries+1
    print("competing IDs on one H: two TLS, losing proposal stale, one projection, one dispatch", flush=True)
    return q, winner


def settings(f, p, q, sock, calls, pool):
    auth = {"x-workbench-access": f.token}
    path = "/v1/provider"
    status, config = fx.post(f.c, path, {"action": "read"}, auth)
    assert status == 200
    save = dict(action="save", base=config["base"], key="fixture-only", model="demo")
    for clear in (False, True):
        h = ask(f, p, sock, calls, pool)
        n, queries = len(calls), f.queries.stat().st_size
        data = answer(f, p, h)
        if clear:
            assert fx.post(f.c, path, dict(action="clear"), auth) == (200, dict(configured=False, selected_only=True))
            ct.refused(f, p, sock, calls, data, expected=(403,), reason="provider_off")
            repeat(f, h)
            repeat(f, q)
            code, info = fx.post(f.c, path, save, auth)
        else:
            code, info = while_answer_pending(f, p, h, pool, lambda: fx.post(f.c, path, save, auth),
                                              "provider_changed")
            assert calls[n:] == [ANSWER]
            n += 1
        assert code == 200 and info["version"] != f.headers["x-provider-version"]
        f.headers["x-provider-version"] = info["version"]
        ct.refused(f, p, sock, calls, data, reason="provider_changed")
        repeat(f, h)
        repeat(f, q)
        assert len(calls) == n and f.queries.stat().st_size == queries
    print("save and clear invalidate prior H, committed retries unchanged", flush=True)
    return ask(f, p, sock, calls, pool)


def guard_cases(f, h, q):
    # Isolate the installed INSERT guard on a memory-only copy of the real
    # receipt rows. Recreate the pre-registration states, then vary only H.
    with connect(f) as original, closing(sqlite3.connect(":memory:")) as db:
        original.backup(db)
        for name in ("keep_rect_pocket_parent", "freeze_rect_pocket_parent", "freeze_pcb_trial",
                     "freeze_rect_pocket_lineage"):
            db.execute("DROP TRIGGER "+name)
        db.execute("CREATE TEMP TABLE edge AS SELECT * FROM rect_pocket_parents WHERE request_id=?", (q.rid,))
        db.execute("DELETE FROM rect_pocket_parents WHERE request_id=?", (q.rid,))
        db.execute("UPDATE pcb_trials SET result=NULL,status='queued' WHERE request_id=?", (q.rid,))
        db.execute("UPDATE pcb_trials SET result=NULL,status='awaiting_input' WHERE request_id=?", (h.rid,))
        sql = "INSERT INTO rect_pocket_parents SELECT * FROM edge"
        db.execute(sql)
        try:
            db.execute(sql.replace("INSERT INTO", "INSERT OR REPLACE INTO"))
        except sqlite3.IntegrityError as error:
            assert "Expected a confirmed pocket parent" in str(error)
        else:
            raise AssertionError("replaced a frozen origin")
        db.execute("DELETE FROM rect_pocket_parents WHERE request_id=?", (q.rid,))
        db.commit()
        for change in (
            "UPDATE pcb_trials SET result='{}',status='rejected'",
            "UPDATE pcb_trials SET intent=json_set(intent,'$.selected',NULL)",
            "UPDATE rect_pocket_lineage SET decision=json_set(decision,'$.missing',json_array('direction'))",
            "UPDATE rect_pocket_parents SET parent_native_sha256=lower(hex(zeroblob(32)))",
            "UPDATE rect_pocket_parents SET confirmation_id='other'",
            "DELETE FROM rect_pocket_parents",
        ):
            db.execute(change+" WHERE request_id=?", (h.rid,))
            try:
                db.execute(sql)
            except sqlite3.IntegrityError as error:
                assert "Expected a confirmed pocket parent" in str(error)
            else:
                raise AssertionError(change)
            db.rollback()
    print("installed registration guard rejects replacement and six isolated invalid H states", flush=True)


def damaged_copies(f, h, q, s, fresh):
    # An equally meaningful utterance still has a different submission digest.
    # A later question even on the same P has a different selection scope.
    previous = f.c.data_dir
    for name, sql, args in (
        ("freeze_pcb_message", "UPDATE conversation_messages SET text='这个槽再深一点' WHERE id=?", (h.saved["id"],)),
        ("freeze_pcb_message", "UPDATE conversation_messages SET text='1毫米' WHERE id=?", (q.saved["id"],)),
        ("freeze_pcb_trial", "UPDATE pcb_trials SET intent=(SELECT intent FROM pcb_trials WHERE request_id=?) "
                             "WHERE request_id=?", (fresh.rid, h.rid)),
        ("freeze_rect_pocket_parent", "UPDATE rect_pocket_parents SET confirmation_id=? WHERE request_id=?",
         (s.receipt["confirmation_id"], h.rid)),
        ("freeze_selected_provider_call", "UPDATE selected_provider_calls SET generation_sha256=? WHERE request_id=?",
         ("0"*64, h.rid)),
    ):
        with TemporaryDirectory(dir=previous.parent) as tmp:
            f.c.data_dir = shutil.copytree(previous, Path(tmp)/"damaged")
            with connect(f) as db, db:
                db.execute("DROP TRIGGER "+name)
                assert db.execute(sql, args).rowcount == 1
            with native.history(f):
                f.c.reject("GET", q.path, None, "stale_selection")
                native.request(f, q.path+"/confirm", q.confirm, [409])
                native.request(f, q.path+"/native-download", q.download, [409])
                native.verify(f, s)
            f.c.data_dir = previous
    print("modified H/Q messages, H scope, confirmation and generation blocked on isolated copies", flush=True)


def prepare(f, base, pool, args):
    native.observe_cad(f, base)
    f.handles, f.fault_model, f.block = [], None, None
    with TemporaryDirectory(dir=base) as producer_dir:
        work = f.base_dir = Path(producer_dir)
        f.access = f.access.rename(work/"access")
        upload = fx.generate(work, f.case)
        with ct.server(f, "live-v1") as (sock, calls):
            fx.accepted(f, sock, pool, upload)
            p = f.parent = native.edit(f, pool, sock, calls)
            native.confirm(f, p, pool)
            ct.save_evidence(f, p)
            old = ct.submit(f, sock, calls, pool, p, step=.5)
            f.case, f.base_dir = SIDE, work/"sibling"
            f.base_dir.mkdir()
            fx.generate(f.base_dir, f.case)
            s = native.edit(f, pool, sock, calls)
            native.confirm(f, s, pool)
            ct.save_evidence(f, s)
            for row in (p, s):
                status, row.saved = post(f, row.answer)
                assert status == 200
            assert p.depth == 6 and s.depth == 5.5 and p.root_message != s.root_message
            f.case = fx.ALPHA
    assert not work.exists() and not f.access.exists()
    del f.shape, upload
    fx.http_contract.BIN_DIR = args.bin_dir.resolve()
    f.c.data_dir = shutil.copytree(f.c.data_dir, f.c.data_dir.parent/"cold")
    f.access, f.token = base/"new-access", secrets.token_hex(24)
    f.access.write_text(f.token)
    f.access.chmod(0o600)
    if not args.legacy_bin_dir:
        with connect(f) as db, db:
            db.executescript("DROP TRIGGER register_rect_pocket_parent;"+LEGACY)
    return p, s, old


def run(args):
    setup = SimpleNamespace(bin_dir=args.legacy_bin_dir or args.bin_dir, web_dir=args.web_dir)
    with TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=5) as pool:
        base = Path(tmp)
        with fx.workspace(setup, base, fx.ALPHA) as f:
            p, s, old = prepare(f, base, pool, args)
            _, guard, rest = schema(f)
            assert guard == LEGACY.replace(" IF NOT EXISTS", "").rstrip(";")
            before = history_bytes(f)
            with TemporaryDirectory(dir=base) as new_dir, patch.object(ct, "decide", decide):
                f.base_dir = Path(new_dir)
                with ct.server(f, "resume-v1") as (sock, calls):
                    ct.capability(f, "resume-v1")
                    upgraded = schema(f)
                    assert upgraded[2] == rest and "awaiting_input" in upgraded[1]
                    assert history_bytes(f) == before
                    for row in (p, s, old):
                        native.verify(f, row)
                        repeat(f, row)
                    assert not calls
                    print("old guard upgraded, prior trials, archives, confirmations and other guards preserved",
                          flush=True)
                    n = f.queries.stat().st_size
                    h = ask(f, p, sock, calls, pool)
                    invalid_answers(f, p, s, h, sock, calls)
                    data = answer(f, p, h)
                    q = finish(f, p, h, sock, pool, data, send(f, pool, data), 1)
                    assert calls == [ASK, ANSWER] and f.queries.stat().st_size == n+1
                    print("P 6 -> H ask -> Q 7 mm, 400 mm3 removed. TLS/project/dispatch 1/0/0 + 1/1/1 "
                          "including lost 201s and repeats", flush=True)
                    guard_cases(f, h, q)
                    replay_conflicts(f, p, s, h, q, sock, calls)
                    pending = bad_decisions(f, p, sock, calls, pool)
                    other = branch(f, p, s, pending, old, sock, calls, pool)
                    children = [p, s, old, q, other, *concurrent(f, p, sock, calls, pool)]
                    interrupted = settings(f, p, q, sock, calls, pool)
                    native.check_database(f, children, len(children))
            assert not Path(new_dir).exists()
            with TemporaryDirectory(dir=base) as next_dir, patch.object(ct, "decide", decide):
                f.base_dir = Path(next_dir)
                with ct.server(f, "resume-v1") as (sock, calls):
                    assert schema(f) == upgraded
                    queries = f.queries.stat().st_size
                    ct.refused(f, p, sock, calls, answer(f, p, interrupted), reason="provider_changed")
                    repeat(f, interrupted)
                    repeat(f, q)
                    assert not calls and f.queries.stat().st_size == queries
                    fresh = ask(f, p, sock, calls, pool)
                    assert fresh.rid != interrupted.rid
                    consumed(f, interrupted)
                    note = dict(submission_id=str(uuid4()), text="普通留言", attachments=[])
                    f.c.request("POST", f.path+"/messages", note, expected=201)
                    consumed(f, fresh)
                    ct.refused(f, p, sock, calls, answer(f, p, fresh), reason="stale_selection")
                    assert calls == [ASK] and f.queries.stat().st_size == queries
                    print("restart fences old H, new H accepted, intervening ordinary chat blocks a late answer",
                          flush=True)
            with native.history(f):
                assert schema(f) == upgraded
                check_binding(f, p, h)
                check_binding(f, p, q, h)
                for row in (h, q):
                    assert fx.post(f.c, f.path+"/messages", row.answer, {}) == (200, row.saved)
                for row in children:
                    repeat(f, row)
                    native.verify(f, row)
                native.check_database(f, children, len(children))
                assert f.c.request("GET", f.path+"/previews") == [f.base]
                print("history without host: exact H/Q receipts, guarded migration idempotent, "
                      "original preview unchanged, no formal jobs", flush=True)
            damaged_copies(f, h, q, s, fresh)


def main(check):
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    parser.add_argument("--legacy-bin-dir", type=Path)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Assertions must be enabled")
    allow = ("PATH", "HOME", "TMPDIR", "LANG", "XDG_CACHE_HOME", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS")
    with patch.dict(os.environ, {k: os.environ[k] for k in allow if k in os.environ}, clear=True):
        check(args)


if __name__ == "__main__":
    main(run)

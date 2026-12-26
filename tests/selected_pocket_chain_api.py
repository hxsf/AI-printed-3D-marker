"""Bounded pocket ancestry via real HTTP, SQLite and BREP projection.

Only trusted generated geometry. The socket host and local TLS responder are
controlled, never execute an upload and never contact a remote provider.
Pass --legacy-bin-dir for a real c6108fd producer. Otherwise install its exact
trigger on the stopped synthetic database before the first cold start.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import secrets
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import selected_continuation_api as ct
import selected_import_api as fx
import selected_native_api as native
import selected_pocket_question_api as turns
from selected_native_api import digest


PREVIOUS = "3f046cb0a1e41ac3397b2a9c65f22504c8717c8c942970eafe355ad9b862c99b"
ASKS = ("再深一些", "再深一点", "请把这个槽再加深一些。")
DIRECT = "再加深 0.5 毫米"
REPLY = "0.5 mm"


def evidence(f, parent, row):
    ct.save_evidence(f, row)
    row.upstream = parent
    assert row.root_message == parent.root_message
    assert json.loads(row.manifest)["base_preview_id"] == parent.item["identity"]["preview_id"]
    return row


def produce(f, base, pool, args):
    native.observe_cad(f, base)
    f.handles, f.fault_model, f.block = [], None, None
    with TemporaryDirectory(dir=base) as work:
        f.base_dir = Path(work)
        f.access = f.access.rename(f.base_dir/"access")
        upload = fx.generate(f.base_dir, f.case)
        with ct.server(f, "live-v1") as (sock, calls):
            fx.accepted(f, sock, pool, upload)
            p = f.parent = native.edit(f, pool, sock, calls)
            native.confirm(f, p, pool)
            ct.save_evidence(f, p)
            status, p.saved = turns.post(f, p.answer)
            assert status == 200
            with patch.object(ct, "decide", turns.decide):
                first = turns.ask(f, p, sock, calls, pool)
                data = turns.answer(f, p, first)
                q = turns.finish(f, p, first, sock, pool, data, turns.send(f, pool, data), 1)
                evidence(f, p, q)
            # Newer sibling with the very same original pick, parent and depth.
            twin = evidence(f, p, ct.submit(f, sock, calls, pool, p))
            assert p.depth == 6 and q.depth == twin.depth == 7
            assert q.rid != twin.rid and q.item["candidate_id"] != twin.item["candidate_id"]
            native.conflicts(f, q, twin)
    assert not Path(work).exists() and not f.access.exists()
    del f.shape, upload
    fx.http_contract.BIN_DIR = args.bin_dir.resolve()
    f.c.data_dir = shutil.copytree(f.c.data_dir, f.c.data_dir.parent/"cold")
    f.access, f.token = base/"fresh", secrets.token_hex(24)
    f.access.write_text(f.token)
    f.access.chmod(0o600)
    if not args.legacy_bin_dir:
        _, current, _ = turns.schema(f)
        old = current.replace("WHERE request_id=NEW.request_id)",
                              "WHERE request_id IN (NEW.request_id, NEW.parent_request_id))", 1)
        old = old.replace("Expected a confirmed pocket parent", "Expected a confirmed first-generation pocket")
        with turns.connect(f) as db, db:
            db.execute("DROP TRIGGER register_rect_pocket_parent")
            db.execute(old)
    assert digest(turns.schema(f)[1].encode()) == PREVIOUS
    return p, first, q, twin


def decide(f, data, waiting, release):
    p = f.parent
    assert data["feature"] == "Pocket" and data["required"] == ["operand_mm"]
    assert data["driver"] == dict(driver_id="Pocket.Length", current_mm=p.depth,
                                  range_mm=[p.depth, 11], resolution_mm=.01, frame="assembly",
                                  axis="Z", effect_sign=-1, ops=["add"])
    handle = data["selection_id"]
    text = data["text"]
    assert text in (*ASKS, DIRECT, REPLY)
    if text == REPLY:
        assert handle == f.handles[-1]
    else:
        assert handle not in [f.selection, *f.handles]
        f.handles.append(handle)
    if text in ASKS:
        assert data["pending"] is None
        if f.fault_model != "guess":
            return fx.ASK
    else:
        assert data["pending"] == ["operand_mm"]
    return dict(kind="edit", op="add", driver_id="Pocket.Length",
                selection_id=f.handles[0] if f.fault_model == "old" else handle,
                operand_mm={"total": 3.5, "after": 7.5, "over": 5}.get(f.fault_model, .5))


def audit(f, data, schema, instructions, size):
    assert set(data) == {"schema", "text", "pending", "selection_id", "feature", "driver", "required"}
    observed = json.dumps([data, schema, instructions])
    p = f.parent
    while p:
        for private in (p.rid, p.item["candidate_id"], digest(p.manifest), digest(p.content),
                        p.receipt["confirmation_id"]):
            assert private not in observed
        p = getattr(p, "upstream", None)
    for private in (f.project, f.sid, f.uid, f.token, str(f.base_dir), f.root_hash, "parent_archive",
                    "source_base_preview_id", "model.FCStd", "anchor_mm", "floor_reference"):
        assert private not in observed
    f.sizes.append(size)


def advance(f, p, sock, calls, pool, h=None):
    f.parent = p
    n, queries = len(calls), f.queries.stat().st_size
    data = turns.answer(f, p, h, REPLY) if h else ct.message(f, p, DIRECT)
    child = turns.finish(f, p, h, sock, pool, data, turns.send(f, pool, data), .5)
    evidence(f, p, child)
    assert child.depth == p.depth+.5
    assert fx.state(f, child.rid)["lineage"] == dict(root_id=f.base["id"], parent_id=p.item["candidate_id"],
                                                    before_mm=p.depth, step_mm=.5, after_mm=child.depth,
                                                    total_mm=child.depth-4)
    assert calls[n:] == [turns.ANSWER] and f.queries.stat().st_size == queries+1
    fx.quiet(sock)
    return child


def invalid(f, q, twin, h, sock, calls):
    before = f.c.request("GET", f.path+"/messages")
    wrong = turns.answer(f, twin, h, REPLY)
    ct.refused(f, q, sock, calls, wrong, reason="stale_selection")
    actual = turns.answer(f, q, h, REPLY)
    ct.refused(f, q, sock, calls, actual, path=f.sibling, expected=(403, 409))
    for field in ("request_id", "candidate_id", "manifest_sha256"):
        crossed = deepcopy(actual)
        crossed["pcb_trial"]["origin"][field] = ct.origin(twin)[field]
        ct.refused(f, q, sock, calls, crossed, reason="stale_selection")
    extra = deepcopy(actual)
    extra["pcb_trial"]["origin"]["source_base_preview_id"] = q.upstream.item["candidate_id"]
    ct.refused(f, q, sock, calls, extra, expected=(422,))
    for text in (REPLY, "取消", "改成7mm", "再深1mm或2mm", "再深一些，改为减浅"):
        ct.refused(f, q, sock, calls, ct.message(f, q, text), expected=(422,))
    for text in ("再深4.01mm", "再深5mm"):
        ct.refused(f, q, sock, calls, ct.message(f, q, text), expected=(422,), reason="outside_driver_range")
    ct.refused(f, q, sock, calls, turns.answer(f, q, h, "4.01 mm"),
               expected=(422,), reason="outside_driver_range")
    assert f.c.request("GET", f.path+"/messages") == before


def failures(f, q, sock, calls, pool):
    n, queries = len(calls), f.queries.stat().st_size
    for fault in ("guess", "total", "after", "over", "old"):
        if fault == "total":
            h = turns.ask(f, q, sock, calls, pool, text=ASKS[2])
        data = ct.message(f, q, ASKS[0]) if fault == "guess" else turns.answer(f, q, h, REPLY)
        f.fault_model = fault
        old = f.c.request("GET", f.path+"/messages")
        status, error = turns.post(f, data)
        f.fault_model = None
        assert status == 422 and error["error"]["code"] == "invalid_selected_decision"
        assert turns.post(f, data) == (status, error)
        assert f.c.request("GET", f.path+"/messages") == old
    assert calls[n:] == [turns.ASK]*2 + [turns.ANSWER]*4
    assert f.queries.stat().st_size == queries
    fx.quiet(sock)
    print("guessed amount, cumulative amount, final depth, excess and stale handle blocked before CAD", flush=True)


def unknown_guard(f, original):
    # A local variant with the same name and predicates must not be replaced.
    previous = f.c.data_dir
    with TemporaryDirectory(dir=previous.parent) as tmp:
        f.c.data_dir = shutil.copytree(previous, Path(tmp)/"custom")
        custom = original.replace("Expected a confirmed first-generation pocket", "Custom guard")
        assert custom != original
        with turns.connect(f) as db, db:
            db.execute("DROP TRIGGER register_rect_pocket_parent")
            db.execute(custom)
        before = turns.schema(f)
        with native.history(f):
            assert turns.schema(f) == before and before[1] == custom
        f.c.data_dir = previous


def damaged(f, first, p, q, twin, h, t, deep):
    # Mutate only stopped, disposable copies. Include a coherent sibling swap
    # on BOTH H and T. The real request digests must still name Q.
    previous = f.c.data_dir
    parent = "freeze_rect_pocket_parent"
    cases = (
        ("confirmation", "freeze_pcb_confirmation", "UPDATE pcb_trial_confirmations SET receipt="
         "json_set(receipt,'$.confirmation_id',?) WHERE request_id=?", (str(uuid4()), q.rid)),
        ("missing confirmation", "keep_pcb_confirmation", "DELETE FROM pcb_trial_confirmations WHERE request_id=?",
         (q.rid,)),
        ("manifest pin", parent, "UPDATE rect_pocket_parents SET parent_manifest_sha256=? WHERE request_id=?",
         ("0"*64, q.rid)),
        ("native pin", parent, "UPDATE rect_pocket_parents SET parent_native_sha256=? WHERE request_id=?",
         ("0"*64, q.rid)),
        ("asset", "freeze_pcb_artifact", "UPDATE pcb_trial_artifacts SET content=zeroblob(length(content)) "
         "WHERE request_id=? AND name='model.brep'", (q.rid,)),
        ("missing edge", "keep_rect_pocket_parent", "DELETE FROM rect_pocket_parents WHERE request_id=?", (q.rid,)),
        ("loop", parent, "UPDATE rect_pocket_parents SET parent_request_id=? WHERE request_id=?", (t.rid, q.rid)),
        ("later source", parent, "UPDATE rect_pocket_parents SET parent_request_id=? WHERE request_id=?",
         (twin.rid, q.rid)),
        ("malformed intent", "freeze_pcb_trial", "UPDATE pcb_trials SET intent='{}' WHERE request_id=?",
         (first.rid,)),
        ("malformed H", "freeze_rect_pocket_lineage", "UPDATE rect_pocket_lineage SET "
         "decision=json_set(decision,'$.missing',json_array('unknown_field')) WHERE request_id=?", (first.rid,)),
        ("restored H", "freeze_pcb_trial", "UPDATE pcb_trials SET result=NULL,status='awaiting_input' "
         "WHERE request_id=?", (first.rid,)),
        ("prior order", "freeze_selected_provider_call", "UPDATE selected_provider_calls SET preceding_message_id=0 "
         "WHERE request_id=?", (first.rid,)),
        ("prior H", "freeze_pcb_message", "UPDATE conversation_messages SET text='再深一些' WHERE id=?",
         (first.saved["id"],)),
        ("root message", "freeze_pcb_message", "UPDATE conversation_messages SET text='这个槽再深一点' WHERE id=?",
         (p.root_message,)),
        ("anchor", "freeze_pcb_trial", "UPDATE pcb_trials SET inspection=json_set(inspection,'$.anchor_mm[0]',"
         "json_extract(inspection,'$.anchor_mm[0]')+0.01) WHERE request_id=?", (q.rid,)),
        ("same-depth sibling", parent, "UPDATE rect_pocket_parents SET parent_request_id=?,parent_id=?,"
         "parent_manifest_sha256=?,parent_native_sha256=?,confirmation_id=? WHERE request_id IN (?,?)",
         (twin.rid, twin.item["candidate_id"], digest(twin.manifest), digest(twin.content),
          twin.receipt["confirmation_id"], h.rid, t.rid)),
    )
    for label, guard, sql, args in cases:
        with TemporaryDirectory(dir=previous.parent) as tmp:
            f.base_dir = Path(tmp)
            f.c.data_dir = shutil.copytree(previous, f.base_dir/"damaged")
            with turns.connect(f) as db, db:
                db.execute("DROP TRIGGER "+guard)
                assert db.execute(sql, args).rowcount == (2 if label == "same-depth sibling" else 1), label
            queries = f.queries.stat().st_size
            with ct.server(f, "resume-v1") as (sock, calls):
                ct.capability(f, "resume-v1")
                ct.refused(f, t, sock, calls, ct.message(f, t, DIRECT), reason="stale_selection")
                f.c.reject("GET", t.path, None, "stale_selection")
                native.request(f, t.path+"/confirm", t.confirm, [409])
                native.request(f, deep.path+"/native-download", deep.download, [409])
                if label != "root message":
                    native.request(f, twin.path+"/native-download", twin.download, [200], child=twin)
                assert not calls and f.queries.stat().st_size == queries
                fx.quiet(sock)
            f.c.data_dir = previous
    print(f"{len(cases)} damaged copies rejected before proposal and CAD, including coherent sibling swap", flush=True)


def run(args):
    setup = SimpleNamespace(bin_dir=args.legacy_bin_dir or args.bin_dir, web_dir=args.web_dir)
    with TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=4) as pool:
        base = Path(tmp)
        with fx.workspace(setup, base, fx.ALPHA) as f:
            p, first, q, twin = produce(f, base, pool, args)
            before = turns.history_bytes(f)
            _, old_guard, others = turns.schema(f)
            unknown_guard(f, old_guard)
            f.sizes, f.parent = [], q
            with TemporaryDirectory(dir=base) as new_dir, patch.object(ct, "decide", decide):
                f.base_dir = Path(new_dir)
                with ct.server(f, "resume-v1", audit_selected=lambda *a: audit(f, *a)) as (sock, calls):
                    ct.capability(f, "resume-v1")
                    current = turns.schema(f)
                    assert current[2] == others and current[1] != old_guard
                    assert turns.history_bytes(f) == before
                    for child in (p, q, twin):
                        native.verify(f, child)
                        turns.repeat(f, child)
                    turns.consumed(f, first)
                    assert not calls
                    queries = f.queries.stat().st_size
                    h = turns.ask(f, q, sock, calls, pool, text=ASKS[0])
                    invalid(f, q, twin, h, sock, calls)
                    t = advance(f, q, sock, calls, pool, h)
                    turns.guard_cases(f, h, t)
                    native.conflicts(f, t, twin)
                    assert calls == [turns.ASK, turns.ANSWER] and f.queries.stat().st_size == queries+1
                    print(f"cold Q 7 -> T 7.5, removed 200 mm3. HTTPS bytes {f.sizes}, "
                          "ask 1/0/0, reply 1/1/1 including lost responses", flush=True)
                    failures(f, q, sock, calls, pool)
                    f.parent = q
                    next_h = turns.ask(f, q, sock, calls, pool, text=ASKS[1])
                    turns.consumed(f, h)
                    ct.refused(f, q, sock, calls, turns.answer(f, q, h, REPLY), reason="stale_selection")
                    chain = [p, q, t]
                    while len(chain) < 7:
                        chain.append(advance(f, chain[-1], sock, calls, pool))
                    turns.consumed(f, next_h)
                    # A final H must not consume the remaining geometric slot.
                    f.parent = chain[-1]
                    final_h = turns.ask(f, chain[-1], sock, calls, pool, text=ASKS[0])
                    chain.append(advance(f, chain[-1], sock, calls, pool, final_h))
                    leaf = chain[-1]
                    assert leaf.depth == 10
                    rows, n, queries = f.c.request("GET", f.path+"/messages"), len(calls), f.queries.stat().st_size
                    for text in (ASKS[0], DIRECT):
                        ct.refused(f, leaf, sock, calls, ct.message(f, leaf, text), reason="stale_selection")
                    assert f.c.request("GET", f.path+"/messages") == rows
                    turns.repeat(f, leaf)
                    native.verify(f, leaf)
                    assert len(calls) == n and f.queries.stat().st_size == queries
                    print("eight generations confirmed, generation nine refused before TLS, "
                          "projection, dispatch or message", flush=True)
                    # The limit belongs only to that branch.
                    other = advance(f, twin, sock, calls, pool)
                    assert other.depth == t.depth and other.item["parent"] != t.item["parent"]
                    native.conflicts(f, other, t)
                    children = [*chain, twin, other]
                    native.check_database(f, children, len(children))
            assert not Path(new_dir).exists()
            queries = f.queries.stat().st_size
            with native.history(f):
                assert turns.schema(f) == current
                for child in children:
                    turns.repeat(f, child)
                    native.verify(f, child)
                turns.check_binding(f, q, t, h)
                native.check_database(f, children, len(children))
                assert f.c.request("GET", f.path+"/previews") == [f.base]
            assert f.queries.stat().st_size == queries
            print("cold history: every confirmed child and original receipt retained, R unchanged", flush=True)
            damaged(f, first, p, q, twin, h, t, leaf)


if __name__ == "__main__":
    turns.main(run)

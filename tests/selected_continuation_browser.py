"""Continue a confirmed native pocket after a sibling edit and cold restarts.

Run with --api-bin <marker-api with pcb-inspect> --web-dir web/dist.
Only the loopback HTTPS decision peer is simulated. The HTTP interceptor
drops the first acknowledgement after the API has really accepted it.
"""
from collections import Counter
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import cadquery as cq
from playwright.sync_api import expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_samples.snapshot import digest
from freecad_pcb import files, read
from pcb_browser_journey import button, review
from pcb_chat_http import counts, post
from pcb_chat_journey import state
from selected_cad_browser import tab
from selected_import_browser import Case, empty_session, native, pocket_launcher, root_snapshot, traffic
from selected_import_docs import make_documents
from selected_import_web import HINT
from selected_local import arguments, chromium, launcher
from selected_local_browser import QUESTION, open_original
from selected_native_browser import (Delivery, access_file, assets, confirm_candidate, denied, generated_file,
                                     history, independent, original_child, save_download, select, trial_path, unlock_history)
from selected_responses_browser import A, FIRST
from selected_responses_wire import ASK, loopback

COMMAND = "再深1mm"
REQUEST, ANSWER = "再深一点", "1 mm"
MORE, HALF = "再深一些", "0.5 mm"
QUESTIONS = (REQUEST, MORE)
AMOUNTS = {COMMAND: 1, ANSWER: 1, HALF: .5}
ALPHA = (80, 50, 12, 11, 8, 25, 16, 4)
BETA = (66, 42, 9, 27, 17, 19, 12, 3.25)


class Peer:
    """Use only the allowed observation. No file or face data reaches the peer."""
    def __init__(self):
        self.initial = None
        self.parent = None
        self.selection = None
        self.sizes = []
        self.expected = None
        self.bad_proposal = None

    def audit(self, data, schema, instructions, body_bytes):
        # loopback already checked the exact wire fields and decision alternatives.
        # Count the body at the receiver, without logging payloads or headers.
        assert type(body_bytes) is int and body_bytes > 0
        self.sizes.append(body_bytes)
        if self.parent is None:
            return
        assert data["text"] == self.expected and (self.expected in QUESTIONS or self.expected in AMOUNTS)
        asking = self.expected in QUESTIONS
        assert data["pending"] == (None if asking else ["operand_mm"])
        assert (data["selection_id"] in json.dumps(schema)) == (not asking)
        item = self.parent.item
        private = [item["session_id"], item["project_id"], item["manifest_sha256"],
                   self.parent.trusted.pin, item["confirmation"]["confirmation_id"],
                   self.parent.origin["candidate_id"], item["request_id"], self.parent.origin["manifest_sha256"],
                   item["candidate"]["parent"]["identity"]["preview_id"], item["candidate"]["parent"]["manifest_sha256"],
                   self.parent.trusted.root_pin, "source_base_preview_id", "parent_archive", "model.FCStd",
                   "floor_reference", "anchor_mm", "manifest_base64", "fcstd_base64", "brep_base64", "index_base64"]
        wire = json.dumps([data, schema, instructions], ensure_ascii=False)
        assert all(value not in wire for value in private)

    def __call__(self, data, schema, waiting, release):
        if self.parent is None:
            return self.initial.proposal(data, schema, waiting, release)
        case = self.parent.case
        assert data["feature"] == "Pocket"
        assert data["driver"] == dict(driver_id="Pocket.Length", current_mm=case.after, range_mm=[case.after, case.t-1],
                                      resolution_mm=.01, ops=["add"], frame="assembly", axis="Z", effect_sign=-1)
        if self.expected in (ANSWER, HALF):
            assert self.selection and self.selection == data["selection_id"]
        else:
            assert self.selection is None
            self.selection = data["selection_id"]
            assert self.selection != case.selection
        if self.expected in QUESTIONS:
            return ASK
        edit = dict(kind="edit", selection_id=self.selection, driver_id="Pocket.Length",
                    op="add", operand_mm=AMOUNTS[self.expected])
        return {**edit, **(self.bad_proposal or {})}


@dataclass
class Saved:
    case: Case
    item: dict
    trusted: object
    proof: dict
    path: Path

    @property
    def origin(self):
        meta = self.item["candidate"]
        return dict(kind="candidate", **{k: meta[k] for k in ("request_id", "candidate_id", "manifest_sha256")})

    @property
    def version(self):
        meta = self.item["candidate"]
        return dict(identity=meta["identity"], manifest_sha256=meta["manifest_sha256"], fcstd_sha256=self.trusted.pin)


def card(chat, item):
    row = chat.page.locator(f"article.sent-message#user-message-{chat.fixture.sid}-{item['message_id']}")
    return row.locator(f'[data-trial-request="{item["request_id"]}"]')


def retain(chat, row, item, token, case, trusted, target, calls, *, first=False):
    f = chat.fixture
    rid = item["request_id"]
    assert item["candidate"]["native_file"] == dict(name="model.FCStd", media_type="application/octet-stream",
                                                   byte_length=len(trusted.content), sha256=trusted.pin)
    before = traffic(f, calls)
    shown = review(chat.page, f, row, rid, case.after, meta=item["candidate"])
    block = card(chat, item)
    confirmed = (select if first else confirm_candidate)(chat, block, item, token)
    save_download(chat, block, confirmed, token, trusted, target)
    assert traffic(f, calls) == before
    proof = read(f.output / str(UUID(rid)) / "candidate/snapshot/provenance.json")
    print("confirmed", rid, case.d, "->", case.after, "renderer", shown["renderer"], flush=True)
    return Saved(case, confirmed, trusted, proof, target)


def root_files(f):
    with closing(sqlite3.connect((f.c.data_dir / "state.sqlite3").as_uri()+"?mode=ro", uri=True)) as db:
        pins = {}
        for name, pin, data in db.execute("SELECT name,sha256,content FROM snapshot_artifacts WHERE preview_id=?",
                                           (f.base["id"],)):
            assert sha256(data).hexdigest() == pin
            pins[name] = pin
    assert pins["manifest.json"] == f.base["snapshot"]["manifest_sha256"]
    return pins


def retained(f, saved, pins, messages, questions=(), invalid=()):
    assert f.c.request("GET", f.path + "/previews") == [f.base] and root_files(f) == pins
    session = f.c.request("GET", f.path)
    original = saved[0].proof["binding"]["input_sha256"]
    assert session["current_preview_id"] == session["selected_root"]["preview_id"] == f.base["id"]
    assert session["selected_root"]["input_sha256"] == original
    assert session["selected_root"]["source_commit_id"] == f.base["source_commit_id"]
    assert session["input_revision"] == f.base["input_revision"]
    assert counts(f.c) == dict(attempts=1, previews=1, remote_worker_jobs=0, model_approvals=0,
                               slice_jobs=0, print_queue=0)
    history_rows = f.c.request("GET", f.path + "/messages")
    assert len(history_rows) == messages
    assert len({doc.trusted.pin for doc in saved}) == len(saved)
    for k in ("candidate_id", "request_id", "manifest_sha256"):
        assert len({doc.origin[k] for doc in saved}) == len(saved)
    with closing(sqlite3.connect((f.c.data_dir / "state.sqlite3").as_uri()+"?mode=ro", uri=True)) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("""SELECT input_sha256,root_id FROM selected_imports
                             WHERE project_id=? AND session_id=? AND state='ready'""",
                          (f.project, f.sid)).fetchall() == [(original, f.base["id"])]
        outcomes = dict(db.execute("SELECT submission_id, outcome FROM selected_provider_calls"))
        assert len(outcomes) == messages + len(invalid)
        assert outcomes == {**{row["submission_id"]: "committed" for row in history_rows},
                            **{sid: "invalid" for sid in invalid}}
        assert db.execute("SELECT count(*) FROM pcb_trial_native_files").fetchone() == (len(saved),)
        assert db.execute("SELECT count(*) FROM pcb_trial_confirmations").fetchone() == (len(saved),)
        assert db.execute("SELECT count(*) FROM pcb_trial_artifacts").fetchone() == (4*len(saved),)
        edges = db.execute("""SELECT request_id, parent_request_id, parent_id, parent_manifest_sha256,
                                    parent_native_sha256, confirmation_id FROM rect_pocket_parents""").fetchall()
        # Resolve each frozen geometric edge independently. A question does
        # not add a generation and an answer never inherits the newest child.
        children = {}
        for record in [*questions, *saved]:
            item = record.item
            if origin := item.get("origin"):
                source, = [d for d in saved if d.origin == origin]
                assert source.item["message_id"] < item["message_id"]
                assert item["lineage"]["before_mm"] == source.case.after
                assert item["lineage"]["parent_id"] == source.origin["candidate_id"]
                children[item["request_id"]] = source
        assert len(children) == len(questions) + sum(bool(d.item.get("origin")) for d in saved)
        assert sorted(edges) == sorted((rid, parent.item["request_id"], parent.origin["candidate_id"],
                                        parent.origin["manifest_sha256"], parent.trusted.pin,
                                        parent.item["confirmation"]["confirmation_id"]) for rid, parent in children.items())
        for q in questions:
            assert q.ack in history_rows
            current = state(f, q.request_id)
            assert current["origin"] == q.payload["pcb_trial"]["origin"] == children[q.request_id].origin
            assert current["lineage"] == q.item["lineage"]
            assert "candidate" not in current and "confirmation" not in current
            if q.ack["id"] == history_rows[-1]["id"]:
                assert current == q.item
            else:
                assert current["status"] == "rejected" and current["reason"] == "stale_selection"
        for rid, parent in children.items():
            row, = [m for m in history_rows if m["pcb_trial"]["request_id"] == rid]
            trial = row["pcb_trial"]
            assert trial["origin"] == parent.origin and trial["root_message_id"] == parent.item["root_message_id"]
            reply = trial.get("reply_to")
            assert reply == state(f, rid)["reply_to"]
            if reply:
                h, = [q for q in questions if q.request_id == reply]
                assert children[reply] is parent and h.ack["id"] < row["id"]
                assert history_rows[history_rows.index(row)-1] == h.ack
                dialog_root = h.ack["id"]
            else:
                dialog_root = row["id"]
            assert db.execute("SELECT root_message_id,reply_to FROM pcb_trials WHERE request_id=?",
                              (rid,)).fetchone() == (dialog_root, reply)
        for doc in saved:
            rid = doc.item["request_id"]
            assert doc.proof["binding"]["input_sha256"] == original != doc.trusted.pin
            assert state(f, rid) == doc.item and digest(doc.path) == doc.trusted.pin
            assets(f, doc.item["candidate"])
            row, = db.execute("""SELECT candidate_id,manifest_sha256,manifest,sha256,content
                                FROM pcb_trial_native_files WHERE request_id=?""", (rid,))
            assert row == (doc.origin["candidate_id"], doc.origin["manifest_sha256"], doc.trusted.manifest,
                           doc.trusted.pin, doc.trusted.content)
            receipt, = db.execute("SELECT receipt FROM pcb_trial_confirmations WHERE request_id=?", (rid,)).fetchone()
            assert json.loads(receipt) == doc.item["confirmation"]
            assert doc.trusted.root_pin == pins["model.FCStd"]


def parents(browser, f, document, folder, token, endpoint, calls, peer, cases):
    upload = f.work.parent / "part.FCStd"
    shutil.copyfile(document, upload)
    original = digest(document)
    saved = []
    for i, case in enumerate(cases):
        peer.initial = case
        with tab(browser, f, conversation=Delivery) as chat:
            if i:
                expect(button(card(chat, saved[0].item), "已选定（私有）")).to_be_disabled(timeout=15000)
            else:
                expect(chat.page.get_by_text(HINT, exact=False)).to_be_visible()
            chat.settings(endpoint, token, A)
            if not i:
                _, receipt = chat.upload(upload)
                base = root_snapshot(f, case, receipt, upload)
                pins = root_files(f)
                root = base[2]
            else:
                open_original(chat.page, f.base)
            pick = chat.select_floor(case, root["pocket_floor_reference"])
            _, ask = chat.send(FIRST)
            assert chat.sent[0]["attachments"][0]["id"] == pick["id"]
            assert ask["status"] == "awaiting_input" and ask["missing"] == ["operand_mm"]
            row, item = chat.send(case.answer, reply=ask["request_id"])
            assert not item.get("origin") and item["decision"]["selection_id"] == case.selection
            assert item["lineage"] == dict(root_id=f.base["id"], parent_id=f.base["id"],
                                           before_mm=case.d, after_mm=case.after, step_mm=case.step, total_mm=case.step)
            trusted = original_child(f, item, case, root)
            saved.append(retain(chat, row, item, token, case, trusted, folder / f"root-child-{i}.FCStd", calls,
                                first=not i))
            assert root_snapshot(f, case, receipt, upload) == base
            assert digest(upload) == original == digest(document)
    assert calls == [(A+"/responses", "first"), (A+"/responses", "answer")] * len(cases)
    assert traffic(f, calls)[:3] == (2*len(cases),)*3
    stages = Counter(e["stage"] for e in native(f))
    assert stages["static_parse"] == stages["build_root"] == 1
    assert stages["edit"] == stages["verify"] == len(cases)
    assert all(a.item["message_id"] < b.item["message_id"] for a, b in zip(saved, saved[1:]))
    retained(f, saved, pins, len(calls))
    print("root and direct children", [c.case.after for c in saved], "local HTTPS", len(calls),
          "real native", dict(stages), flush=True)
    return saved, pins, root


def copy_store(f, data):
    assert not any(p.is_symlink() for p in f.c.data_dir.rglob("*"))
    shutil.copytree(f.c.data_dir, data)
    assert not any((data / n).exists() for n in ("producer", "trials", "receipt.json"))
    frozen = launcher.registered_root(data, f.project, f.sid)
    assert frozen == dict(preview_id=f.base["id"], source_commit_id=f.base["source_commit_id"],
                          input_revision=f.base["input_revision"], manifest_sha256=f.base["snapshot"]["manifest_sha256"])
    return frozen


def check_cut(f, parent, child):
    """Compare both downloaded BREP solids independently of the producer's report."""
    def shape(doc, directory):
        asset, = [a for a in doc.item["candidate"]["artifacts"] if a["name"] == "model.brep"]
        content = f.c.request("GET", asset["download_url"], raw=True, media_type=asset["media_type"])
        assert sha256(content).hexdigest() == asset["sha256"] == doc.version["identity"]["geometry_sha256"]
        path = directory / (doc.item["request_id"] + ".brep")
        path.write_bytes(content)
        body = cq.Shape.importBrep(str(path))
        assert len(body.Solids()) == 1 and body.isValid()
        case = doc.case
        assert abs(body.Volume() - (case.l*case.w*case.t - case.area*case.after)) < 1e-4
        return body
    with TemporaryDirectory() as tmp:
        before, after = (shape(doc, Path(tmp)) for doc in (parent, child))
        case = child.case
        assert case.d == parent.case.after and case.step > 0
        removed = before.cut(after)
        assert abs(removed.Volume() - case.area * case.step) < 1e-4
        assert after.cut(before).Volume() < 1e-4 and case.t - case.after >= 1
        assert len(removed.Solids()) == 1
        b = removed.BoundingBox()
        actual = [b.xmin, b.ymin, b.zmin, b.xmax, b.ymax, b.zmax]
        expected = [case.x, case.y, -case.after, case.x+case.dx, case.y+case.dy, -case.d]
        assert max(abs(a - b) for a, b in zip(actual, expected, strict=True)) < 1e-5
        print("independent BREP cut", case.d, "->", case.after, "removed mm3", round(removed.Volume(), 5),
              "volume", round(after.Volume(), 5), "bottom", case.t-case.after, flush=True)


def verify_child(f, parent, child, root, selection, reply):
    old, new = parent.version, child.version
    item = child.item
    assert item["origin"] == parent.origin and item["reply_to"] == reply
    assert item["candidate"]["floor_z_mm"] == -child.case.after
    assert new["identity"]["model_uid"] == old["identity"]["model_uid"]
    assert item["root_message_id"] == parent.item["root_message_id"]
    assert item["source_context"] == parent.item["source_context"]
    assert item["manifest_sha256"] == f.base["snapshot"]["manifest_sha256"]
    case = child.case
    original_depth = root["binding"]["dims100"][-1] / 100
    step = dict(before_mm=case.d, after_mm=case.after, step_mm=case.step, total_mm=case.after-original_depth)
    assert item["lineage"] == dict(root_id=f.base["id"], parent_id=parent.origin["candidate_id"], **step)
    assert item["decision"] == dict(kind="edit", op="add", driver_id="Pocket.Length", operand_mm=case.step,
                                    selection_id=selection)
    proof = child.proof
    mark = proof["mark"]
    assert proof["parent"] == mark["source_version"] == old
    assert proof["root_fcstd_sha256"] == parent.trusted.root_pin
    assert proof["binding"] == root["binding"] and proof["expected_old_mm"] == case.d
    assert proof["native_checks"] == dict(dependents=[], dims100=case.dims100)
    assert mark["origin"] == parent.origin and mark["scope"] == "preview_only"
    assert mark["root_version"] == dict(identity=f.base["cad_identity"],
                                        manifest_sha256=f.base["snapshot"]["manifest_sha256"],
                                        fcstd_sha256=root["root_fcstd_sha256"])
    assert json.loads(parent.trusted.manifest)["base_preview_id"] == parent.proof["parent"]["identity"]["preview_id"]
    assert "source_base_preview_id" not in json.dumps([item, proof])
    assert mark["root_id"] == f.base["cad_identity"]["preview_id"]
    assert mark["parent_id"] == old["identity"]["preview_id"]
    assert mark["inspection"] == parent.proof["mark"]["inspection"]
    assert all(mark[k] == v for k, v in step.items())
    pick = mark["selection"]
    assert pick["reference"] == parent.proof["pocket_floor_reference"] and pick["normal"] == [0, 0, 1]
    anchor = mark["inspection"]["anchor_mm"]
    assert abs(anchor[2]+original_depth) < 1e-5
    assert max(abs(a - b) for a, b in zip(pick["anchor_mm"], [*anchor[:2], -case.d], strict=True)) < 1e-5
    assert proof["pocket_floor_reference"]["preview_id"] == new["identity"]["preview_id"]
    assert json.loads(child.trusted.manifest)["base_preview_id"] == old["identity"]["preview_id"]
    snapshot = f.output / item["request_id"] / "candidate/snapshot"
    diff = read(snapshot / "diff/diff.json")
    assert diff["before"] == old["identity"] and diff["after"] == new["identity"]
    change, = diff["changes"]
    assert change["part_id"] == "Body" and change["regions"]["added"] is None
    assert abs(change["regions"]["removed"]["volume_mm3"] - case.area * case.step) < 1e-4
    section = read(snapshot / "section/section.json")
    assert section["identity"] == new["identity"] and section["status"] == "intersected"
    assert section["plane"]["origin"] == [0, case.cy, 0]
    floor, = [edge for edge in section["edges"] if all(
        abs(edge[key][2] + case.after) < 1e-5 for key in ("start_mm", "end_mm"))]
    assert floor["geometry_type"] == "LINE" and abs(floor["length_mm"]-case.dx) < 1e-5
    ends = sorted([floor["start_mm"], floor["end_mm"]])
    for (x, y, _), expected_x in zip(ends, [case.x, case.x+case.dx], strict=True):
        assert abs(x-expected_x) < 1e-5 and abs(y-case.cy) < 1e-5
    check_cut(f, parent, child)


def rejected(chat, parent, sibling, payload, calls):
    f = chat.fixture
    before, count = traffic(f, calls), len(f.c.request("GET", chat.path))
    # Neither a consumed question nor an origin alone can authorize a bare value.
    assert post(f.c, chat.path, dict(payload, submission_id=str(uuid4())), chat.grant)[0] == 409
    payload = deepcopy(payload)
    payload["pcb_trial"].pop("reply_to")
    code, error = post(f.c, chat.path, dict(payload, submission_id=str(uuid4())), chat.grant)
    assert code == 422 and error["error"]["code"] == "unsupported_selected_request", (code, error)
    payload["text"] = COMMAND
    remaining = parent.case.t - parent.case.after
    for text in (f"再深{remaining - 1 + .01:g}mm", f"再深{remaining:g}mm"):
        other = dict(payload, text=text, submission_id=str(uuid4()))
        code, error = post(f.c, chat.path, other, chat.grant)
        assert code == 422 and error["error"]["code"] == "outside_driver_range", (code, error)
    swapped = deepcopy(payload)
    swapped["submission_id"] = str(uuid4())
    swapped["pcb_trial"]["origin"]["manifest_sha256"] = sibling.origin["manifest_sha256"]
    assert post(f.c, chat.path, swapped, chat.grant)[0] == 409
    # A client cannot choose the upstream CAD version, even if the value is correct.
    forged = dict(payload, submission_id=str(uuid4()), pcb_trial=dict(
        payload["pcb_trial"], source_base_preview_id=parent.proof["parent"]["identity"]["preview_id"]))
    assert post(f.c, chat.path, forged, chat.grant)[0] == 422
    assert len(f.c.request("GET", chat.path)) == count
    after = traffic(f, calls)
    assert after == before
    print("consumed or missing question, over-depth, through, wrong sibling and client-supplied CAD base refused,"
          " new work 0", flush=True)


@dataclass(frozen=True)
class Turn:
    payload: dict
    ack: dict
    item: dict

    @property
    def request_id(self):
        return self.item["request_id"]

    def replay(self, f, grant=None):
        path = f.path + "/messages"
        assert post(f.c, path, self.payload, grant) == (200, self.ack)
        assert post(f.c, path, dict(self.payload, text="再深2mm"), grant)[0] == 409


def choose(chat, parent):
    target = button(card(chat, parent.item), "从此候选续改")
    expect(target).to_be_enabled()
    target.click()
    expect(target).to_have_attribute("aria-pressed", "true")


def submit(chat, calls, peer, text, *, reply=None):
    """Lose a real 201, measure before retry, then replay the frozen POST twice."""
    page, f, parent = chat.page, chat.fixture, peer.parent
    asking = text in QUESTIONS
    start = len(chat.sent)
    previous, outputs = traffic(f, calls), files(f.output)
    initial = Counter(e["stage"] for e in native(f))
    peer.expected = text
    draft = page.get_by_role("textbox", name="对话草稿")
    if reply:
        expect(draft).to_have_value(text)
    else:
        draft.fill(text)
    chat.lost, chat.drop = None, True
    button(page, "发送消息").click()
    retry = button(page, "重试上次发送")
    expect(retry).to_be_enabled(timeout=30000)
    payload, = chat.sent[start:]
    assert payload["text"] == text and not payload["attachments"] and "files" not in payload
    assert payload["source_context"] == parent.item["source_context"]
    trial = dict(project_id=f.project, origin=parent.origin, manifest_sha256=parent.item["manifest_sha256"])
    if reply:
        trial["reply_to"] = reply
    assert payload["pcb_trial"] == trial and chat.lost["submission_id"] == payload["submission_id"]
    receipt = chat.lost["pcb_trial"]
    assert receipt["origin"] == parent.origin and receipt.get("reply_to") == reply
    assert receipt["root_message_id"] == parent.item["root_message_id"]
    rid = str(UUID(receipt["request_id"]))
    item = state(f, rid)
    assert item["message_id"] == chat.lost["id"] and item["reply_to"] == reply
    assert item["origin"] == parent.origin and item["root_message_id"] == receipt["root_message_id"]
    assert item["source_context"] == parent.item["source_context"]
    assert item["manifest_sha256"] == parent.item["manifest_sha256"]
    after = traffic(f, calls)
    change = [a - b for a, b in zip(after, previous, strict=True)]
    stages = Counter(e["stage"] for e in native(f)) - initial
    assert calls[-1] == (A + "/responses", "first" if asking else "answer")
    assert len(calls) == len(peer.sizes) and peer.selection
    if asking:
        assert change == [1, 1, 0, 0] and files(f.output) == outputs
        assert item["status"] == "awaiting_input" and item["missing"] == ["operand_mm"]
        assert item["decision"] == ASK and item["question"] == QUESTION
        assert "candidate" not in item and "confirmation" not in item
        assert item["lineage"] == dict(root_id=f.base["id"], parent_id=parent.origin["candidate_id"],
                                       before_mm=parent.case.after, step_mm=None, after_mm=None, total_mm=None)
    else:
        assert item["status"] == "preview_only", (item.get("status"), item.get("reason"))
        assert change[:3] == [1, 1, 1]
        assert not stages["static_parse"] and not stages["build_root"]
        assert stages["restore"] == stages["reproject"] == stages["native_inspect"] == 1
        assert stages["freecad_process"] == stages["edit"] == stages["verify"] == 1
        assert stages["recompute"] == 3 and all(e["outcome"] == "ok" for e in native(f))
        outputs = files(f.output)
    turn = Turn(payload, chat.lost, item)
    with page.expect_response(lambda r: r.request.method == "POST" and r.url == f.c.url + chat.path) as event:
        retry.click()
    assert event.value.status == 200 and event.value.json() == turn.ack
    expect(button(page, "发送消息")).to_be_visible(timeout=30000)
    expect(draft).to_have_value("")
    if asking:
        row = page.locator(f"article.sent-message#user-message-{f.sid}-{turn.ack['id']}")
        expect(row).to_contain_text(QUESTION, timeout=15000)
        expect(row).to_contain_text(f"续改来源 · 候选槽深 {parent.case.after:g} mm · {parent.item['request_id'][:8]}")
        expect(row.locator("[data-trial-request]")).to_have_count(0)
        hint = page.locator("[data-trial-origin]")
        expect(hint).to_have_attribute("data-trial-origin", parent.item["request_id"])
        expect(hint).to_contain_text(f"正在补答 · 槽深 {parent.case.after:g} mm")
        expect(row.get_by_role("button", name="下载 FCStd")).to_have_count(0)
        expect(row.get_by_role("button", name="确认此候选")).to_have_count(0)
    else:
        expect(card(chat, item)).to_be_visible(timeout=15000)
    assert chat.sent[start:] == [payload, payload]
    turn.replay(f, chat.grant)
    assert state(f, rid) == item and traffic(f, calls) == after and files(f.output) == outputs
    print("ordinary Send", "question" if asking else "answer" if reply else "direct", rid,
          "HTTPS body bytes", peer.sizes[-1], "HTTPS, proposals, API projections, events", change,
          dict(stages), "UI retry and direct replay 200, new work 0", flush=True)
    return turn


def changed_generation(chat, old, calls):
    """The old request has a receipt, but its unfinished question is not a fresh grant."""
    f = chat.fixture
    before, previous = traffic(f, calls), f.c.request("GET", chat.path)
    old.replay(f, chat.grant)
    answer = dict(old.payload, text=ANSWER, submission_id=str(uuid4()),
                  pcb_trial=dict(old.payload["pcb_trial"], reply_to=old.request_id))
    code, error = post(f.c, chat.path, answer, chat.grant)
    assert code == 409 and error["error"]["code"] == "provider_changed", (code, error)
    assert traffic(f, calls) == before and not files(f.output) and f.c.request("GET", chat.path) == previous
    print("cold replay 200, new answer across settings generations refused 409 provider_changed, new work 0")


def blocked_sibling(chat, calls, parent, sibling, answer):
    page, f = chat.page, chat.fixture
    before, posts = traffic(f, calls), len(chat.sent)
    previous = f.c.request("GET", chat.path)
    draft = page.get_by_role("textbox", name="对话草稿")
    area = page.locator(".conversation-draft")
    expect(area).to_contain_text(f"{parent.case.after:g} mm")
    expect(area).to_contain_text(parent.item["request_id"][:8])
    draft.fill(answer)
    button(card(chat, sibling.item), "查看此候选").click()
    dialog = page.get_by_role("dialog", name="只读试算候选")
    expect(dialog.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=15000)
    expect(dialog.locator(".model-canvas")).to_have_attribute("data-preview-id", sibling.origin["candidate_id"])
    button(dialog, "关闭候选").click()
    for switched in (False, True):
        if switched:
            choose(chat, sibling)
        expect(draft).to_have_value(answer)
        expect(area.locator("[data-pocket-question]")).to_contain_text("选回")
        button(page, "发送消息").click()
        expect(area.get_by_role("alert")).to_contain_text(f"这条追问针对 {parent.case.after:g} mm 候选，请选回")
        expect(draft).to_have_value(answer)
        assert len(chat.sent) == posts and f.c.request("GET", chat.path) == previous and traffic(f, calls) == before
    choose(chat, parent)
    expect(draft).to_have_value(answer)
    expect(area.locator("[data-trial-origin]")).to_have_attribute("data-trial-origin", parent.item["request_id"])
    expect(area.locator("[data-trial-origin]")).to_contain_text("正在补答")
    expect(button(page, "发送消息")).to_be_enabled()
    assert len(chat.sent) == posts and f.c.request("GET", chat.path) == previous and traffic(f, calls) == before
    print("sibling view and selection both blocked a bare answer, 0 messages, draft kept on return", flush=True)


def review_edit(chat, edit, peer, token, target, calls, root, reply):
    f, parent = chat.fixture, peer.parent
    after, outputs = traffic(f, calls), files(f.output)
    row = chat.page.locator(f"article.sent-message#user-message-{f.sid}-{edit.ack['id']}")
    base = parent.case
    case = Case((base.l, base.w, base.t, base.x, base.y, base.dx, base.dy, base.after),
                AMOUNTS[edit.payload["text"]])
    case.selection = peer.selection
    trusted = generated_file(f, edit.item, case, root, parent.version)
    child = retain(chat, row, edit.item, token, case, trusted, target, calls)
    verify_child(f, parent, child, root, peer.selection, reply)
    expect(button(card(chat, child.item), "从此候选续改")).to_be_enabled(timeout=15000)
    assert traffic(f, calls) == after and files(f.output) == outputs
    return child


def wrong_answers(chat, calls, peer, question, answer):
    """Challenge the actual admission path without consuming the pending question."""
    f = chat.fixture
    previous = f.c.request("GET", chat.path)
    outputs = files(f.output)
    old = peer.parent.item["decision"]["selection_id"]
    assert old != peer.selection and peer.parent.case.after == 7 and answer == HALF
    rejected_ids = []
    peer.expected = answer
    for wrong in ({"operand_mm": 3.5}, {"operand_mm": 7.5}, {"operand_mm": 5}, {"selection_id": old}):
        before = traffic(f, calls)
        peer.bad_proposal = wrong
        data = dict(question.payload, text=answer, submission_id=str(uuid4()),
                    pcb_trial=dict(question.payload["pcb_trial"], reply_to=question.request_id))
        code, body = post(f.c, chat.path, data, chat.grant)
        assert code == 422 and body["error"]["code"] == "invalid_selected_decision", (code, body)
        peer.bad_proposal = None
        assert post(f.c, chat.path, data, chat.grant) == (code, body)
        assert [a-b for a, b in zip(traffic(f, calls), before, strict=True)] == [1, 1, 0, 0]
        assert state(f, question.request_id) == question.item and f.c.request("GET", chat.path) == previous
        assert files(f.output) == outputs
        rejected_ids.append(data["submission_id"])
    print("rejected model total, target, through and stale handle, HTTPS bytes", peer.sizes[-len(rejected_ids):],
          "retries, projections and native edits 0", flush=True)
    return rejected_ids


def continue_from(browser, f, target, token, endpoint, calls, peer, saved, pins, root, questions,
                  *, parent, dialogue=None, stop_after_question=False, obsolete=None, invalid=None):
    peer.parent = parent
    previous = traffic(f, calls)
    messages = len(f.c.request("GET", f.path + "/messages"))
    with tab(browser, f, conversation=Delivery) as chat:
        page = chat.page
        expect(button(card(chat, parent.item), "已选定（私有）")).to_be_disabled(timeout=15000)
        chat.settings(endpoint, token, A)
        open_original(page, f.base)
        if obsolete:
            changed_generation(chat, obsolete, calls)
        choose(chat, parent)
        for doc in saved:
            if doc is not parent:
                expect(button(card(chat, doc.item), "从此候选续改")).to_have_attribute("aria-pressed", "false")
        assert not chat.native_requests and not chat.sent and traffic(f, calls) == previous
        reply = None
        if dialogue:
            prompt, answer = dialogue
            question = submit(chat, calls, peer, prompt)
            assert all(q.request_id != question.request_id for q in questions)
            questions.append(question)
            retained(f, saved, pins, messages+1, questions)
            if stop_after_question:
                return None  # Stop with a real unanswered question, then discard the host.
            blocked_sibling(chat, calls, parent, saved[1], answer)
            if invalid is not None:
                invalid.extend(wrong_answers(chat, calls, peer, question, answer))
            reply = question.request_id
        edit = submit(chat, calls, peer, answer if reply else COMMAND, reply=reply)
        if reply:
            assert edit.payload["submission_id"] != question.payload["submission_id"]
            assert edit.ack["id"] > question.ack["id"]
            assert f.c.request("GET", chat.path)[-2:] == [question.ack, edit.ack]
        outputs = files(f.output)
        child = review_edit(chat, edit, peer, token, target, calls, root, reply)
        if reply:
            rejected(chat, parent, saved[1], edit.payload, calls)
        saved.append(child)
        retained(f, saved, pins, messages+1+int(bool(reply)), questions, invalid or ())
        assert files(f.output) == outputs
        return edit


def sibling_control(browser, f, folder, token, endpoint, calls, peer, saved, pins, root, questions):
    """A complete new command on S must not consume a pending P answer."""
    parent, sibling, first = saved
    messages = len(f.c.request("GET", f.path + "/messages"))
    old_selection, peer.selection = peer.selection, None
    original = files(f.output)
    with tab(browser, f, conversation=Delivery) as chat:
        page = chat.page
        expect(button(card(chat, first.item), "已选定（私有）")).to_be_disabled(timeout=15000)
        chat.settings(endpoint, token, A)
        open_original(page, f.base)
        choose(chat, parent)
        question = submit(chat, calls, peer, REQUEST)
        questions.append(question)
        assert peer.selection != old_selection
        pending, peer.selection = peer.selection, None
        choose(chat, sibling)
        peer.parent = sibling
        edit = submit(chat, calls, peer, COMMAND)
        assert peer.selection not in (old_selection, pending)
        assert "reply_to" not in edit.ack["pcb_trial"]
        child = review_edit(chat, edit, peer, token, folder/"S-child.FCStd", calls, root, None)
        assert child.case.after == 6.5 and child.item["root_message_id"] != first.item["root_message_id"]
        saved.append(child)
        retained(f, saved, pins, messages+2, questions)
        assert original.items() <= files(f.output).items()
        assert state(f, question.request_id)["reason"] == "stale_selection"
        expect(button(page, "补答此试算")).to_have_count(0)
        print("explicit fresh S command, no reply_to, pending P expired, earlier Q unchanged, body bytes",
              peer.sizes[-2:], flush=True)
        return edit


def refused_start(args, data, old, work, access):
    # Wrong owner, unsafe paths and a second writer must fail before creating output.
    opts = dict(api_bin=args.api_bin, web_dir=args.web_dir, work_dir=work, data_dir=data,
                project_id=old.project, session_id=old.sid, provider_access_file=access)

    def refused(reason, **changes):
        try:
            with launcher.resume_pocket(**{**opts, **changes}):
                raise AssertionError("Unexpected launcher admission")
        except ValueError as error:
            assert reason in str(error), error
        assert not work.exists()

    with launcher.single_owner(data):
        refused("正在使用")
    refused("没有", project_id=str(uuid4()))
    refused("没有", session_id=str(uuid4()))
    refused("分开", work_dir=data/"trials")
    assert not (data/"trials").exists()
    link = work.parent/"unsafe-link"
    link.symlink_to(data, target_is_directory=True)
    refused("分开", data_dir=link)
    print("wrong project/session, overlap, symlink, concurrent launcher refused before new output")


@contextmanager
def resumed(args, folder, data, old, access, root):
    options = ["--resume-pocket", str(data), "--project-id", old.project, "--session-id", old.sid]
    with pocket_launcher(args, folder, access, options) as (f, receipt):
        assert receipt["schema"] == "selected-cad-resume/v1"
        assert f.project == old.project and f.sid == old.sid and all(receipt[k] == v for k, v in root.items())
        launcher.verify_resume(f.c.url, receipt)
        f.c.data_dir, f.base, f.output = data, old.base, f.work/"resume/trials"
        assert not files(f.output) and not (f.work/"producer").exists() and not (f.work/"data").exists()
        assert not native(f) and traffic(f, [])[:3] == (0, 0, 0)
        yield f


def recover_choice(browser, f, token, endpoint, calls, saved, edit, folder):
    """Reopen the exact 7 mm child from SQLite while a newer 6.5 mm branch exists."""
    chosen, = [doc for doc in saved if doc.item["request_id"] == edit.request_id]
    assert chosen.case.after == 7 and chosen.item["origin"] == saved[0].origin
    assert saved[-1].case.after == 6.5 and saved[-1].item["origin"] == saved[1].origin
    assert saved[-1].item["message_id"] > chosen.item["message_id"]
    with tab(browser, f, conversation=Delivery) as chat:
        block = card(chat, chosen.item)
        expect(button(block, "已选定（私有）")).to_be_disabled(timeout=15000)
        chat.settings(endpoint, token, A)
        edit.replay(f, chat.grant)
        assert not chat.sent and not chat.native_requests
        path = folder/"Q-cold.FCStd"
        save_download(chat, block, chosen.item, token, chosen.trusted, path)
        assert digest(path) == digest(chosen.path) == chosen.trusted.pin
    assert traffic(f, calls) == (0, 0, 0, 0) and not files(f.output)
    print("fresh host, exact older parent", edit.request_id, "native SHA", chosen.trusted.pin,
          "replay and download 0 calls, 0 CAD", flush=True)
    return chosen


def historical(browser, f, token, saved, folder):
    # Load the youngest first. Then explicitly fetch the older parent.
    for doc in reversed(saved):
        with tab(browser, f, conversation=Delivery) as chat:
            block = card(chat, doc.item)
            expect(button(block, "已选定（私有）")).to_be_disabled(timeout=15000)
            expect(block.get_by_role("button", name="下载 FCStd", disabled=False)).to_have_count(0)
            expect(block.get_by_role("button", name="从此候选续改", disabled=False)).to_have_count(0)
            unlock_history(chat.page, token)
            target = folder / (doc.item["request_id"]+".FCStd")
            save_download(chat, block, doc.item, token, doc.trusted, target)
            assert not chat.sent and target.read_bytes() == doc.path.read_bytes()
            other = saved[-1] if doc is saved[0] else saved[0]
            body = dict(project_id=f.project, candidate_id=doc.origin["candidate_id"],
                        manifest_sha256=doc.origin["manifest_sha256"], native_sha256=doc.trusted.pin,
                        confirmation_id=other.item["confirmation"]["confirmation_id"])
            denied(f, trial_path(f, doc.item)+"/native-download", 409, body=body, token=token)
        independent(target, doc.trusted, doc.case)


def run(args, browser, document, folder, cases, *, cold):
    folder.mkdir(mode=0o700)
    source_pin = digest(document)
    data = folder/"retained/data"
    questions, controls, invalid, sizes = [], [], [], []
    with TemporaryDirectory() as source:
        live = Path(source)
        token = access_file(live)
        peer = Peer()
        with loopback(live, peer, audit_selected=peer.audit) as (endpoint, calls, _, _), \
                empty_session(args, live, token, continuation=True) as f:
            saved, pins, proof = parents(browser, f, document, folder, token.read_text(), endpoint, calls, peer, cases)
            assert len(peer.sizes) == len(calls)
            print("root turns HTTPS body bytes", peer.sizes, flush=True)
            assert f.c.request("GET", f.path)["selected_pocket_continuation"] == "live-v1"
            if not cold:
                edit = continue_from(browser, f, folder/"Q.FCStd", token.read_text(), endpoint, calls, peer,
                                     saved, pins, proof, questions, parent=saved[0])
            sizes.extend(peer.sizes)
        assert digest(live / "part.FCStd") == source_pin
        frozen = copy_store(f, data)
    assert not live.exists() and digest(document) == source_pin
    if cold:
        initial_selection = None
        for generation in range(2):
            with TemporaryDirectory() as scratch:
                new = Path(scratch)
                access = access_file(new)
                if generation == 0:
                    refused_start(args, data, f, new/"fresh", access)
                peer = Peer()
                with loopback(new, peer, audit_selected=peer.audit) as (endpoint, calls, _, _), \
                        resumed(args, new, data, f, access, frozen) as active:
                    assert not calls
                    retained(active, saved, pins, 2*len(cases)+generation, questions)
                    edit = continue_from(browser, active, folder/"Q.FCStd", access.read_text(), endpoint, calls, peer,
                                         saved, pins, proof, questions, parent=saved[0], dialogue=(REQUEST, ANSWER),
                                         stop_after_question=generation == 0, obsolete=questions[0] if generation else None)
                    assert calls == [(A+"/responses", "first")] + [(A+"/responses", "answer")] * generation
                    if generation == 0:
                        assert edit is None and not files(active.output)
                        initial_selection = peer.selection
                    else:
                        assert edit and peer.selection != initial_selection
                        print("new question, fresh scope, same binding for its answer, body bytes",
                              peer.sizes, "total", sum(peer.sizes), flush=True)
                        controls.append(sibling_control(browser, active, folder, access.read_text(), endpoint,
                                                        calls, peer, saved, pins, proof, questions))
                        assert calls == [(A+"/responses", "first"), (A+"/responses", "answer")] * 2
                    sizes.extend(peer.sizes)
            assert not new.exists()
        # Q and the newer sibling were built in the now discarded directory.
        # The fresh host can only get Q's bytes from the API archive.
        with TemporaryDirectory() as scratch:
            new = Path(scratch)
            access = access_file(new)
            peer = Peer()
            with loopback(new, peer, audit_selected=peer.audit) as (endpoint, calls, _, _), \
                    resumed(args, new, data, f, access, frozen) as active:
                retained(active, saved, pins, 2*len(cases)+len(questions)+1+len(controls), questions)
                chosen = recover_choice(browser, active, access.read_text(), endpoint, calls, saved, edit, folder)
                last = continue_from(browser, active, folder/"T.FCStd", access.read_text(), endpoint, calls, peer,
                                     saved, pins, proof, questions, parent=chosen, dialogue=(MORE, HALF), invalid=invalid)
                controls.append(last)
                assert last.item["lineage"] == dict(root_id=f.base["id"], parent_id=chosen.origin["candidate_id"],
                                                    before_mm=7, step_mm=.5, after_mm=7.5, total_mm=3.5)
                assert len(invalid) == 4 and len(set(invalid)) == len(invalid)
                assert calls == [(A+"/responses", "first")] + [(A+"/responses", "answer")] * (len(invalid)+1)
                assert traffic(active, calls)[:3] == (len(calls), len(calls), 1)
                assert len(peer.sizes) == len(calls)
                sizes.extend(peer.sizes)
                print("Q -> T HTTPS bytes", [peer.sizes[0], peer.sizes[-1]], "negative bytes", peer.sizes[1:-1],
                      "total", sum(peer.sizes), "native", dict(Counter(e["stage"] for e in native(active))), flush=True)
        assert not new.exists()
    # No live producer, temporary work, configured model or old access file.
    assert launcher.registered_root(data, f.project, f.sid) == frozen
    key = access_file(data.parent)
    messages = 2*len(cases)+len(questions)+1+len(controls)
    assert len(sizes) == messages + len(invalid)
    with history(args, f, data, key) as (old, session):
        assert not session.get("selected_pocket_continuation") and session.get("selected_native_available") is True
        retained(old, saved, pins, messages, questions, invalid)
        for turn in reversed([*questions, edit, *controls]):
            turn.replay(old)
        assert post(old.c, old.path+"/messages", dict(edit.payload, submission_id=str(uuid4())))[0] == 409
        historical(browser, old, key.read_text(), saved, folder)
        retained(old, saved, pins, messages, questions, invalid)
        print("history-only replay count", len(questions)+1+len(controls), "unchanged", counts(old.c), flush=True)
    assert digest(document) == source_pin
    print("chain verified", json.dumps(dict(cold=cold, project=f.project, session=f.sid, source=source_pin,
          root=frozen, root_native=pins["model.FCStd"], https_body_bytes=sizes, https_total=sum(sizes),
          invalid_proposals=len(invalid), candidates=[
              dict(**d.origin, confirmation=d.item["confirmation"]["confirmation_id"],
                   native_sha256=d.trusted.pin, lineage=d.item["lineage"],
                   assets={a["name"]:a["sha256"] for a in d.item["candidate"]["artifacts"]})
              for d in saved]), sort_keys=True), flush=True)


def main():
    if not __debug__:
        raise RuntimeError("Assertions required")
    args = arguments(__doc__)
    with TemporaryDirectory() as tmp, chromium() as browser:
        folder = Path(tmp)
        alpha, beta = make_documents(folder/"inputs")
        run(args, browser, alpha, folder/"alpha", [Case(ALPHA, 2), Case(ALPHA, 1.5)], cold=True)
        run(args, browser, beta, folder/"beta", [Case(BETA, 1.5)], cold=False)
    print("PASS: repeated confirmed edits, cold replay, independent branch, native delivery, no formal changes")


if __name__ == "__main__":
    main()

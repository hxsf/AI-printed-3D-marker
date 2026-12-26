"""Create a centred blind pocket through ordinary Send. No file, seed or API stub.

Production launcher, browser, API, private host and FreeCAD. Only the HTTPS
Responses endpoint is local scripted test input. Never use a personal Key.
"""
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID, uuid4

from playwright.sync_api import expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_samples.snapshot import digest
from freecad_pcb import files, read
from pcb_browser_journey import button
from pcb_chat_http import counts, post
from selected_cad_browser import tab
from selected_continuation_browser import choose, retain, root_files, verify_child
from selected_import_browser import Case, empty_session, native, pocket_launcher, traffic, verify_geometry
from selected_import_web import HINT
from selected_local import SCRIPT, arguments, chromium, launcher
from selected_local_browser import QUESTION
from selected_native_browser import Delivery, access_file, assets, generated_file, independent, original_child
from selected_responses_browser import A, FIRST
from selected_responses_wire import ASK, loopback

SHORT = "做一块长84毫米、宽54毫米、厚13毫米的板，顶面居中开一个长26毫米、宽18毫米的矩形盲槽。"
FULL = "做一块板，板长72.5毫米，板宽43.5毫米，板厚9.5毫米，顶面居中开一个矩形盲槽，槽长20.5毫米，槽宽13.5毫米，槽深2.75毫米。"
OFFSET = FULL.replace("顶面居中", "顶面") + "不要居中，槽沿板长方向相对中心偏 3 mm。"
ANSWER, NEXT = "4 毫米", "再深0.5mm"
ALPHA = (84, 54, 13, 29, 18, 26, 18, 4)
BETA = (72.5, 43.5, 9.5, 26, 15, 20.5, 13.5, 2.75)
FIELDS = ("stock_length_mm", "stock_width_mm", "stock_thickness_mm",
          "pocket_length_mm", "pocket_width_mm", "pocket_depth_mm")
EMPTY = dict(base_preview_id=None, source_commit_id=None, expected_input_revision=0)
KIND = "rect-pocket-create-v1"
CHAIN = "662863474efd8eeb87a2077aa55dc9ead20cf2c634dad6c06c725a5bf8401ac0"


def check_options(args, folder):
    work = folder / "refused"
    common = [sys.executable, "-B", str(SCRIPT), "--api-bin", str(args.api_bin), "--web-dir", str(args.web_dir),
              "--work-dir", str(work), "--create-pocket"]
    valid = ["--responses", "--provider-access-file", str(access_file(folder))]
    for extra in (["--demo"], ["--responses"], valid + ["--import-pocket"], valid + ["--continue-pocket"],
                  valid + ["--resume-pocket", str(folder)], valid + ["--project-id", "other"],
                  valid + ["--session-id", "other"], valid + ["--file", "input.FCStd"]):
        refused = subprocess.run(common + extra, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        assert refused.returncode == 2 and not work.exists()


class Peer:
    def __init__(self, dims):
        self.case = Case(dims, 1.5 if dims == ALPHA else .75)
        self.fields = dict(zip(FIELDS, (*dims[:3], *dims[5:]), strict=True))
        self.creation = [SHORT, ANSWER] if dims == ALPHA else [FULL]
        self.create_bytes, self.edit_bytes = [], []
        self.parent = None
        self.selection = None

    def audit_create(self, data, schema, instructions, body_bytes):
        expected = self.creation[len(self.create_bytes)]
        answer = expected == ANSWER
        assert data == dict(schema="rect-pocket-create-input/v1", text=expected,
                            known_mm={k: self.fields[k] for k in FIELDS[:-1]} if answer else {},
                            pending=["pocket_depth_mm"] if answer else [])
        assert type(body_bytes) is int and body_bytes > 0
        self.create_bytes.append(body_bytes)

    def audit_selected(self, data, schema, instructions, body_bytes):
        assert type(body_bytes) is int and body_bytes > 0
        self.edit_bytes.append(body_bytes)

    def __call__(self, data, schema, waiting, release):
        if data["schema"] == "rect-pocket-create-input/v1":
            if data["text"] == SHORT:
                return dict(kind="ask", missing=["pocket_depth_mm"])
            return dict(kind="create", dimensions=self.fields)
        assert data["schema"] == "selected-cad-input/v1"
        if self.parent is None:
            return self.case.proposal(data, schema, waiting, release)
        old = self.parent.case.after
        assert data["text"] == NEXT and data["pending"] == ["operand_mm"] and data["feature"] == "Pocket"
        assert data["driver"] == dict(driver_id="Pocket.Length", current_mm=old, range_mm=[old, self.case.t-1],
                                      resolution_mm=.01, ops=["add"], frame="assembly", axis="Z", effect_sign=-1)
        assert self.selection is None and data["selection_id"] != self.case.selection
        self.selection = data["selection_id"]
        return dict(kind="edit", op="add", selection_id=self.selection, driver_id="Pocket.Length", operand_mm=.5)


class BlankChat(Delivery):
    def __init__(self, page, f):
        self.puts = 0
        super().__init__(page, f)

    def observe(self, request):
        if request.method == "PUT":
            self.puts += 1
        super().observe(request)


def refuse_offset(chat, calls):
    """All six dimensions are present. A displaced slot would have the same volume."""
    page, f = chat.page, chat.fixture
    draft = page.get_by_role("textbox", name="对话草稿")
    draft.fill(OFFSET)
    with page.expect_response(lambda r: r.request.method == "POST" and r.url == f.c.url + chat.path) as event:
        button(page, "发送消息").click()
    response = event.value
    assert response.status == 422 and response.request.post_data_json["text"] == OFFSET
    error = response.json()["error"]
    assert error["code"] == "unsupported_selected_request" and "暂不支持偏移" in error["message"]
    expect(page.locator(".compose-status[role=alert]")).to_contain_text("暂不支持偏移")
    expect(draft).to_have_value(OFFSET)
    ledger(f, messages=0, roots=0, trials=0, saved=[])
    assert not f.source.parent.exists() and not f.output.exists() and not chat.puts
    assert traffic(f, calls) == (0, 0, 0, 0)
    print("off-centre 3 mm refused before proposal and CAD, draft retained")


def create(chat, text, calls, *, reply=None, drop=False):
    """Only the first successful root response is dropped, after a real 201."""
    page, f = chat.page, chat.fixture
    start = len(chat.sent)
    before = traffic(f, calls)
    draft = page.get_by_role("textbox", name="对话草稿")
    draft.fill(text)
    send = button(page, "发送消息")
    if drop:
        chat.drop = True
        send.click()
        retry = button(page, "重试上次发送")
        expect(retry).to_be_enabled(timeout=65000)
        ack = chat.lost
        assert ack and ack["source_dispatch"]["action"] == "ready"
    else:
        with page.expect_response(lambda r: r.request.method == "POST" and r.url == f.c.url + chat.path,
                                  timeout=65000) as event:
            send.click()
        assert event.value.status == 201, event.value.status
        ack = event.value.json()
    body, = chat.sent[start:]
    target = {"project_id": f.project}
    if reply:
        target["reply_to"] = reply
    assert body == dict(submission_id=str(UUID(body["submission_id"])), text=text, attachments=[],
                        source_context=EMPTY, pocket_create=target)
    assert ack["session_id"] == f.sid and ack["submission_id"] == body["submission_id"]
    assert ack["text"] == text and ack["source_context"] == EMPTY and "pcb_trial" not in ack
    dispatch = ack["source_dispatch"]
    rid = str(UUID(dispatch["request_id"]))
    scope = dict(status="pocket_create", project_id=f.project, reply_to=reply, request_id=rid)
    if text == SHORT:
        assert dispatch == dict(**scope, action="ask", missing=["pocket_depth_mm"], question="请补充槽深（毫米）。")
    else:
        assert dispatch == dict(**scope, action="ready", attempt_id=str(UUID(dispatch["attempt_id"])),
                                selected_root=dispatch["selected_root"])
    done = traffic(f, calls)
    assert done[0] == before[0] + 1 and calls[-1] == (A + "/responses", "create-answer" if reply else "create")
    history = f.c.request("GET", chat.path)
    assert history[-1] == ack and len(history) == len(calls)
    current = files(f.source)
    if drop:
        retry.click()
        expect(send).to_be_visible(timeout=30000)
        assert chat.sent[start:] in ([body], [body, body])
    expect(draft).to_have_value("")
    row = page.locator(f"article.sent-message#user-message-{f.sid}-{ack['id']}")
    expect(row).to_have_count(1)
    if text == SHORT:
        expect(row).to_contain_text(dispatch["question"])
    headers = {**chat.grant, "Origin": f.c.url}
    assert post(f.c, chat.path, body, headers) == (200, ack)
    assert post(f.c, chat.path, dict(body, text=text + "。"), headers)[0] == 409
    assert f.c.request("GET", chat.path) == history and done == traffic(f, calls) and files(f.source) == current
    print("creation", dispatch["action"], rid, "lost 201" if drop else "201",
          "UI resend POSTs", len(chat.sent)-start-1, "direct replay 200, conflict 409, additional work 0")
    return row, dispatch


def ledger(f, *, messages, roots, trials, saved):
    assert counts(f.c) == dict(attempts=roots, previews=roots, remote_worker_jobs=0, model_approvals=0,
                               slice_jobs=0, print_queue=0)
    history = f.c.request("GET", f.path + "/messages")
    assert len(history) == messages
    with closing(sqlite3.connect((f.c.data_dir / "state.sqlite3").as_uri()+"?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT state FROM selected_imports").fetchall() == [("ready",)] * roots
        assert dict(db.execute("SELECT submission_id, outcome FROM selected_provider_calls")) == {
            m["submission_id"]: "committed" for m in history}
        assert db.execute("SELECT count(*) FROM pcb_trials").fetchone() == (trials,)
        assert db.execute("SELECT count(*) FROM pcb_trial_confirmations").fetchone() == (len(saved),)
        assert db.execute("SELECT count(*) FROM pcb_trial_artifacts").fetchone() == (4*len(saved),)
        stored = db.execute("SELECT request_id, candidate_id, manifest_sha256, sha256, content"
                            " FROM pcb_trial_native_files").fetchall()
        assert sorted(stored) == sorted((d.item["request_id"], d.origin["candidate_id"],
                                         d.origin["manifest_sha256"], d.trusted.pin, d.path.read_bytes()) for d in saved)

def root_evidence(f, dispatch, case):
    state = f.c.request("GET", f.path)
    base, = f.c.request("GET", f.path + "/previews")
    root = dispatch["selected_root"]
    assert state["selected_root"] == root and not state.get("selected_create_available")
    assert not state.get("selected_import_available") and state["selected_native_available"] is True
    assert state["selected_pocket_continuation"] == "live-v1" and state["selected_agent_mode"] == "responses-v1"
    assert state["current_attempt_id"] == base["attempt_id"] == dispatch["attempt_id"]
    assert state["current_preview_id"] == base["id"] == root["preview_id"]
    assert state["input_revision"] == base["input_revision"] == root["input_revision"] == 1
    assert base["session_id"] == f.sid and base["base_preview_id"] is None and base["binding_status"] == "bound"
    assert root["kind"] == root["cad_identity"]["version"] == "rect-pocket-v1"
    assert base["cad_identity"] == root["cad_identity"]
    assert root["cad_identity"]["model_uid"] == "local-pocket-" + dispatch["request_id"]
    src = f.c.request("GET", "/v1/previews/" + base["id"] + "/source-version")["source"]
    assert src["parent_commit_id"] is None and src["source_commit_id"] == root["source_commit_id"] == base["source_commit_id"]
    assert root["depth_mm"] == case.d and root["max_depth_mm"] == case.t - 1
    assert abs(root["floor_area_mm2"] - case.area) < 1e-5
    f.base = base
    pins = root_files(f)
    snapshot = f.source / "snapshot"
    assert pins["manifest.json"] == root["manifest_sha256"] == digest(snapshot / "manifest.json")
    assert pins["model.brep"] == root["cad_identity"]["geometry_sha256"]
    required = {"model.FCStd", "model.brep", "model.glb", "model.stl", "geometry-index.json"}
    entries = {a["name"]: a for a in base["snapshot"]["artifacts"]}
    assert required <= entries.keys()
    # The primary STL lives in previews.stl. All other assets are snapshot_artifacts.
    prefix = "/v1/previews/" + base["id"] + "/"
    stl = f.c.request("GET", prefix + "model.stl", raw=True, media_type="model/stl")
    pins["model.stl"] = sha256(stl).hexdigest()
    for name in required:
        entry = entries[name]
        assert entry["download_url"] == prefix + (name if name == "model.stl" else "artifacts/" + name)
        assert pins[name] == entry["sha256"] == digest(snapshot / name)
        assert entry["byte_length"] == (snapshot / name).stat().st_size > 0
    proof = read(snapshot / "provenance.json")
    spec = sha256(json.dumps([KIND, case.dims100], separators=(",", ":")).encode("ascii")).hexdigest()
    assert proof["binding"] == dict(kind=root["kind"], dims100=case.dims100, chain_sha256=CHAIN, input_sha256=spec)
    assert proof["parent"] is None and proof["mark"] is None
    assert root["input_sha256"] == spec != proof["root_fcstd_sha256"] == pins["model.FCStd"]
    return pins, files(f.source), src, proof


def download_root(chat, row, folder, pins):
    f, page = chat.fixture, chat.page
    focus = page.locator(".editor-pane[data-focused]")
    expect(focus.locator(".model-canvas")).to_have_attribute("data-preview-id", f.base["id"])
    expect(focus.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=20000)
    assert not chat.native_requests
    path = "/v1/previews/" + f.base["id"] + "/artifacts/model.FCStd"
    with page.expect_download() as event:
        row.get_by_text("下载根件 FCStd", exact=True).click()
    assert chat.native_requests == [("GET", f.c.url + path)]
    assert event.value.suggested_filename == "root-" + f.base["id"] + ".FCStd"
    target = folder / "root.FCStd"
    event.value.save_as(target)
    trusted = SimpleNamespace(content=(f.source / "snapshot/model.FCStd").read_bytes(), pin=pins["model.FCStd"])
    assert digest(target) == trusted.pin and target.read_bytes() == trusted.content
    chat.native_requests.clear()  # Next transfer must be the candidate-specific POST.
    print("browser root", f.base["id"], trusted.pin, "verified against snapshot and host")
    return target, trusted


def edit(chat, peer, calls, token, folder, proof, *, continue_from_child):
    f, case = chat.fixture, peer.case
    picked = chat.select_floor(case, proof["pocket_floor_reference"])
    stages = native(f)
    row, ask = chat.send(FIRST)
    assert chat.sent[-1]["attachments"][0]["id"] == picked["id"]
    assert ask["status"] == "awaiting_input" and ask["decision"] == ASK and "candidate" not in ask
    expect(row).to_contain_text(QUESTION)
    assert native(f) == stages and not f.output.exists()
    row, result = chat.send(case.answer, reply=ask["request_id"])
    assert not result.get("origin") and result["decision"]["selection_id"] == case.selection
    verify_geometry(f, case, result, proof)
    trusted = original_child(f, result, case, proof)
    parent = retain(chat, row, result, token, case, trusted, folder / "P.FCStd", calls)
    if not continue_from_child:
        return [parent]
    chat.native_requests.clear()  # retain checked P's sole request and downloaded bytes.
    choose(chat, parent)
    peer.parent = parent
    row, result = chat.send(NEXT, source=parent.origin)
    next_case = Case((case.l, case.w, case.t, case.x, case.y, case.dx, case.dy, case.after), .5)
    trusted = generated_file(f, result, next_case, proof, parent.version)
    child = retain(chat, row, result, token, next_case, trusted, folder / "Q.FCStd", calls)
    verify_child(f, parent, child, proof, peer.selection, None)
    assert digest(parent.path) == parent.trusted.pin != child.trusted.pin
    return [parent, child]


def import_control(args, browser, folder):
    """A valid Responses grant for the upload mode cannot create from chat."""
    folder.mkdir(mode=0o700)
    access = access_file(folder)
    with loopback(folder, lambda *_: ASK) as (endpoint, calls, _, _), \
            empty_session(args, folder, access, continuation=True) as f, tab(browser, f, conversation=BlankChat) as chat:
        expect(chat.page.get_by_text(HINT, exact=False)).to_be_visible()
        grant = chat.settings(endpoint, access.read_text(), A)
        payload = dict(submission_id=str(uuid4()), text=FULL, attachments=[], source_context=EMPTY,
                       pocket_create={"project_id": f.project})
        code, _ = post(f.c, chat.path, payload, {**grant, "Origin": f.c.url})
        assert 400 <= code < 500 and not chat.puts and not chat.sent
        assert traffic(f, calls) == (0, 0, 0, 0) and not f.source.parent.exists()
        ledger(f, messages=0, roots=0, trials=0, saved=[])
        print("upload session refused chat creation", code, "no new work")


def run(args, browser, folder, dims):
    folder.mkdir(mode=0o700)
    access, peer = access_file(folder), Peer(dims)
    token = access.read_text()
    alpha = dims == ALPHA
    with loopback(folder, peer, audit_create=peer.audit_create, audit_selected=peer.audit_selected) as (
            endpoint, calls, _, _), pocket_launcher(args, folder, access, ["--create-pocket"]) as (f, receipt):
        assert receipt["create_kind"] == KIND and "import_kind" not in receipt and "preview_id" not in receipt
        launcher.verify_blank(f.c.url, receipt, live=True, create_pocket=True)
        f.c.data_dir = f.work / "data"
        f.output, f.source = f.work / "trials", f.work / "producer/base"
        ledger(f, messages=0, roots=0, trials=0, saved=[])
        assert not f.source.parent.exists() and not f.output.exists() and not list(folder.rglob("*.FCStd"))
        assert traffic(f, calls) == (0, 0, 0, 0)
        with tab(browser, f, conversation=BlankChat) as chat:
            # Wait for the scoped session to replace the initial generic toolbar.
            expect(chat.page.get_by_text("无需上传文件。", exact=False)).to_be_visible()
            chat.settings(endpoint, token, A)
            reply = None
            if alpha:
                _, ask = create(chat, SHORT, calls)
                reply = ask["request_id"]
                ledger(f, messages=1, roots=0, trials=0, saved=[])
                state = f.c.request("GET", f.path)
                assert state["selected_create_available"] is True and not state.get("selected_import_available")
                assert state["input_revision"] == 0 and not state.get("selected_root")
                assert not f.source.parent.exists() and not f.output.exists()
                assert traffic(f, calls) == (1, 1, 0, 0)
            else:
                refuse_offset(chat, calls)
            row, ready = create(chat, ANSWER if alpha else FULL, calls, reply=reply, drop=alpha)
            ledger(f, messages=len(peer.creation), roots=1, trials=0, saved=[])
            first = root_evidence(f, ready, peer.case)
            before = traffic(f, calls)
            assert before[:3] == (len(peer.creation), len(peer.creation), 0)
            root_path, root_trust = download_root(chat, row, folder, first[0])
            assert traffic(f, calls) == before and not chat.puts
            traces = Counter(e["stage"] for e in native(f))
            assert traces["build_root"] == traces["freecad_process"] == 1
            assert not traces["static_parse"] and not traces["edit"]
            print("root", peer.case.d, "HTTPS bytes", peer.create_bytes, "counters", before, dict(traces))
            saved = edit(chat, peer, calls, token, folder, first[3], continue_from_child=alpha)
            for doc in saved:
                assets(f, doc.item["candidate"])
            assert not chat.puts and root_evidence(f, ready, peer.case) == first and digest(root_path) == root_trust.pin
            phases = ["create"] + (["create-answer"] if alpha else []) + ["first", "answer"] + (["answer"] if alpha else [])
            assert calls == [(A + "/responses", phase) for phase in phases]
            assert len(peer.create_bytes) == len(peer.creation) and len(peer.edit_bytes) == len(saved) + 1
            ledger(f, messages=len(calls), roots=1, trials=len(peer.edit_bytes), saved=saved)
            stages = Counter(e["stage"] for e in native(f))
            assert all(e["outcome"] == "ok" for e in native(f))
            assert stages["build_root"] == 1 and not stages["static_parse"]
            assert stages["freecad_process"] == 1 + len(saved)
            assert stages["edit"] == stages["verify"] == len(saved)
            assert traffic(f, calls)[:3] == (len(calls), len(calls), len(peer.edit_bytes))
            print("selected HTTPS bytes", peer.edit_bytes, "all HTTPS, proposals, selections, native events",
                  traffic(f, calls), "host", dict(stages), "uploads, approvals, remote jobs, slicing, prints 0")
    # Both the listener and the host have stopped. Only pinned browser downloads
    # are copied into new FreeCAD processes. The isolated +0.5 edits are never posted.
    independent(root_path, root_trust, Case(dims, 0))
    for doc in saved:
        independent(doc.path, doc.trusted, doc.case)
    print("independent verifier processes", 1 + len(saved), "downloads and 1 paired solid check")
    return f.project, f.sid, f.base["id"], root_trust.pin


def main():
    if not __debug__:
        raise RuntimeError("Assertions required")
    args = arguments(__doc__)
    with TemporaryDirectory() as tmp, chromium() as browser:
        folder = Path(tmp)
        check_options(args, folder)
        import_control(args, browser, folder / "import-control")
        alpha = run(args, browser, folder / "alpha", ALPHA)
        beta = run(args, browser, folder / "beta", BETA)
        assert all(a != b for a, b in zip(alpha, beta, strict=True))
    print("PASS real blank projects, exact root and candidate downloads, local HTTPS decisions only")


if __name__ == "__main__":
    main()

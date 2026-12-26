"""An absolute depth on a specific older parent, via the real workbench and CAD host.

Run with --api-bin <release marker-api with pcb-inspect> --web-dir web/dist.
Only the loopback Responses peer is scripted. Drop the target acknowledgement
after acceptance, then recover the exact download from a hostless API.
"""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from playwright.sync_api import expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_samples.snapshot import digest
from freecad_pcb import files
from pcb_browser_journey import button
from pcb_chat_http import post
from pcb_chat_journey import state
from selected_cad_browser import tab
from selected_continuation_browser import card, choose, copy_store, retain, root_files, submit, verify_child
from selected_create_browser import ALPHA, ANSWER, SHORT, BlankChat, Peer, create, download_root, edit, ledger, root_evidence
from selected_import_browser import Case, native, pocket_launcher, traffic
from selected_local import arguments, chromium, launcher
from selected_native_browser import Delivery, access_file, generated_file, history, independent, save_download, unlock_history
from selected_responses_browser import A
from selected_responses_wire import loopback

RELATIVE = "再深1mm"
TARGET = "把槽深改到6毫米"


class DepthPeer(Peer):
    """The only origin information the peer needs is opaque selection and current depth."""
    def __init__(self):
        super().__init__(ALPHA)
        self.expected = None
        self.seen = set()

    @property
    def sizes(self):
        return self.create_bytes + self.edit_bytes

    def audit_selected(self, data, schema, instructions, body_bytes):
        super().audit_selected(data, schema, instructions, body_bytes)
        if self.parent is None:
            return
        assert data["text"] == self.expected and data["pending"] == ["operand_mm"]
        assert data["selection_id"] in json.dumps(schema)
        wire = json.dumps([data, schema, instructions], ensure_ascii=False)
        hidden = [self.parent.item["session_id"], self.parent.item["project_id"], self.parent.trusted.pin,
                  self.parent.item["confirmation"]["confirmation_id"], self.parent.origin["request_id"],
                  self.parent.origin["candidate_id"], self.parent.origin["manifest_sha256"],
                  "parent_archive", "fcstd_base64", "brep_base64", "floor_reference", "anchor_mm"]
        assert all(value not in wire for value in hidden)

    def __call__(self, data, schema, waiting, release):
        if self.parent is None:
            return super().__call__(data, schema, waiting, release)
        assert data["feature"] == "Pocket" and self.parent.case.after == 5.5
        assert data["driver"] == dict(driver_id="Pocket.Length", current_mm=5.5, range_mm=[5.5, 12],
                                      resolution_mm=.01, ops=["add"], frame="assembly", axis="Z", effect_sign=-1)
        self.selection = data["selection_id"]
        assert self.selection != self.case.selection and self.selection not in self.seen
        self.seen.add(self.selection)
        amount = {RELATIVE: 1, TARGET: .5}[data["text"]]
        return dict(kind="edit", selection_id=self.selection, driver_id="Pocket.Length", op="add", operand_mm=amount)


def branch(chat, peer, calls, token, folder, proof, *, absolute):
    parent, f = peer.parent, chat.fixture
    chat.native_requests.clear()
    choose(chat, parent)
    expect(chat.page.locator("[data-trial-origin]")).to_have_attribute("data-trial-origin", parent.item["request_id"])
    turn = None
    if absolute:
        # submit drops the real 201, checks the complete frozen payload and the
        # 200 replay, then independently replays and checks for zero extra work.
        turn = submit(chat, calls, peer, TARGET)
        row = chat.page.locator(f"article.sent-message#user-message-{f.sid}-{turn.ack['id']}")
        item, step, name = turn.item, .5, "Q"
        assert turn.ack["text"] == TARGET
    else:
        peer.expected = RELATIVE
        row, item = chat.send(RELATIVE, source=parent.origin)
        step, name = 1, "S"
    case = Case((*ALPHA[:7], 5.5), step)
    trusted = generated_file(f, item, case, proof, parent.version)
    doc = retain(chat, row, item, token, case, trusted, folder / (name + ".FCStd"), calls)
    verify_child(f, parent, doc, proof, peer.selection, None)
    return doc, turn


def run(args, browser, folder):
    data = folder / "history/data"
    peer = DepthPeer()
    with TemporaryDirectory() as tmp:
        live = Path(tmp)
        access = access_file(live)
        token = access.read_text()
        with loopback(live, peer, audit_create=peer.audit_create, audit_selected=peer.audit_selected) as (
                endpoint, calls, _, _), pocket_launcher(args, live, access, ["--create-pocket"]) as (f, receipt):
            launcher.verify_blank(f.c.url, receipt, live=True, create_pocket=True)
            f.c.data_dir, f.output, f.source = f.work / "data", f.work / "trials", f.work / "producer/base"
            ledger(f, messages=0, roots=0, trials=0, saved=[])
            assert not f.source.parent.exists() and not list(live.rglob("*.FCStd"))
            with tab(browser, f, conversation=BlankChat) as chat:
                expect(chat.page.get_by_text("无需上传文件。", exact=False)).to_be_visible()
                chat.settings(endpoint, token, A)
                _, ask = create(chat, SHORT, calls)
                assert traffic(f, calls) == (1, 1, 0, 0)
                row, ready = create(chat, ANSWER, calls, reply=ask["request_id"])
                first = root_evidence(f, ready, peer.case)
                pins, _, _, proof = first
                original, root = download_root(chat, row, folder, pins)
                parent, = edit(chat, peer, calls, token, folder, proof, continue_from_child=False)
                peer.parent = parent
                sibling, _ = branch(chat, peer, calls, token, folder, proof, absolute=False)
                frozen = files(f.output)
                result, turn = branch(chat, peer, calls, token, folder, proof, absolute=True)
                saved = [parent, sibling, result]
                assert [d.case.after for d in saved] == [5.5, 6.5, 6]
                assert parent.item["message_id"] < sibling.item["message_id"] < result.item["message_id"]
                assert len({root.pin, *(d.trusted.pin for d in saved)}) == 4
                assert sibling.item["origin"] == result.item["origin"] == parent.origin
                assert result.item["lineage"]["total_mm"] == 2
                assert abs(result.item["candidate"]["removed_mm3"] - 234) < 1e-4
                assert frozen.items() <= files(f.output).items()
                assert not chat.puts and root_evidence(f, ready, peer.case) == first and digest(original) == root.pin
                # Same sentence on S would require making it shallower. No new proposal is authorized.
                before = traffic(f, calls)
                wrong = dict(turn.payload, submission_id=str(uuid4()),
                             pcb_trial=dict(turn.payload["pcb_trial"], origin=sibling.origin))
                status, _ = post(f.c, chat.path, wrong, chat.grant)
                assert status == 422 and before == traffic(f, calls)
                assert all(state(f, d.item["request_id"]) == d.item for d in saved)
                ledger(f, messages=6, roots=1, trials=4, saved=saved)
                assert calls == [(A + "/responses", phase) for phase in
                                 ("create", "create-answer", "first", "answer", "answer", "answer")]
                assert before[:3] == (6, 6, 4)
                stages = Counter(e["stage"] for e in native(f))
                assert all(e["outcome"] == "ok" for e in native(f))
                assert stages["build_root"] == 1 and stages["freecad_process"] == 4
                assert stages["edit"] == stages["verify"] == 3 and not stages["static_parse"]
                print("P / S / Q", [d.origin["candidate_id"] for d in saved], "Q lineage", result.item["lineage"])
                print("HTTPS body bytes", peer.sizes, "total", sum(peer.sizes), "traffic", before,
                      "native", dict(stages), "S target refused", status, "uploads and formal queues 0", flush=True)
        copy_store(f, data)
    assert not live.exists()
    fresh = access_file(data.parent)
    cold = folder / "Q-cold.FCStd"
    with history(args, f, data, fresh) as (restored, session):
        assert session["selected_native_available"] and session["selected_root"] == ready["selected_root"]
        # The root STL lives in previews.stl, apart from snapshot_artifacts.
        stl = restored.c.request("GET", "/v1/previews/" + f.base["id"] + "/model.stl",
                                 raw=True, media_type="model/stl")
        assert {**root_files(restored), "model.stl": sha256(stl).hexdigest()} == pins
        assert all(state(restored, d.item["request_id"]) == d.item for d in saved)
        with tab(browser, restored, conversation=Delivery) as chat:
            block = card(chat, result.item)
            expect(button(block, "已选定（私有）")).to_be_disabled()
            expect(block.get_by_role("button", name="下载 FCStd", disabled=False)).to_have_count(0)
            unlock_history(chat.page, fresh.read_text())
            save_download(chat, block, result.item, fresh.read_text(), result.trusted, cold)
            assert not chat.sent and cold.read_bytes() == result.path.read_bytes()
        ledger(restored, messages=6, roots=1, trials=4, saved=saved)
    independent(cold, result.trusted, result.case)
    print("PASS cold hostless download", digest(cold), "independent 6 mm copy edited and reopened at 6.5 mm")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    args = arguments(__doc__)
    with TemporaryDirectory() as directory, chromium() as browser:
        run(args, browser, Path(directory))

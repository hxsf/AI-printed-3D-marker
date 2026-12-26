"""One real browser file picker, two native documents, one selected-CAD path.

Run with --api-bin <marker-api built with pcb-inspect> --web-dir web/dist.
Only the Responses peer is simulated. No test provides API or CAD results.
"""
from collections import Counter
from contextlib import closing, contextmanager
from copy import deepcopy
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import cadquery as cq
from OCP.StlAPI import StlAPI_Reader
from OCP.TopoDS import TopoDS_Shape
from playwright.sync_api import expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_samples.freecad_pcb.host import read_trial_artifact
from cad_samples.mesh import read_glb
from cad_samples.snapshot import digest
from freecad_pcb import files
from pcb_browser_journey import button, review
from pcb_chat_http import counts, post
from pcb_chat_journey import state
from selected_agent_browser import events, read
from selected_cad_browser import tab
from selected_local import SCRIPT, arguments, chromium, client, launcher, stopped
from selected_local_browser import QUESTION
from selected_import_web import HINT, choose_file, pick_floor
from selected_import_native import native_reopen
from selected_responses_browser import A, FIRST, Scoped, attempt_count, inspect_count
from selected_responses_wire import ASK, loopback


class Case:
    """Test oracle, independent of the native document reader."""

    def __init__(self, dims, step):
        self.dims100 = [round(x * 100) for x in dims]
        self.l, self.w, self.t, self.x, self.y, self.dx, self.dy, self.d = dims
        self.cx, self.cy = self.x + self.dx / 2, self.y + self.dy / 2
        self.area = self.dx * self.dy
        self.step, self.after = step, self.d + step
        self.answer = f"{step:g} 毫米"
        self.selection = None

    def proposal(self, data, schema, waiting, release):
        # loopback() also validates the exact outbound allowlist, TLS path and schema.
        assert data["feature"] == "Pocket"
        assert data["driver"] == dict(driver_id="Pocket.Length", current_mm=self.d, range_mm=[self.d, self.t-1],
                                      resolution_mm=.01, ops=["add"], frame="assembly", axis="Z", effect_sign=-1)
        if data["pending"] is None:
            assert data["text"] == FIRST and self.selection is None
            self.selection = data["selection_id"]
            return ASK
        assert data["pending"] == ["operand_mm"] and data["text"] == self.answer
        assert self.selection and self.selection == data["selection_id"]
        return dict(kind="edit", selection_id=self.selection, driver_id="Pocket.Length", op="add", operand_mm=self.step)


@contextmanager
def pocket_launcher(args, folder, access, options):
    work, log, stdout = folder / "fresh", folder / "stderr", folder / "stdout"
    command = [sys.executable, "-B", str(SCRIPT), "--api-bin", str(args.api_bin),
               "--web-dir", str(args.web_dir), "--work-dir", str(work), "--responses", *options,
               "--provider-access-file", str(access), "--provider-ca-file", str(folder / "fixture.crt")]
    with stdout.open("wb") as out, log.open("wb") as err, subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=out, stderr=err) as process:
        try:
            deadline = monotonic() + 70
            while True:
                lines = stdout.read_text().splitlines()
                if lines and lines[-1].startswith("http://127.0.0.1:"):
                    break
                assert process.poll() is None and monotonic() < deadline, "pocket launcher failed"
                sleep(.1)
            receipt = read(work / "receipt.json")
            url = launcher.loopback("http://" + urlsplit(lines[-1]).netloc)
            sid = receipt["session_id"]
            assert lines[-1] == url + receipt["workbench_path"] == url + "/?session=" + sid
            yield SimpleNamespace(work=work, c=client(url), sid=sid, path="/v1/sessions/" + sid,
                                  project=receipt["project_id"], log=log), receipt
        finally:
            process.terminate()
            try:
                process.wait(timeout=80)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
    assert process.returncode == 0
    stopped(url)


@contextmanager
def empty_session(args, folder, access, *, continuation=False):
    options = ["--import-pocket"]
    if continuation:
        options.append("--continue-pocket")
    with pocket_launcher(args, folder, access, options) as (f, receipt):
        assert receipt["import_kind"] == "rect-pocket-v1" and "preview_id" not in receipt
        launcher.verify_blank(f.c.url, receipt, live=True)
        f.c.data_dir = f.work / "data"
        f.output, f.source = f.work / "trials", f.work / "producer/base"
        assert not any(counts(f.c).values()) and not (f.work / "producer").exists()
        yield f


def put(f, path, data, grant):
    headers = {**grant, "Origin": f.c.url, "Content-Type": "application/x-extension-fcstd",
               "X-Content-SHA256": sha256(data).hexdigest()}
    with closing(HTTPConnection("127.0.0.1", urlsplit(f.c.url).port, timeout=60)) as conn:
        conn.request("PUT", path, data, headers)
        response = conn.getresponse()
        return response.status, json.load(response)


def native(f):
    return events(f.log, "selected-native ")


def traffic(f, calls):
    return len(calls), attempt_count(f), inspect_count(f), len(native(f))


class ImportChat(Scoped):
    def upload(self, file):
        f, page = self.fixture, self.page
        prefix = f.path + "/selected-imports/"
        chosen = []
        page.on("request", lambda req: chosen.append(req) if req.method == "PUT" else None)
        choose_file(page, file)
        expect(button(page, "发送消息")).to_be_enabled()
        assert not chosen and not self.sent
        with page.expect_response(lambda r: r.request.method == "PUT" and
                                  r.url.startswith(f.c.url + prefix), timeout=65000) as event:
            button(page, "发送消息").click()
        response = event.value
        request, = chosen
        assert request.url == response.url and request.post_data_buffer == file.read_bytes()
        assert request.headers["x-content-sha256"] == digest(file)
        self.check_headers(request.headers)
        assert response.status == 201, (response.status, response.json().get("error", {}).get("code"))
        receipt = response.json()
        path = prefix + str(UUID(receipt["submission_id"]))
        assert request.url == f.c.url + path and receipt["session_id"] == f.sid and receipt["project_id"] == f.project
        focus = page.locator(".editor-pane[data-focused]")
        expect(focus.locator(".model-canvas")).to_have_attribute("data-preview-id", receipt["selected_root"]["preview_id"])
        expect(focus.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=20000)
        assert not self.sent
        return path, receipt

    def select_floor(self, case, site):
        f, page = self.fixture, self.page
        item = pick_floor(page, f.base["id"], case.l, case.w, (case.cx, case.cy))
        assert item["reference"] == dict(preview_id=f.base["id"], kind="face", entity_id="Body/" + site["element_id"])
        return item

    def lose(self, answer, question):
        page = self.page
        page.get_by_role("textbox", name="对话草稿").fill(answer)
        self.drop = True
        button(page, "发送消息").click()
        expect(button(page, "重试上次发送")).to_be_enabled(timeout=30000)
        assert self.lost and len(self.sent) == 2 and self.sent[1]["pcb_trial"]["reply_to"] == question
        assert self.sent[1]["source_context"] == self.sent[0]["source_context"]
        assert not self.sent[1]["attachments"] and self.lost["submission_id"] == self.sent[1]["submission_id"]
        return self.lost["pcb_trial"]["request_id"]

    def retry(self, rid):
        page, f = self.page, self.fixture
        button(page, "重试上次发送").click()
        expect(button(page, "发送消息")).to_be_visible(timeout=30000)
        expect(page.get_by_role("textbox", name="对话草稿")).to_have_value("")
        assert len(self.sent) in (2, 3) and self.sent[-1] == self.sent[1]
        row = page.locator(f"article.sent-message#user-message-{f.sid}-{self.lost['id']}")
        expect(row.locator(f'[data-trial-request="{rid}"]')).to_be_visible(timeout=15000)
        return row


def root_snapshot(f, case, receipt, file):
    session = f.c.request("GET", f.path)
    root = receipt["selected_root"]
    base, = f.c.request("GET", f.path + "/previews")
    assert session["selected_root"] == root and not session.get("selected_import_available")
    assert session["current_preview_id"] == root["preview_id"] == base["id"]
    assert base["session_id"] == f.sid and base["binding_status"] == "bound" and base["base_preview_id"] is None
    assert root["kind"] == root["cad_identity"]["version"] == "rect-pocket-v1"
    assert root["cad_identity"] == base["cad_identity"]
    assert root["input_sha256"] == digest(file)
    assert root["input_revision"] == base["input_revision"] == session["input_revision"] == 1
    assert root["source_commit_id"] == base["source_commit_id"]
    assert root["depth_mm"] == case.d and root["max_depth_mm"] == case.t-1
    assert abs(root["floor_area_mm2"] - case.area) < 1e-5
    source = f.c.request("GET", "/v1/previews/" + base["id"] + "/source-version")["source"]
    assert source["source_commit_id"] == root["source_commit_id"] and source["parent_commit_id"] is None
    snapshot = f.source / "snapshot"
    assert root["manifest_sha256"] == base["snapshot"]["manifest_sha256"] == digest(snapshot / "manifest.json")
    assert root["cad_identity"]["geometry_sha256"] == digest(snapshot / "model.brep")
    proof = read(snapshot / "provenance.json")
    assert proof["binding"]["input_sha256"] == root["input_sha256"] and proof["binding"]["dims100"] == case.dims100
    assert proof["root_fcstd_sha256"] == digest(snapshot / "model.FCStd") != root["input_sha256"]
    assert proof["parent"] is None and proof["mark"] is None
    assert counts(f.c) == dict(attempts=1, previews=1, remote_worker_jobs=0, model_approvals=0, slice_jobs=0, print_queue=0)
    f.base = base
    return files(f.source), source, proof


def verify_geometry(f, case, result, root_proof):
    rid = str(UUID(result["request_id"]))
    meta = result["candidate"]
    assert result["confirmation_required"] is True and meta["request_id"] == rid
    assert result["lineage"] == dict(root_id=f.base["id"], parent_id=f.base["id"],
                                     before_mm=case.d, after_mm=case.after, step_mm=case.step, total_mm=case.step)
    assert result["decision"] == dict(kind="edit", selection_id=case.selection, driver_id="Pocket.Length",
                                      op="add", operand_mm=case.step)
    assert meta["candidate_id"] == meta["identity"]["preview_id"]
    assert meta["parent"] == dict(identity=f.base["cad_identity"],
                                  manifest_sha256=f.base["snapshot"]["manifest_sha256"])
    assert meta["identity"]["model_uid"] == meta["parent"]["identity"]["model_uid"]
    assert meta["identity"]["version"] == "rect-pocket-v2" and meta["identity"]["part_id"] == "Body"
    assert meta["before_mm"] == case.d and meta["after_mm"] == meta["pocket_depth_mm"] == case.after
    assert meta["floor_z_mm"] == -case.after and abs(meta["removed_mm3"] - case.area*case.step) < 1e-4
    saved = f.output / rid / "candidate/snapshot"
    assert digest(saved / "manifest.json") == meta["manifest_sha256"]
    proof, child = read(saved / "provenance.json"), read(saved / "readback.json")
    assert proof["binding"] == root_proof["binding"]
    assert proof["mark"]["request_id"] == rid and proof["mark"]["source_version"] == proof["parent"]
    assert proof["parent"]["fcstd_sha256"] == root_proof["root_fcstd_sha256"]
    assert proof["mark"]["selection"]["reference"] == root_proof["pocket_floor_reference"]
    assert proof["mark"]["selection"]["normal"] == [0, 0, 1]
    assert abs(proof["mark"]["selection"]["anchor_mm"][2] + case.d) < 1e-5
    assert read(saved / "section/section.json")["status"] == "intersected"
    child_sha = child["native_file_sha256"]
    assert child_sha == read(saved / "manifest.json")["artifacts"]["model.FCStd"]["sha256"]
    assert child_sha not in (proof["binding"]["input_sha256"], proof["root_fcstd_sha256"])
    assert proof["mark"]["inspection"]["binding"] == root_proof["binding"]
    assert proof["parent"]["identity"] == f.base["cad_identity"]
    assert proof["parent"]["manifest_sha256"] == f.base["snapshot"]["manifest_sha256"]
    print("bound", json.dumps(dict(root_fcstd=root_proof["root_fcstd_sha256"],
                                  root_manifest=proof["parent"]["manifest_sha256"],
                                  chain=root_proof["binding"]["chain_sha256"],
                                  child_manifest=meta["manifest_sha256"],
                                  face=proof["mark"]["selection"]["reference"]["element_id"])))
    # Separate verifier process, outside the producer counters. Reopen host output
    # only, never the selected file. Check stock, sketch placement and editability.
    measured_root, measured_child, cut = native_reopen(
        (f.source / "snapshot", proof["parent"]), (saved, {"fcstd_sha256": child_sha}),
        root_proof["binding"]["input_sha256"])
    for measured, depth in ((measured_root, case.d), (measured_child, case.after)):
        volume = case.l * case.w * case.t - case.area * depth
        want = [case.l, case.w, case.t, case.x, case.y, case.dx, case.dy, depth,
                -depth, -depth, case.area, volume, case.t - depth]
        assert all(abs(x-y) < 1e-5 for x, y in zip(measured, want, strict=True))
    assert abs(cut[0]-case.area*case.step) < 1e-4 and abs(cut[1]) < 1e-4

    check = f.work / "downloaded"
    check.mkdir()
    assert len(meta["artifacts"]) == 4
    assert {item["name"] for item in meta["artifacts"]} == {"model.glb", "model.stl", "model.brep", "geometry-index.json"}
    for item in meta["artifacts"]:
        name = item["name"]
        assert item["download_url"] == f.path + "/pcb-trials/" + rid + "/artifacts/" + name
        data = f.c.request("GET", item["download_url"], raw=True, media_type=item["media_type"])
        assert data == read_trial_artifact(f.output, request_id=rid, name=name)
        assert len(data) == item["byte_length"] and sha256(data).hexdigest() == item["sha256"]
        (check / name).write_bytes(data)
    glb, _ = read_glb(check / "model.glb")
    index = read(check / "geometry-index.json")
    assert glb["asset"]["extras"]["identity"] == index["identity"] == meta["identity"]
    assert "parts" not in index and sum(row["reference"] == proof["pocket_floor_reference"]
                                        for row in index["faces"]) == 1
    assert digest(check / "model.brep") == meta["identity"]["geometry_sha256"]
    stl = TopoDS_Shape()
    assert StlAPI_Reader().Read(stl, str(check / "model.stl"))
    triangles = len(cq.Shape.cast(stl).Faces())
    assert triangles > 0 and (check / "model.stl").stat().st_size == 84 + 50 * triangles

    old = cq.Shape.importBrep(str(f.source / "snapshot/model.brep"))
    new = cq.Shape.importBrep(str(check / "model.brep"))
    for shape, depth in ((old, case.d), (new, case.after)):
        assert shape.isValid() and len(shape.Solids()) == 1
        assert abs(shape.Volume() - (case.l * case.w * case.t - case.area * depth)) < 1e-4
        line, = shape.intersect(cq.Edge.makeLine((case.cx, case.cy, -case.t-1), (case.cx, case.cy, 1))).Edges()
        assert abs(line.Length() - (case.t-depth)) < 1e-5 and abs(line.BoundingBox().zmax + depth) < 1e-5
    removed = old.cut(new)
    box = removed.BoundingBox()
    measured = (box.xmin, box.ymin, box.zmin, box.xmax, box.ymax, box.zmax)
    expected = (case.x, case.y, -case.after, case.x+case.dx, case.y+case.dy, -case.d)
    for box_values in (measured, cut[2:]):
        assert max(abs(x-y) for x, y in zip(box_values, expected, strict=True)) < 1e-5
    assert new.cut(old).Volume() < 1e-4 and abs(removed.Volume() - meta["removed_mm3"]) < 1e-4
    print("native child reopened", child_sha, "volumes", old.Volume(), new.Volume(), "removed", removed.Volume(),
          "STL triangles", triangles, "index", digest(check / "geometry-index.json"))
    return meta


def run(f, case, file, browser, endpoint, calls, token, *, negatives):
    upload_digest = digest(file)
    with tab(browser, f, conversation=ImportChat) as chat:
        # Wait for the project-scoped controls to replace the initial unscoped shell.
        expect(chat.page.get_by_text(HINT, exact=False)).to_be_visible()
        grant = chat.settings(endpoint, token, A)
        if negatives:
            status, detail = put(f, f.path + "/selected-imports/" + str(uuid4()), b"not a document", grant)
            assert status == 422 and detail["error"]["code"] == "unsupported_fcstd"
            assert not calls and not native(f) and not any(counts(f.c).values())
        path, receipt = chat.upload(file)
        baseline = root_snapshot(f, case, receipt, file)
        before = traffic(f, calls)
        assert before[:3] == (0, 0, 0)
        assert put(f, path, file.read_bytes(), grant) == (200, receipt)
        assert traffic(f, calls) == before and root_snapshot(f, case, receipt, file) == baseline
        assert not f.c.request("GET", f.path + "/messages")
        print("empty → root", f.project, f.sid, f.base["id"], f.base["source_commit_id"],
              "input", upload_digest, "import replay 200, no additional build")
        site = baseline[2]["pocket_floor_reference"]
        picked = chat.select_floor(case, site)
        row, ask = chat.send(FIRST)
        assert chat.sent[0]["attachments"][0]["id"] == picked["id"]
        assert ask["status"] == "awaiting_input" and ask["missing"] == ["operand_mm"]
        assert ask["decision"] == ASK and ask["question"] == QUESTION and "candidate" not in ask
        expect(row).to_contain_text(QUESTION)
        assert traffic(f, calls) == (1, 1, 1, before[3]) and not f.output.exists()
        rid = chat.lose(case.answer, ask["request_id"])
        result = state(f, rid)
        assert result["status"] == "preview_only", result.get("reason")
        assert calls == [(A + "/responses", "first"), (A + "/responses", "answer")]
        all_done = traffic(f, calls)
        assert all_done[:3] == (2, 2, 2)
        assert all(event["outcome"] == "ok" for event in native(f))
        stages = Counter(event["stage"] for event in native(f))
        assert stages["static_parse"] == stages["build_root"] == 1
        assert stages["edit"] == stages["verify"] == stages["reproject"] == 1
        assert stages["freecad_process"] == 2 and stages["recompute"] == 7
        assert [(event["request_id"], event["outcome"]) for event in events(f.log, "selected-agent ")
                if event["stage"] == "decide"] == [(ask["request_id"], "ask"), (rid, "edit")]
        meta = verify_geometry(f, case, result, baseline[2])
        outputs = files(f.output)
        row = chat.retry(rid)
        assert post(f.c, chat.path, chat.sent[1], grant) == (200, chat.lost)
        if negatives:
            stale = deepcopy(chat.sent[0])
            stale["submission_id"] = str(uuid4())
            stale["pcb_trial"]["manifest_sha256"] = "0" * 64
            status, err = post(f.c, chat.path, stale, grant)
            assert status >= 400 and err["error"]["code"] == "stale_selection"
        shown = review(chat.page, f, row, rid, case.after, meta=meta)
        print("browser", json.dumps(shown))
        assert traffic(f, calls) == all_done and state(f, rid) == result
        assert len(f.c.request("GET", chat.path)) == 2 and files(f.output) == outputs
        assert len(list(f.output.glob("*/candidate"))) == 1
        assert digest(file) == upload_digest and root_snapshot(f, case, receipt, file) == baseline
        with sqlite3.connect(f"file:{f.c.data_dir}/state.sqlite3?mode=ro", uri=True) as db:
            assert db.execute("SELECT count(*) FROM pcb_trial_confirmations").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM pcb_trial_artifacts").fetchone() == (4,)
            assert db.execute("SELECT request_id,outcome FROM selected_provider_calls ORDER BY rowid").fetchall() == [
                (ask["request_id"], "committed"), (rid, "committed")]
        assert not any(file.read_bytes() in db.read_bytes() for db in f.c.data_dir.glob("state.sqlite3*"))
        print("lost answer UI retry POSTs", len(chat.sent)-2, "HTTP replay 200, no new work",
              "TLS", calls, "API inspect", all_done[2], "host stages", dict(stages),
              "original and approvals unchanged", counts(f.c))
        return set((f.base["id"], f.base["cad_identity"]["model_uid"], meta["candidate_id"],
                    case.selection, upload_digest, baseline[2]["binding"]["chain_sha256"]))


def check_options(args, work):
    command = [sys.executable, "-B", str(SCRIPT), "--api-bin", str(args.api_bin), "--web-dir", str(args.web_dir),
               "--work-dir", str(work), "--import-pocket"]
    for extra in (["--demo"], ["--responses"], ["--responses", "--file", "part.FCStd"]):
        refused = subprocess.run(command + extra, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        assert refused.returncode == 2 and not work.exists()


def main():
    args = arguments(__doc__)
    from selected_import_docs import make_documents

    cases = (Case((80, 50, 12, 11, 8, 25, 16, 4), 2), Case((66, 42, 9, 27, 17, 19, 12, 3.25), 1.5))
    with TemporaryDirectory() as tmp, chromium() as browser:
        check_options(args, Path(tmp) / "refused")
        inputs = Path(tmp) / "inputs"
        inputs.mkdir()
        documents = make_documents(inputs)
        seen = set()
        for i, (doc, case) in enumerate(zip(documents, cases, strict=True)):
            folder = Path(tmp) / str(i)
            folder.mkdir()
            upload = folder / "part.FCStd"
            shutil.copyfile(doc, upload)
            access = folder / "access"
            access.write_text(secrets.token_hex(24))
            access.chmod(0o600)
            with loopback(folder, case.proposal) as (endpoint, calls, _, _), empty_session(args, folder, access) as f:
                ids = run(f, case, upload, browser, endpoint, calls, access.read_text(), negatives=i == 0)
                assert len(ids) == 6 and not seen.intersection(ids)
                seen.update(ids)
                assert digest(doc) == digest(upload)
    print("two independent files with the same name, two distinct roots and children, online calls 0, APIs stopped")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    main()

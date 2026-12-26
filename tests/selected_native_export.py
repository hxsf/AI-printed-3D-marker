"""Local native delivery acceptance. Only the API's saved-pick response is stubbed.

Use the real importer, anonymous socket, trial receipts, FreeCAD and BREP
verification. Never give the selected input, an external archive, or any
caller-provided program to the independent FreeCAD process.
"""

from base64 import b64decode, b64encode
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from selected_import_docs import make_documents
from selected_import_native import CASES, pick_for, read, uid

from cad_samples.freecad_pcb import bridge
from cad_samples.freecad_pcb.archive import fingerprint, pin
from cad_samples.freecad_pcb.host import read_trial_artifact
from cad_samples.generate import artifacts
from cad_samples.selected_drivers import R1Tools, native_export
from cad_samples.selected_drivers.native_export import sealed_native
from cad_samples.snapshot import digest

VERIFIED_PACKAGE = runpy.run_path(str(ROOT / "scripts/run-selected-cad.py"))["verified_package"]
REVIEW = ("model.glb", "model.stl", "model.brep", "geometry-index.json")
REOPEN = """
from hashlib import sha256
import json
from pathlib import Path
import sys

source = Path("copy.FCStd").resolve()
assert list(source.parent.iterdir()) == [source]
expected = json.load(sys.stdin)
assert sha256(source.read_bytes()).hexdigest() == expected
sys.path.insert(0, "/usr/lib/freecad/lib")
import FreeCAD as App, Part, Sketcher
sys.path.insert(0, "/usr/share/freecad/Mod")
import PartDesign


def measure(doc):
    doc.recompute()
    assert len(doc.Objects) == 11 and all(obj.isValid() and not obj.ExpressionEngine for obj in doc.Objects)
    b, stock, sketch, pocket = doc.Body, doc.Stock, doc.Sketch, doc.Pocket
    assert b.TypeId == "PartDesign::Body" and b.Group == [stock, sketch, pocket] and b.Tip == pocket
    assert stock.TypeId == "PartDesign::AdditiveBox" and not stock.Suppressed
    assert sketch.TypeId == "Sketcher::SketchObject" and sketch.GeometryCount == 4 and not sketch.ConstraintCount
    assert pocket.TypeId == "PartDesign::Pocket" and pocket.BaseFeature == stock and pocket.Profile[0] == sketch
    assert not pocket.getEditorMode("Length") and pocket.Type == "Length" and not pocket.Reversed
    assert not pocket.Suppressed and not pocket.Midplane and not pocket.UseCustomVector and pocket.AlongSketchNormal
    body = b.Shape
    assert body.isValid() and len(body.Solids) == 1 and len(body.Faces) == 11 and len(body.Edges) == 24
    floor, = [f for f in body.Faces if f.normalAt(0, 0).z > .999999 and f.BoundBox.ZMax < -.001]
    box = floor.BoundBox
    x, y = (box.XMin + box.XMax) / 2, (box.YMin + box.YMax) / 2
    segment, = body.common(Part.makeLine(App.Vector(x, y, -51), App.Vector(x, y, 1))).Edges
    assert abs(segment.BoundBox.ZMin + stock.Height.Value) < 1e-5
    assert abs(segment.BoundBox.ZMax + pocket.Length.Value) < 1e-5
    return [stock.Length.Value, stock.Width.Value, stock.Height.Value, box.XMin, box.YMin,
            box.XLength, box.YLength, pocket.Length.Value, box.ZMin, box.ZMax, floor.Area,
            body.Volume, segment.Length]


doc = App.openDocument(str(source))
before = measure(doc)
doc.Pocket.Length = doc.Pocket.Length.Value + .5
changed = measure(doc)
edited = source.with_name("edited.FCStd")
assert not edited.exists()
doc.saveAs(str(edited))
App.closeDocument(doc.Name)
child_hash = sha256(edited.read_bytes()).hexdigest()
assert child_hash != expected and sha256(source.read_bytes()).hexdigest() == expected
doc = App.openDocument(str(edited))
after = measure(doc)
App.closeDocument(doc.Name)
assert sha256(source.read_bytes()).hexdigest() == expected and sha256(edited.read_bytes()).hexdigest() == child_hash
Path("observed.json").write_text(json.dumps([before, changed, after], allow_nan=False))
"""


def measure_copy(data, *, expected_sha256):
    """Test only. Caller first pins these bytes to a real, host-generated child."""
    if not 0 < len(data) <= 32768 or sha256(data).hexdigest() != expected_sha256:
        raise ValueError("Refusing an unverified working copy")
    with TemporaryDirectory() as scratch:
        work = Path(scratch)
        (work / "copy.FCStd").write_bytes(data)
        env = {"HOME": scratch, "TMPDIR": scratch, "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin",
               "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
        outcome = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", REOPEN], cwd=work, env=env,
                                 input=json.dumps(expected_sha256), text=True, capture_output=True, timeout=45)
        if outcome.returncode:
            raise AssertionError(outcome.stderr)
        if (work / "copy.FCStd").read_bytes() != data:
            raise AssertionError("The delivered document was modified")
        return read(work / "observed.json")


@contextmanager
def channel(owner, output):
    """Exercise the real private newline protocol without a network listener."""
    caller, host = socket.socketpair()
    with caller, host, caller.makefile("rb") as responses:
        caller.settimeout(60)
        thread = Thread(target=bridge.serve, args=(host, owner), kwargs=dict(api_port=1234, output_root=output))
        thread.start()

        def exchange(job):
            raw = json.dumps(job, allow_nan=False, separators=(",", ":")).encode()
            caller.sendall(raw + b"\n")
            line = responses.readline(8 * 1024 * 1024)
            if not line.endswith(b"\n"):
                raise AssertionError("Missing response")
            packet = json.loads(line)
            if packet.pop("wire_sha256") != sha256(raw).hexdigest():
                raise AssertionError("Wrong request wire digest")
            return packet

        try:
            yield exchange
        finally:
            caller.shutdown(socket.SHUT_WR)
            thread.join(15)
            if thread.is_alive():
                raise AssertionError("Private host did not stop")


@contextmanager
def imported(folder, data):
    owner = bridge.PocketImport(folder / "producer", uid(), uid(), VERIFIED_PACKAGE)
    with channel(owner, folder / "trials") as send:
        packet = send({"kind": "import-pocket-v1", "project_id": owner.project_id, "session_id": owner.session_id,
                       "request_id": uid(), "input_sha256": sha256(data).hexdigest(),
                       "bytes_base64": b64encode(data).decode("ascii")})
        if set(packet) != {"result", "snapshot"} or packet["result"]["status"] != "prepared":
            raise AssertionError("No real reconstructed root")
        tools = owner.tools
        pick = pick_for(tools)
        pick.update(session_id=owner.session_id, message_id=uid(), attachment_id=uid(),
                    source_context={"base_preview_id": uid(), "expected_input_revision": 1,
                                    "source_commit_id": "1" * 40},
                    intent="inspect", write_supported=False, cad_identity=tools._version["identity"],
                    feature="Pocket", normal=[0, 0, 1], missing_measurements=["operand_mm"],
                    driver={"name": "Pocket.Length", "value_mm": tools.binding["dims100"][-1] / 100,
                            "frame": "assembly", "axis": "Z", "dependents": []})

        def saved_pick(port, proposal):
            return port == 1234 and proposal == pick

        with patch.object(bridge, "_current", side_effect=saved_pick) as api:
            yield owner, pick, send, api


def edit(pick, step):
    root = pick["source_context"]["base_preview_id"]
    before = pick["driver"]["value_mm"]
    decision = dict(kind="edit", selection_id=fingerprint(pick), driver_id=pick["driver"]["name"],
                    op="add", operand_mm=step)
    edge = dict(root_id=root, parent_id=root, before_mm=before, step_mm=step,
                after_mm=round(before + step, 2), total_mm=step)
    return dict(request_id=uid(), inspection=pick, expected_old_mm=before, lineage=edge, decision=decision)


def decoded(encoded, maximum):
    if type(encoded) is not str or not 0 < len(encoded) <= 4 * ((maximum + 2) // 3):
        raise ValueError("Invalid Base64 length")
    data = b64decode(encoded, validate=True)
    if not 0 < len(data) <= maximum or b64encode(data).decode("ascii") != encoded:
        raise ValueError("Invalid native bytes")
    return data


@contextmanager
def substitute(path, replacement):
    """Faults in a disposable, synthetic trial. Links target the exact valid bytes."""
    original = path.with_name(path.name + ".saved")
    path.rename(original)
    try:
        if replacement == "symlink":
            path.symlink_to(original)
        elif replacement == "hardlink":
            os.link(original, path)
        elif replacement is not None:
            path.write_bytes(replacement)
        yield
    finally:
        path.unlink(missing_ok=True)
        original.rename(path)


class NativeDelivery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name)
        cls.paths = []
        for i, path in enumerate(make_documents(cls.work / "input")):
            other = cls.work / str(i) / "same.FCStd"
            other.parent.mkdir()
            cls.paths.append(path.rename(other))

    def setUp(self):
        tmp = TemporaryDirectory(dir=self.work)
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.output = self.folder / "trials"

    def test_delivery_and_independent_save_as(self):
        for path, case, volume in zip(self.paths, CASES, (45400, 23751), strict=True):
            with self.subTest(case=case[0]):
                self.deliver(path, case, volume)

    def deliver(self, path, case, saved_volume):
        key, dims, step, _, child_volume, _ = case
        folder = self.folder / key
        data = path.read_bytes()
        with imported(folder, data) as (owner, pick, send, api):
            tools = owner.tools
            root = artifacts(tools._base.parent)
            job = edit(pick, step)
            rid = job["request_id"]
            reply = send(job)
            self.assertEqual(set(reply), {"result", "files", "native"}, reply["result"].get("reason"))
            result, files, native = reply["result"], reply["files"], reply["native"]
            self.assertEqual(set(native), {"schema", "manifest_base64", "fcstd_base64"})
            self.assertEqual(native["schema"], "rect-pocket-native/v1")
            self.assertEqual(set(files), set(REVIEW) | {"provenance.json", "diff/diff.json", "readback.json"})
            self.assertEqual(result["status"], "preview_only")
            self.assertEqual(result["request_id"], rid)
            self.assertEqual(result["parent"], tools._version)
            self.assertFalse({"snapshot", "path", "native"} & set(result))
            self.assertNotIn("model.FCStd", result["artifacts"])
            raw = decoded(native["manifest_base64"], 65536)
            fcstd = decoded(native["fcstd_base64"], 32768)
            snapshot = folder / "trials" / rid / "candidate/snapshot"
            version = pin(snapshot)
            self.assertEqual(result["version"], version)
            self.assertEqual(raw, (snapshot / "manifest.json").read_bytes())
            self.assertEqual(sha256(raw).hexdigest(), version["manifest_sha256"])
            manifest = json.loads(raw)
            self.assertEqual(manifest["identity"], version["identity"])
            self.assertEqual(manifest["identity"]["version"], "rect-pocket-v2")
            self.assertEqual(manifest["identity"]["preview_id"], result["candidate_id"])
            self.assertEqual(manifest["base_preview_id"], tools._version["identity"]["preview_id"])
            self.assertNotEqual(manifest["base_preview_id"], job["lineage"]["root_id"])
            self.assertEqual(fcstd, (snapshot / "model.FCStd").read_bytes())
            child_hash = sha256(fcstd).hexdigest()
            self.assertEqual(manifest["artifacts"]["model.FCStd"], {"bytes": len(fcstd), "sha256": child_hash})
            self.assertEqual(child_hash, version["fcstd_sha256"])
            self.assertNotIn(child_hash, (digest(path), tools._version["fcstd_sha256"]))
            for name, encoded in files.items():
                content = decoded(encoded, 4 * 1024**2)
                self.assertEqual(manifest["artifacts"][name],
                                 {"bytes": len(content), "sha256": sha256(content).hexdigest()})
                self.assertEqual(result["artifacts"][name], manifest["artifacts"][name])
                self.assertEqual(content, read_trial_artifact(folder / "trials", request_id=rid, name=name))
            self.assertEqual(json.loads(b64decode(files["readback.json"]))["native_file_sha256"], child_hash)
            proof = json.loads(b64decode(files["provenance.json"]))
            self.assertEqual(proof["mark"]["request_id"], rid)
            self.assertEqual(proof["mark"]["job_sha256"], result["job_sha256"])
            self.assertEqual(proof["mark"]["inspection"]["binding"], tools.binding)
            self.assertEqual(proof["mark"]["selection"]["reference"], pick["cad_reference"])
            for name in ("model.FCStd", "manifest.json", "../model.FCStd", "source/model.py"):
                with self.assertRaises(ValueError):
                    read_trial_artifact(folder / "trials", request_id=rid, name=name)

            before = artifacts(folder)
            trace = list(tools.diagnostics)
            with (patch.object(bridge, "_edit") as called, patch("subprocess.run") as process,
                  patch("cad_samples.freecad_pcb.archive.load_snapshot") as geometry):
                self.assertEqual(send(job), reply)
                called.assert_not_called()
                process.assert_not_called()
                geometry.assert_not_called()
            api.assert_called_once_with(1234, pick)
            self.assertEqual(trace, tools.diagnostics)
            calls = Counter(row["stage"] for row in trace)
            self.assertEqual((calls["build_root"], calls["edit"], calls["verify"], calls["freecad_process"]),
                             (1, 1, 1, 2))

        # The private channel has closed. Neither the upload nor the producer
        # directory is present at its original path while FreeCAD opens the copy.
        with substitute(folder, None), substitute(path, None):
            self.assertFalse(folder.exists() or path.exists())
            measured = measure_copy(fcstd, expected_sha256=version["fcstd_sha256"])
        self.assertEqual(decoded(native["fcstd_base64"], 32768), fcstd)
        self.assertEqual(decoded(native["manifest_base64"], 65536), raw)
        length, width, t, x, y, dx, dy, old = [n / 100 for n in dims]
        for observed, change, volume in zip(measured, (0, .5, .5),
                                             (child_volume, saved_volume, saved_volume), strict=True):
            depth = old + step + change
            expected = [length, width, t, x, y, dx, dy, depth, -depth, -depth, dx * dy, volume, t - depth]
            for actual, want in zip(observed, expected, strict=True):
                self.assertAlmostEqual(actual, want, delta=1e-5)
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(pin(tools._base), tools._version)
        self.assertEqual(pin(snapshot), version)
        self.assertEqual(artifacts(tools._base.parent), root)
        self.assertEqual(artifacts(folder), before)
        self.assertEqual(trace, tools.diagnostics)
        print(key, "bytes", len(fcstd), "sha256", child_hash, "depth, volume, floor thickness",
              [(m[7], round(m[-2], 5), m[-1]) for m in measured], "host calls", dict(calls), flush=True)

    def refused(self, packet, rid):
        self.assertEqual(set(packet), {"result"})
        self.assertEqual(packet["result"], {"request_id": rid, "status": "rejected", "reason": "verification_failed"})

    def test_explicit_receipts_and_damaged_evidence(self):
        upload = self.paths[0].read_bytes()
        with imported(self.folder, upload) as (owner, pick, send, api):
            job, sibling = edit(pick, 2), edit(pick, 1)
            rid = job["request_id"]
            first, second = send(job), send(sibling)
            self.assertNotEqual(first["native"]["fcstd_base64"], second["native"]["fcstd_base64"])
            self.assertEqual(first["result"]["parent"], second["result"]["parent"])
            self.assertEqual(api.call_count, 2)
            trace = list(owner.tools.diagnostics)
            before = artifacts(self.folder)
            trial = self.output / rid
            snapshot = trial / "candidate/snapshot"
            base = owner.tools._base
            claim, receipt = self.output / f".{rid}.claim", trial / "result.json"
            doc, manifest = snapshot / "model.FCStd", snapshot / "manifest.json"
            child = doc.read_bytes()
            raw = manifest.read_bytes()
            sibling_bytes = decoded(second["native"]["fcstd_base64"], 32768)
            sibling_manifest = decoded(second["native"]["manifest_base64"], 65536)
            faults = [
                (claim, None), (claim, claim.read_bytes()[:65]), (claim, claim.read_bytes()[:-1]),
                (claim, "symlink"), (claim, b"0" * 64 + claim.read_bytes()[64:]),
                (receipt, None), (receipt, receipt.read_bytes() + b" "), (receipt, "symlink"),
                (receipt, (self.output / sibling["request_id"] / "result.json").read_bytes()),
                (doc, None), (doc, b""), (doc, b"1" * 32769), (doc, child[:-1] + bytes([child[-1] ^ 1])),
                (doc, "symlink"), (doc, "hardlink"), (doc, upload), (doc, (base / "model.FCStd").read_bytes()),
                (doc, sibling_bytes), (manifest, None), (manifest, b""), (manifest, b" " * 65537),
                (manifest, raw + b" "), (manifest, "hardlink"), (manifest, "symlink"),
                (manifest, sibling_manifest), (manifest, (base / "manifest.json").read_bytes()),
                (snapshot, "symlink"), (trial, "symlink"), (base / "model.FCStd", child),
                (base / "manifest.json", "symlink"), (base / "provenance.json", b"{}"),
                (snapshot / "section/section.json", b"{}"), (snapshot.parent / "source/model.py", b""),
                *((snapshot / name, b"changed") for name in first["files"]),
            ]
            with patch.object(bridge, "_edit") as called, patch("subprocess.run") as process:
                self.assertEqual(send(job), first)
                for number, (path, value) in enumerate(faults):
                    with self.subTest(fault=number, member=path.name), substitute(path, value):
                        self.refused(send(job), rid)
                # Even a matching disk completion cannot replace the live receipt.
                fake = {**read(receipt), "extra": "replaced"}
                records = f"{fake['job_sha256']}\n{fingerprint(fake)}\n".encode()
                with (substitute(receipt, json.dumps(fake, sort_keys=True).encode()),
                      substitute(claim, records)):
                    self.refused(send(job), rid)
                with substitute(trial, None), substitute(claim, None):
                    self.refused(send(job), rid)
                for altered in ({**sibling, "request_id": rid}, {**job, "expected_old_mm": 3},
                                {**job, "inspection": {**pick, "session_id": uid()}},
                                {**job, "decision": {**job["decision"], "selection_id": "0" * 64}},
                                {**job, "lineage": {**job["lineage"], "root_id": uid()}},
                                {**job, "path": "model.FCStd"}, {**job, "origin": {"request_id": rid}}):
                    self.refused(send(altered), rid)
                for invalid in ("../" + rid, "{" + rid + "}", "", rid.replace("-", "")):
                    self.refused(send({**job, "request_id": invalid}), invalid)
                self.assertEqual(send(job), first)
                self.assertEqual(send(sibling), second)
                called.assert_not_called()
                process.assert_not_called()
            self.assertEqual(trace, owner.tools.diagnostics)
            self.assertEqual(api.call_count, 2)
            self.assertEqual(artifacts(self.folder), before)
            self.assertEqual(manifest.read_bytes(), raw)
            print("Verified", len(faults), "disk faults and two independent receipts, no fallback or CAD rerun")

    def test_no_cross_owner_or_partial_packaging(self):
        with imported(self.folder, self.paths[1].read_bytes()) as (owner, pick, send, _):
            job = edit(pick, 1.5)
            rid = job["request_id"]
            packet = send(job)
            tools = owner.tools
            files = {name: b64decode(data) for name, data in packet["files"].items()}
            mark = json.loads(files["provenance.json"])["mark"]
            task = dict(request_id=rid, inspection=mark["inspection"], decision=mark["decision"],
                        expected_old_mm=job["expected_old_mm"])
            receipt = read(self.output / rid / "result.json")

            def pack(frozen=task, result=receipt, evidence=files):
                return sealed_native(tools, self.output, frozen, result, evidence)

            self.assertEqual(pack(), packet["native"])
            with self.assertRaises(ValueError):
                pack(frozen=job)
            for field, value in (("request_id", uid()), ("expected_old_mm", 1),
                                 ("decision", {**task["decision"], "selection_id": "0" * 64}),
                                 ("inspection", {**task["inspection"], "anchor_mm": [0, 0, 0]})):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    pack(frozen={**task, field: value})
            for field, value in (("candidate_id", tools._version["identity"]["preview_id"]),
                                 ("status", "rejected"), ("version", tools._version),
                                 ("parent", receipt["version"]), ("snapshot", str(tools._base))):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    pack(result={**receipt, field: value})
            for name in files:
                with self.subTest(missing=name), self.assertRaises(ValueError):
                    pack(evidence={k: v for k, v in files.items() if k != name})
                with self.subTest(changed=name), self.assertRaises(ValueError):
                    pack(evidence={**files, name: files[name] + b"x"})
            with self.assertRaises(ValueError):
                pack(evidence={**files, "model.FCStd": b""})

            # Check the measurements independently of file-level rejection.
            original = read(tools._base / "provenance.json")
            manifest = json.loads(b64decode(packet["native"]["manifest_base64"]))
            for name, fields, wrong in (
                ("provenance.json", ("mark", "request_id"), uid()),
                ("provenance.json", ("mark", "inspection", "binding"), {}),
                ("provenance.json", ("mark", "selection", "reference"), {}),
                ("provenance.json", ("expected_old_mm",), 0),
                ("readback.json", ("native_file_sha256",), tools._version["fcstd_sha256"]),
                ("readback.json", ("floor_z_mm",), -1),
                ("diff/diff.json", ("changes", 0, "regions", "removed", "bbox_mm", "min", 0), 0),
            ):
                record = target = json.loads(files[name])
                for field in fields[:-1]:
                    target = target[field]
                target[fields[-1]] = wrong
                with self.subTest(mismatch=fields), self.assertRaises(ValueError):
                    native_export._check_edit(tools, task, receipt, original, manifest,
                                              {**files, name: json.dumps(record).encode()})

            # A clean archive on disk cannot bless swapped bytes at point of read.
            snapshot = self.output / rid / "candidate/snapshot"
            real_read = native_export._read
            for name in ("model.FCStd", "manifest.json"):
                def swapped(path, *, limit):
                    actual = real_read(path, limit=limit)
                    return (tools._base / name).read_bytes() if path == snapshot / name else actual

                with self.subTest(swap=name), patch.object(native_export, "_read", side_effect=swapped):
                    self.refused(send(job), rid)

            fake = bridge.PocketImport(owner.root, owner.project_id, owner.session_id, VERIFIED_PACKAGE)
            fake.tools = tools
            for source, out in ((None, self.output), (fake, self.output), (owner, self.folder / "other")):
                with self.assertRaises(ValueError):
                    bridge._reply(tools, 1234, job, out, source)
            with patch("subprocess.run") as process:
                truncated = decoded(packet["native"]["fcstd_base64"], 32768)[1:]
                with self.assertRaises(ValueError):
                    measure_copy(truncated, expected_sha256=receipt["version"]["fcstd_sha256"])
                process.assert_not_called()
            with patch.object(owner, "project_id", uid()):
                self.refused(send(job), rid)
            with patch.object(owner, "_receipts", {}):
                self.refused(send(job), rid)
            self.assertEqual(send(job), packet)

    def test_stale_and_inadmissible_edits_do_not_supply_native(self):
        with imported(self.folder, self.paths[0].read_bytes()) as (owner, pick, send, _):
            before = list(owner.tools.diagnostics)
            for name, value in (("session_id", uid()), ("manifest_sha256", "0" * 64),
                                ("anchor_mm", [0, 0, 0]), ("binding", {})):
                altered = edit({**pick, name: value}, 2)
                self.refused(send(altered), altered["request_id"])
            for name, value in (("expected_old_mm", 3), ("origin", {"request_id": uid()}),
                                ("native", {"schema": "rect-pocket-native/v1"})):
                altered = {**edit(pick, 2), name: value}
                self.refused(send(altered), altered["request_id"])
            too_deep = edit(pick, 8)
            rejected = send(too_deep)
            self.assertEqual(rejected["result"]["status"], "rejected")
            self.assertNotIn("native", rejected)
            self.assertFalse(rejected.get("files"))
            after = list(owner.tools.diagnostics)
            self.assertEqual(send(too_deep), rejected)
            self.assertEqual(owner.tools.diagnostics, after)
            self.assertFalse(list(self.output.rglob("model.FCStd")))
            self.assertNotIn("freecad_process", {event["stage"] for event in owner.tools.diagnostics[len(before):]})

    def test_fixed_producer_still_has_review_assets_only(self):
        tools = R1Tools(self.folder / "r1")
        pick = dict(cad_reference=tools.inspect()["reference"], anchor_mm=[8.5, 11, 13],
                    manifest_sha256=tools._version["manifest_sha256"], cad_identity=tools._version["identity"],
                    intent="inspect", write_supported=False, source_context={"base_preview_id": uid()},
                    driver=dict(name="Left.Height", frame="assembly", axis="Z", value_mm=10, dependents=[]),
                    feature="left", normal=[0, 0, 1])
        with channel(tools, self.output) as send, patch.object(bridge, "_current", return_value=True):
            job = edit(pick, 1)
            packet = send(job)
            self.assertEqual(set(packet), {"result", "files"})
            self.assertEqual(packet["result"]["status"], "preview_only")
            self.assertEqual(set(packet["files"]), set(bridge.EVIDENCE))
            for name in REVIEW:
                self.assertEqual(b64decode(packet["files"][name]),
                                 read_trial_artifact(self.output, request_id=job["request_id"], name=name))
            with self.assertRaises(ValueError):
                read_trial_artifact(self.output, request_id=job["request_id"], name="model.FCStd")
            forged = read(self.output / job["request_id"] / "result.json")
            forged["version"]["identity"]["version"] = "rect-pocket-v2"
            with patch.object(bridge, "_edit", return_value=forged):
                self.refused(send(job), job["request_id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

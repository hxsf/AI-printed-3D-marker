"""Opt-in real FreeCAD acceptance. Typed proposals only, no browser or provider."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import cadquery as cq

from cad_samples.freecad_pcb.archive import fingerprint, frozen, pin
from cad_samples.freecad_pcb.host import read_trial_artifact, run_trial
from cad_samples.generate import artifacts, compare_parts
from cad_samples.mesh import read_glb
from cad_samples.selected_drivers import PartDesignTools, R1Tools, inspect_target, preview_edit, verify
from cad_samples.selected_drivers.partdesign import EXAMPLE
from cad_samples.snapshot import digest, load_snapshot, write_json

ROOT = "306020ed8e32439d9e211ee474dcdd59bb95dcfc9c43bcc68771ea9c675c7c85"
BREP = "b67e2d9ebfc48b871e7b35d27958d93d5a298876207f2efc4b144cebfb03979c"
SOURCE = "380248afc74e7d38ef616069e24475863457af117d8e7c17dcfc74b20092e469"
READBACK = "233e2efb6209e9d5d339742cc67d8c5e7c421373ef9c5afdb2c42181fcff1ec7"
MANIFEST = "e51c3a30159cf083b9e9efa7ef1c45ba420d058d6569ab05f995ca77fc1a8107"


def read(path):
    return json.loads(path.read_bytes())


def request(pick, target, amount=2):
    decision = {"kind": "edit", "driver_id": target["driver_id"], "selection_id": target["selection_id"],
                "op": "add", "operand_mm": amount}
    return {"request_id": str(uuid4()), "inspection": pick, "decision": decision,
            "expected_old_mm": target["current_mm"]}


# A second, independent process opens *only* the pinned original and this
# run's child, then saves and reopens a through-all negative control in scratch.
REOPEN = """
import sys, json
from hashlib import sha256
from pathlib import Path
sys.path.insert(0, "/usr/lib/freecad/lib")
import FreeCAD as App, Part
sys.path.insert(0, "/usr/share/freecad/Mod")
import Sketcher, PartDesign
pins = json.load(sys.stdin)
assert pins["root"] == "306020ed8e32439d9e211ee474dcdd59bb95dcfc9c43bcc68771ea9c675c7c85"
for name, depth, through in (("root", 15, 5), ("child", 17, 5), ("control", 15, 6)):
    path = Path(name + ".FCStd")
    assert not path.is_symlink() and sha256(path.read_bytes()).hexdigest() == pins[name]
    doc = App.openDocument(str(path.resolve()))
    doc.recompute()
    body = doc.Body.Shape.copy()
    assert doc.Body.Tip == doc.Pocket002 and doc.Pocket002.BaseFeature == doc.Pocket001
    assert doc.Pocket001.BaseFeature == doc.Pocket and doc.Pocket.BaseFeature == doc.Pad
    assert doc.Pocket.Length.Value == depth and doc.Pocket.Type == "Length"
    assert doc.Pad.Length.Value == 100 and doc.Pocket001.Length.Value == 50
    assert doc.Pocket002.Type == "ThroughAll" and doc.Pocket002.Length.Value == through
    sketches = (doc.Sketch, doc.Sketch001, doc.Sketch002, doc.Sketch003)
    assert all(s.FullyConstrained for s in sketches)
    constraints = [c.Content for s in sketches for c in s.Constraints]
    geometry = [g.Content for s in sketches for g in s.Geometry]
    if name == "root":
        assert len(constraints) == 57
        saved_constraints, saved_geometry = constraints, geometry
        doc.Pocket002.Length = 6
        doc.recompute()
        destination = Path("control.FCStd")
        doc.saveAs(str(destination.resolve()))
        pins["control"] = sha256(destination.read_bytes()).hexdigest()
    else:
        assert constraints == saved_constraints and geometry == saved_geometry
    other = Part.read("child.brep" if name == "child" else "root.brep")
    assert body.isValid() and body.cut(other).Volume < 1e-7 and other.cut(body).Volume < 1e-7
    App.closeDocument(doc.Name)
"""


class PartDesignAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workspace = TemporaryDirectory()
        cls.addClassCleanup(workspace.cleanup)
        cls.root = Path(workspace.name)
        cls.tools = PartDesignTools(cls.root / "producer")
        cls.base = cls.tools._base
        cls.original = artifacts(cls.base.parent)
        cls.catalog = cls.tools.inspect()
        cls.pick = {"cad_reference": cls.catalog["reference"], "anchor_mm": [0, 0, -14.99],
                    "manifest_sha256": cls.catalog["source_version"]["manifest_sha256"]}

    def setUp(self):
        self.output = self.root / self._testMethodName
        self.inspect_id = str(uuid4())
        self.target = inspect_target(self.tools, inspection=self.pick, output_root=self.output,
                                     request_id=self.inspect_id)
        self.assertEqual(self.target["status"], "inspected")

    def tearDown(self):
        self.assertEqual(artifacts(self.base.parent), self.original)
        self.assertEqual(digest(EXAMPLE), ROOT)

    def call(self, job):
        return run_trial(self.tools, api_port=None, job=job, output_root=self.output)

    def counts(self, rid):
        return Counter(row["stage"] for row in self.tools.diagnostics if row["request_id"] == rid)

    def test_root_binding_and_ask(self):
        self.assertEqual(self.base, self.root / "producer/base/snapshot")
        self.assertEqual(self.catalog["source_version"], pin(self.base))
        self.assertEqual(digest(self.base / "model.FCStd"), ROOT)
        self.assertEqual(digest(self.base / "model.brep"), BREP)
        self.assertEqual(digest(self.base / "readback.json"), READBACK)
        self.assertEqual(read(self.base / "manifest.json")["source"]["sha256"], SOURCE)
        self.assertEqual(self.pick["manifest_sha256"], MANIFEST)
        self.assertEqual(self.counts("startup"), {"freecad_process": 1, "recompute": 1})
        self.assertEqual(self.counts(self.inspect_id), {"native_inspect": 1})
        t = self.target
        self.assertEqual(t["root_id"], t["parent_id"])
        self.assertEqual(t["reference"], self.pick["cad_reference"])
        self.assertEqual(t["reference"]["part_id"], "Body")
        self.assertEqual((t["feature"], t["driver_id"], t["current_mm"]), ("Pocket", "Pocket.Length", 15))
        self.assertEqual(t["anchor_mm"], [0, 0, -15])
        self.assertEqual((t["normal"], t["axis"], t["frame"], t["effect_sign"]), ([0, 0, 1], "Z", "assembly", -1))
        self.assertEqual((t["ops"], t["range_mm"], t["resolution_mm"]), (["add"], [15, 17], 0.01))
        self.assertEqual(t["dependents"], ["Pocket001", "Pocket002"])
        self.assertEqual(t["missing"], ["operand_mm"])
        job = dict(request(self.pick, t), decision={"kind": "ask", "missing": ["operand_mm"]})
        result = self.call(job)
        self.assertEqual((result["status"], result["missing"]), ("awaiting_input", ["operand_mm"]))
        self.assertEqual(result["selection_id"], t["selection_id"])
        self.assertEqual(result, self.call(job))
        self.assertEqual(self.counts(job["request_id"]), {"native_inspect": 1})
        self.assertFalse(list(self.output.glob("*/candidate")))

    def test_edit_reopen_and_replay(self):
        job = request(self.pick, self.target)
        rid = job["request_id"]
        result = self.call(job)
        self.assertEqual(result["status"], "preview_only", result)
        self.assertIs(result["write_supported"], False)
        self.assertIs(result["confirmation_required"], True)
        self.assertEqual(result["parent"], self.tools._version)
        self.assertEqual(result["candidate_id"], result["version"]["identity"]["preview_id"])
        self.assertEqual(result["request_id"], rid)
        self.assertEqual(result["job_sha256"], fingerprint(job))
        self.assertEqual((result["root_id"], result["parent_id"]), (self.target["root_id"],) * 2)
        self.assertEqual([result[k] for k in ("before_mm", "step_mm", "after_mm", "total_mm")], [15, 2, 17, 2])
        self.assertEqual((result["pocket_depth_mm"], result["floor_z_mm"]), (17, -17))
        self.assertAlmostEqual(result["removed_mm3"], 3266.5746301, delta=1e-4)
        self.assertEqual(self.counts(rid), {"native_inspect": 1, "edit": 1, "verify": 1,
                                           "freecad_process": 1, "recompute": 3})
        candidate = self.output / result["snapshot"]
        self.assertEqual(pin(candidate), result["version"])
        for name in ("model.glb", "model.stl", "model.brep", "geometry-index.json", "provenance.json",
                     "readback.json", "diff/diff.json", "section/section.json"):
            data = read_trial_artifact(self.output, request_id=rid, name=name)
            self.assertEqual(data, (candidate / name).read_bytes())
            self.assertEqual(sha256(data).hexdigest(), result["artifacts"][name]["sha256"])
        with self.assertRaises(ValueError):
            read_trial_artifact(self.output, request_id=rid, name="model.FCStd")
        self.assertEqual(read_glb(candidate / "model.glb")[0]["asset"]["extras"]["identity"],
                         result["version"]["identity"])
        self.assertEqual(read(candidate / "section/section.json")["status"], "intersected")
        proof = read(candidate / "provenance.json")
        mark = proof["mark"]
        self.assertEqual(mark["inspection"], self.pick)
        self.assertEqual(mark["root_version"], mark["source_version"])
        self.assertEqual(mark["source_version"], result["parent"])
        self.assertEqual(mark["decision"], job["decision"])
        self.assertEqual(mark["selection"]["reference"], self.target["reference"])
        self.assertEqual(proof["native_checks"]["pocket002_type"], "ThroughAll")
        self.assertEqual(sum(proof["native_checks"]["constraint_counts"].values()), 57)
        self.assertEqual(digest(candidate / "model.FCStd"), read(candidate / "readback.json")["native_file_sha256"])
        for field in ("pocket_depth_mm", "floor_z_mm", "removed_mm3"):
            self.assertEqual(proof[field], result[field])
        self.check_geometry(candidate)
        self.reopen(candidate, result["version"]["fcstd_sha256"])
        files, events = artifacts(self.output), list(self.tools.diagnostics)
        with (patch("cad_samples.freecad_pcb.archive.load_snapshot") as load,
              patch("cad_samples.selected_drivers._resolve") as resolve,
              patch("cad_samples.selected_drivers.verify") as check,
              patch("cad_samples.selected_drivers.partdesign.subprocess.run") as native):
            self.assertEqual(self.call(dict(reversed(job.items()))), result)
            self.assertEqual(self.call(dict(job, expected_old_mm=16))["reason"], "submission_conflict")
            for fn in (load, resolve, check, native):
                fn.assert_not_called()
        self.assertEqual(events, self.tools.diagnostics)
        self.assertEqual(files, artifacts(self.output))
        self.assertEqual(len(list(self.output.glob("*/candidate"))), 1)
        with self.assertRaises(ValueError):
            verify((self.base, result["parent"]), self.target, dict(mark, after_mm=16),
                   (candidate, result["version"]))

    def check_geometry(self, candidate):
        solids = []
        for directory, volume, top in ((self.base, 583719.3669394, -15), (candidate, 580452.7923093, -17)):
            _, index, shape = load_snapshot(directory)
            self.assertNotIn("parts", index)
            self.assertTrue(all(r["reference"]["part_id"] == "Body" for k in ("faces", "edges") for r in index[k]))
            self.assertEqual((len(shape.Solids()), len(shape.Faces()), len(shape.Edges())), (1, 23, 63))
            self.assertAlmostEqual(shape.Volume(), volume, delta=1e-4)
            edge, = cq.Edge.makeLine((0, 0, 1), (0, 0, -101)).intersect(shape).Edges()
            self.assertAlmostEqual(edge.BoundingBox().zmin, -100, delta=1e-5)
            self.assertAlmostEqual(edge.BoundingBox().zmax, top, delta=1e-5)
            self.assertAlmostEqual(edge.Length(), 100 + top, delta=1e-5)
            solids.append(shape)
        before, after = solids
        self.assertAlmostEqual(after.cut(before).Volume(), 0, delta=1e-4)
        removed = before.cut(after)
        self.assertAlmostEqual(removed.Volume(), 3266.5746301, delta=1e-4)
        change, = read(candidate / "diff/diff.json")["changes"]
        self.assertEqual(change["part_id"], "Body")
        self.assertIsNone(change["regions"]["added"])
        region = change["regions"]["removed"]
        self.assertAlmostEqual(region["volume_mm3"], removed.Volume(), delta=1e-4)
        for key, corner in (("min", [-45, -10, -17]), ("max", [55, 10, -15])):
            for actual, wanted in zip(region["bbox_mm"][key], corner, strict=True):
                self.assertAlmostEqual(actual, wanted, delta=1e-5)
        saved = cq.Shape.importBrep(str(candidate / "diff/removed/model.brep"))
        self.assertAlmostEqual(saved.cut(removed).Volume() + removed.cut(saved).Volume(), 0, delta=1e-4)

    def reopen(self, candidate, child_pin):
        with TemporaryDirectory(dir=self.root) as tmp:
            for name, folder in (("root", self.base), ("child", candidate)):
                for suffix in ("FCStd", "brep"):
                    shutil.copyfile(folder / ("model." + suffix), Path(tmp, name + "." + suffix))
            env = {"HOME": tmp, "TMPDIR": tmp, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                   "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
            subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", REOPEN], cwd=tmp,
                           input=json.dumps({"root": ROOT, "child": child_pin}), text=True,
                           env=env, timeout=45, check=True)

    def test_closed_driver_and_selection(self):
        ref = self.pick["cad_reference"]
        rows = read(self.base / "geometry-index.json")["faces"]
        # Another real, upward-facing floor. Projection alone cannot authorize it.
        other, = [row["reference"] for row in rows if row["description"]["bbox_mm"]["min"][2]
                  == row["description"]["bbox_mm"]["max"][2] == -50]
        job = request(self.pick, self.target)
        decision = job["decision"]
        with patch("cad_samples.selected_drivers.partdesign.subprocess.run") as native:
            for pick in (dict(self.pick, manifest_sha256="0" * 64),
                         dict(self.pick, cad_reference=dict(ref, version="partdesign-v2")),
                         dict(self.pick, cad_reference=dict(ref, preview_id="preview-" + "0" * 64)),
                         dict(self.pick, cad_reference=dict(ref, geometry_sha256="0" * 64)),
                         dict(self.pick, cad_reference=other, anchor_mm=[55, 15, -50]),
                         dict(self.pick, anchor_mm=[-45, 0, -15]),  # on a boundary
                         dict(self.pick, anchor_mm=[0, 0, -14]), dict(self.pick, path="example")):
                with self.subTest(pick=pick):
                    self.assertEqual(inspect_target(self.tools, inspection=pick,
                                                    output_root=self.output)["status"], "rejected")
                    self.assertEqual(self.call(request(pick, self.target))["status"], "rejected")
            self.assertEqual(inspect_target(self.tools, inspection=self.pick, origin={},
                                            output_root=self.output)["status"], "rejected")
            proposals = [dict(decision, operand_mm=v) for v in
                         (True, "2 毫米", float("nan"), float("inf"), 0, -1, 0.001, 2.01)]
            proposals += [dict(decision, driver_id="Pocket002.Length"), dict(decision, driver_id="Pocket001.Length"),
                          dict(decision, op="set", operand_mm=17), dict(decision, selection_id="0" * 64),
                          dict(decision, text="这个槽再深一点"), "2 毫米", {"kind": "ask", "missing": ["axis"]},
                          {"kind": "reject", "reason": "outside_driver_range"}]
            for proposal in proposals:
                with self.subTest(proposal=proposal):
                    self.assertEqual(self.call(dict(job, request_id=str(uuid4()), decision=proposal))["status"],
                                     "rejected")
            for extra in ({"origin": None}, {"origin": {}}, {"expected_old_mm": 16}, {"expected_old_mm": True},
                          {"reply_to": str(uuid4())}, {"lineage": {}}, {"path": "a.FCStd"}, {"python": ""}):
                self.assertEqual(self.call(dict(job, request_id=str(uuid4()), **extra))["status"], "rejected")
            del job["expected_old_mm"]
            self.assertEqual(self.call(job)["status"], "rejected")
            native.assert_not_called()
        self.assertFalse(list(self.output.glob("*/candidate")))

    def test_off_centre_pick_and_concurrent_duplicate(self):
        pick = dict(self.pick, anchor_mm=[-0.0057, 0.0031, -15])
        job = request(pick, self.target, 1)
        self.assertEqual(self.call(job)["reason"], "stale_selection")
        rid = str(uuid4())
        target = inspect_target(self.tools, inspection=pick, output_root=self.output, request_id=rid)
        self.assertEqual(target["reference"], self.target["reference"])
        self.assertNotEqual(target["selection_id"], self.target["selection_id"])
        self.assertEqual(target["anchor_mm"], pick["anchor_mm"])
        fresh = dict(request(pick, target, 1), request_id=rid)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(self.call, (fresh, fresh))
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "preview_only")
        self.assertEqual(first["floor_z_mm"], -16)
        self.assertAlmostEqual(first["removed_mm3"], 1633.2873151, delta=1e-4)
        self.assertEqual(self.counts(rid), {"native_inspect": 2, "edit": 1, "verify": 1,
                                           "freecad_process": 1, "recompute": 3})
        self.assertEqual(len(list(self.output.glob("*/candidate"))), 1)
        damaged = shutil.copytree(self.output, self.root / "damaged")
        file = damaged / first["snapshot"] / "readback.json"
        file.chmod(0o600)
        file.write_text("{}")
        prior = list(self.tools.diagnostics)
        self.assertEqual(preview_edit(self.tools, job=fresh, output_root=damaged)["status"], "rejected")
        self.assertEqual(self.call(fresh), first)
        self.assertEqual(self.tools.diagnostics, prior)

    def test_untrusted_input_and_damaged_index(self):
        self.output.mkdir()
        fake = self.output / "not-a-document"
        fake.write_bytes(b"not the Debian example")
        with (patch("cad_samples.selected_drivers.partdesign.EXAMPLE", fake),
              patch("cad_samples.selected_drivers.partdesign.subprocess.run") as native):
            with self.assertRaises(ValueError):
                PartDesignTools(self.output)
            with self.assertRaises(ValueError):
                PartDesignTools(self.output / "empty")
            native.assert_not_called()
        copy = shutil.copytree(self.base.parent, self.output / "copied") / "snapshot"
        for key in ("part_id", "preview_id", "parts"):
            index = read(self.base / "geometry-index.json")
            if key == "parts":
                index["parts"] = ["Body"]
            else:
                index["edges"][-1]["reference"][key] = "other"
            write_json(copy / "geometry-index.json", index)
            manifest = read(copy / "manifest.json")
            manifest["artifacts"] = artifacts(copy)
            write_json(copy / "manifest.json", manifest)
            with self.assertRaises(ValueError):
                frozen(copy, pin(copy))

    def test_minimum_step_and_failed_measurement(self):
        job = request(self.pick, self.target, 0.01)
        result = preview_edit(self.tools, job=job, output_root=self.output)
        self.assertEqual(result["status"], "preview_only", result)
        self.assertEqual((result["pocket_depth_mm"], result["floor_z_mm"]), (15.01, -15.01))
        self.assertAlmostEqual(result["removed_mm3"], 16.33287315, delta=1e-4)
        prior = artifacts(self.output / result["snapshot"])

        def wrong_measurement(pairs, before, after, output):
            # Internally consistent diff, manifest and proof with the wrong
            # measured volume. The separate BREP verifier must catch this.
            report = compare_parts(pairs, before, after, output)
            report["changes"][0]["regions"]["removed"]["volume_mm3"] += 1
            write_json(output / "diff.json", report)
            return report

        bad = request(self.pick, self.target, 1)
        rid = bad["request_id"]
        with patch("cad_samples.selected_drivers.partdesign.compare_parts", wrong_measurement):
            rejected = self.call(bad)
        self.assertEqual(rejected["reason"], "verification_failed")
        self.assertIn({"request_id": rid, "stage": "verify", "outcome": "failed"}, self.tools.diagnostics)
        self.assertEqual(self.call(bad), rejected)
        self.assertEqual(self.counts(rid)["edit"], 1)
        self.assertEqual({p.name for p in (self.output / rid).iterdir()}, {"result.json"})
        self.assertEqual(prior, artifacts(self.output / result["snapshot"]))

    def test_r1_uses_same_verifier(self):
        tools = R1Tools(self.output / "r1")
        pick = {"cad_reference": tools.inspect()["reference"], "anchor_mm": [8.5, 11, 13],
                "manifest_sha256": tools._version["manifest_sha256"]}
        target = inspect_target(tools, inspection=pick, output_root=self.output)
        job = request(pick, target, 1)
        with patch("cad_samples.selected_drivers.verify", wraps=verify) as check:
            result = preview_edit(tools, job=job, output_root=self.output)
            self.assertEqual(result["status"], "preview_only", result)
            self.assertEqual(result["left_top_mm"], 14)
            self.assertAlmostEqual(result["added_mm3"], 64, delta=1e-4)
            self.assertEqual(preview_edit(tools, job=job, output_root=self.output), result)
            check.assert_called_once()

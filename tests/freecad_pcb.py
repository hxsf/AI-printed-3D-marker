"""Opt-in FreeCAD + CadQuery acceptance. No service, uploaded input or model provider."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import cadquery as cq

from cad_samples.freecad_pcb import PcbTools
from cad_samples.mesh import read_glb
from cad_samples.snapshot import digest, load_snapshot, resolve


MOVE = "把整块控制板沿装配 X 轴负方向移动 4 mm"


def read(path):
    return json.loads(path.read_text())


def files(root):
    return {str(p.relative_to(root)): digest(p) for p in root.rglob("*") if p.is_file()}


def intent(tools, feature="Board", text=MOVE):
    pick = tools.inspect()["selections"][feature]
    return tools.inspect({"selection": pick, "text": text})["mark"]


def expected_parts(x):
    # Independent CSG oracle for the *entire* final material, not the worker's metadata.
    box, cylinder = cq.Solid.makeBox, cq.Solid.makeCylinder
    board = box(16, 16, 1.6, (x - 8, 5, 11))
    panel = box(46, 2, 20)
    panel = panel.cut(cylinder(2.5, 4, (x, -1, 10), (0, 1, 0)))
    panel = panel.cut(box(3, 2, 3, (x + 4, 1, 7))).fuse(box(2, 2.5, 4, (x - 7, 1.5, 7)))
    tray = box(46, 23, 20, (0, 3, 0)).cut(box(42, 22, 20, (2, 2, 2)))
    return board, panel, tray.cut(cylinder(3, 4, (43, 13, 12), (1, 0, 0)))


# Independent, fresh FreeCAD process. Only opens the generated documents in this test's scratch.
REOPEN = """
import sys
from pathlib import Path
sys.path.insert(0, '/usr/lib/freecad/lib')
import FreeCAD as App, Part
for folder, x in [('base', 20), ('candidate', 16)]:
    path = Path(folder, 'snapshot').resolve()
    doc = App.openDocument(str(path / 'model.FCStd'))
    doc.recompute()
    assert doc.Layout.BoardX.Value == x
    for name, offset in [('Board', -8), ('KnobHole', 0), ('Recess', 4), ('Stop', -7)]:
        obj = doc.getObject(name)
        assert obj.Placement.Base.x == x + offset and len(obj.ExpressionEngine) == 1
    assert doc.CableOpening.Placement.Base.x == 43
    saved = Part.read(str(path / 'model.brep'))
    for obj, solid in zip((doc.Board, doc.Panel, doc.Housing), saved.Solids, strict=True):
        assert obj.Shape.isValid() and solid.isValid()
        assert obj.Shape.cut(solid).Volume < 1e-7 and solid.cut(obj.Shape).Volume < 1e-7
    doc.Layout.BoardX = 18
    doc.recompute()
    assert [obj.Placement.Base.x for obj in (doc.Board, doc.KnobHole, doc.Recess, doc.Stop)] == [10, 18, 22, 11]
    assert doc.CableOpening.Placement.Base.x == 43
    App.closeDocument(doc.Name)
"""


class PcbAcceptance(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = self.root / "base" / "snapshot"
        self.candidate = self.root / "candidate" / "snapshot"

    def no_candidate(self):
        self.assertEqual({p.name for p in self.root.iterdir()}, {"base"})

    def test_native_round_trip_bound_picks_and_exact_diff(self):
        tools = PcbTools(self.root, with_harness=True)
        start = files(self.base.parent)
        catalog = tools.inspect()
        self.assertEqual(catalog["driver"]["dependents"], ["KnobHole", "Recess", "Stop"])
        self.assertFalse(catalog["clearance"]["passes"])
        self.assertAlmostEqual(catalog["clearance"]["overlap_mm3"], 15.45133223538)
        mark = intent(tools)
        self.assertEqual(mark["source_version"], catalog["source_version"])
        self.assertEqual(mark["selection"]["anchor_mm"], [20, 13, 12.6])
        self.assertEqual(mark["intent"], {"kind": "translate", "axis": "X", "direction": -1,
                                          "frame": "assembly", "magnitude_mm": 4})
        request = json.loads(json.dumps({"mark": mark, "expected_old_mm": 20}))
        answer = tools.preview(request)
        self.assertEqual(answer["status"], "candidate", answer)
        self.assertEqual(answer["parent"], catalog["source_version"])
        self.assertEqual((answer["before_mm"], answer["after_mm"]), (20, 16))
        self.assertEqual(answer["clearance"]["overlap_mm3"], 0)
        self.assertAlmostEqual(answer["clearance"]["gap_mm"], 2)
        self.assertEqual(answer["delta_mm"], {
            "Board": [-4, 0, 0], "KnobHole": [-4, 0, 0], "Recess": [-4, 0, 0],
            "Stop": [-4, 0, 0], "Housing": [0, 0, 0], "CableOpening": [0, 0, 0]})
        subprocess.run(["/usr/bin/python3", "-I", "-c", REOPEN], cwd=self.root, check=True,
                       env={"HOME": str(self.root), "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"}, timeout=30)
        old_id = answer["parent"]["identity"]
        new_id = answer["version"]["identity"]
        self.assertNotEqual(old_id["preview_id"], new_id["preview_id"])
        self.assertNotEqual(old_id["geometry_sha256"], new_id["geometry_sha256"])
        for path, version, x in ((self.base, answer["parent"], 20), (self.candidate, answer["version"], 16)):
            manifest, index, shape = load_snapshot(path)
            self.assertEqual(manifest["identity"], version["identity"])
            self.assertEqual(version["manifest_sha256"], digest(path / "manifest.json"))
            self.assertEqual(version["fcstd_sha256"], digest(path / "model.FCStd"))
            self.assertEqual(index["parts"], ["Board", "Panel", "Housing"])
            self.assertEqual(manifest["base_preview_id"], None if x == 20 else old_id["preview_id"])
            for actual, expected in zip(shape.Solids(), expected_parts(x), strict=True):
                self.assertLess(actual.cut(expected).Volume(), 1e-7)
                self.assertLess(expected.cut(actual).Volume(), 1e-7)
            glb, _ = read_glb(path / "model.glb")
            self.assertEqual(glb["asset"]["extras"]["identity"], version["identity"])
            section = read(path / answer["section"])
            self.assertEqual(section["identity"], version["identity"])
            self.assertEqual(section["brep"]["sha256"], digest(path / "section/section.brep"))
            self.assertTrue(section["edges"])
            for site in read(path / "provenance.json")["selections"].values():
                self.assertEqual(resolve(path, site["reference"])["status"], "resolved")
        with self.assertRaises(ValueError):
            resolve(self.candidate, mark["selection"]["reference"])
        proof = read(self.candidate / "provenance.json")
        self.assertEqual(proof["mark"], mark)
        self.assertEqual(proof["parent"], answer["parent"])
        diff = read(self.candidate / answer["diff"])
        self.assertEqual((diff["before"], diff["after"]), (old_id, new_id))
        self.assertEqual([row["part_id"] for row in diff["changes"]], ["Board", "Panel"])
        for row, volume in zip(diff["changes"], [102.4, 55.27364], strict=True):
            for region in row["regions"].values():
                body = cq.Shape.importBrep(str(self.candidate / "diff" / region["brep"]))
                self.assertAlmostEqual(body.Volume(), volume, delta=1e-5)
        archived = files(self.candidate.parent)
        self.assertEqual(tools.preview(request)["reason"], "candidate_exists")
        self.assertEqual(files(self.candidate.parent), archived)
        self.assertEqual(start, files(self.base.parent))

    def test_missing_evidence_or_amount_never_builds(self):
        tools = PcbTools(self.root)
        full = intent(tools)
        partial = intent(tools, text="沿装配 X 轴负方向移动")
        self.assertIsNone(partial["intent"]["magnitude_mm"])
        with patch("cad_samples.freecad_pcb.write_snapshot") as build:
            for mark, expected in [(full, ["harness_clearance_basis"]),
                                   (partial, ["magnitude_mm", "harness_clearance_basis"])]:
                actual = tools.preview({"mark": mark, "expected_old_mm": 20})
                self.assertEqual(actual, {"status": "awaiting_input", "missing": expected})
            self.assertEqual(tools.preview({"mark": full, "expected_old_mm": 20,
                                            "clearance_ok": True})["reason"], "invalid_request")
            build.assert_not_called()
        self.no_candidate()

    def test_target_intent_version_and_parameter_guards(self):
        tools = PcbTools(self.root, with_harness=True)
        catalog = tools.inspect()
        picks = catalog["selections"]
        mark = intent(tools)
        with patch("cad_samples.freecad_pcb.write_snapshot") as build:
            for pick in (None, [picks["Board"], picks["KnobHole"]], {}):
                self.assertEqual(tools.inspect({"selection": pick, "text": MOVE})["missing"], ["single_target"])
            for text in ("改一下", "向左移 4 mm", MOVE + "，再改一下槽", MOVE + "\nexec()"):
                self.assertEqual(tools.inspect({"selection": picks["Board"], "text": text})["missing"],
                                 ["explicit_intent"])
            for name in ("Recess", "Stop", "KnobHole", "Housing", "CableOpening"):
                result = tools.preview({"mark": intent(tools, name), "expected_old_mm": 20})
                expected = "fixed_feature" if name in ("Housing", "CableOpening") else "dependent_feature"
                self.assertEqual(result["reason"], expected)
            for axis in ("Y", "Z"):
                other = intent(tools, text=f"沿装配 {axis} 轴正方向移动 1 mm")
                self.assertEqual(other["intent"]["direction"], 1)
                self.assertEqual(tools.preview({"mark": other, "expected_old_mm": 20})["reason"], "unsupported_axis")
            for text, op in (("这片加料", "add"), ("这片去料", "remove"), ("这片保留", "preserve")):
                opinion = tools.inspect({"selection": picks["Housing"], "text": text})
                self.assertEqual(opinion["status"], "annotation_only")
                self.assertEqual(opinion["mark"]["intent"], {"kind": "region_feedback", "operation": op})
                self.assertEqual(tools.preview({"mark": opinion["mark"], "expected_old_mm": 20})["reason"],
                                 "annotation_only")
            for field, key, value, reason in (
                ("source_version", "manifest_sha256", "0" * 64, "stale_version"),
                ("source_version", "fcstd_sha256", "0" * 64, "stale_version"),
                ("selection", "anchor_mm", [20, 13, 0], "unresolved_selection"),
                ("selection", "reference", picks["Stop"]["reference"], "unresolved_selection"),
                ("selection", "feature", "Board2", "unresolved_selection"),
                ("intent", "direction", 1, "mark_mismatch"),
                ("intent", "magnitude_mm", 8, "mark_mismatch"),
                ("intent", "python", "print(1)", "mark_mismatch"),
            ):
                altered = deepcopy(mark)
                altered[field][key] = value
                self.assertEqual(tools.preview({"mark": altered, "expected_old_mm": 20})["reason"], reason)
            one = intent(tools, text="沿装配 X 轴负方向移动 1 mm")
            one["intent"]["magnitude_mm"] = True
            self.assertEqual(tools.preview({"mark": one, "expected_old_mm": 20})["reason"], "mark_mismatch")
            stale = deepcopy(mark)
            stale["selection"]["reference"]["preview_id"] = "old"
            self.assertEqual(tools.preview({"mark": stale, "expected_old_mm": 20})["reason"], "stale_version")
            self.assertEqual(tools.preview({"mark": mark})["missing"], ["expected_old_mm"])
            for old in (19, 20.001, "20", True, float("nan")):
                self.assertEqual(tools.preview({"mark": mark, "expected_old_mm": old})["reason"], "stale_parameter")
            partial = intent(tools, text="沿装配 X 轴负方向移动")
            self.assertEqual(tools.preview({"mark": partial, "expected_old_mm": 20})["missing"], ["magnitude_mm"])
            for amount in ("0", "10"):
                far = intent(tools, text=f"沿装配 X 轴负方向移动 {amount} mm")
                self.assertEqual(tools.preview({"mark": far, "expected_old_mm": 20})["reason"], "outside_driver_range")
            build.assert_not_called()
        self.no_candidate()

    def test_corruption_is_rejected_before_freecad(self):
        tools = PcbTools(self.root, with_harness=True)
        mark = intent(tools)
        with patch("cad_samples.freecad_pcb.write_snapshot") as build:
            for name in ("model.FCStd", "model.brep", "geometry-index.json", "manifest.json",
                         "provenance.json", "../source/layout.json"):
                path = self.base / name
                original = path.read_bytes()
                path.write_bytes(b"null" if name == "manifest.json" else original + b" ")
                self.assertEqual(tools.preview({"mark": mark, "expected_old_mm": 20})["reason"], "source_changed")
                path.write_bytes(original)
            build.assert_not_called()
        self.no_candidate()

    def test_failed_verification_and_near_miss_leave_nothing(self):
        tools = PcbTools(self.root, with_harness=True)
        start = files(self.base.parent)
        with patch("cad_samples.freecad_pcb.archive.compare_parts", side_effect=RuntimeError("CAD error")):
            failed = tools.preview({"mark": intent(tools), "expected_old_mm": 20})
            self.assertEqual(failed["reason"], "verification_failed")
        self.no_candidate()
        short = intent(tools, text="沿装配 X 轴负方向移动 2.9 mm")
        self.assertEqual(tools.preview({"mark": short, "expected_old_mm": 20})["reason"], "insufficient_clearance")
        self.no_candidate()
        self.assertEqual(start, files(self.base.parent))
        enough = intent(tools, text="沿装配 X 轴负方向移动 3 mm")
        preview = tools.preview({"mark": enough, "expected_old_mm": 20})
        self.assertEqual(preview["after_mm"], 17)
        self.assertAlmostEqual(preview["clearance"]["gap_mm"], 1)

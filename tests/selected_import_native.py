"""Opt-in real FreeCAD 1.0 acceptance for the restricted local import and edit.

The selected archives are only read as ZIP/XML. Independent native readback
below receives copies of the host's *generated* root and candidate only.
"""

from base64 import b64decode
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
import math
from pathlib import Path
import runpy
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4
import warnings
import xml.etree.ElementTree as ET
import zipfile

import cadquery as cq

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from selected_import_docs import make_documents

from cad_samples.freecad_pcb.archive import fingerprint, frozen, pin
from cad_samples.freecad_pcb.host import read_trial_artifact, run_trial
from cad_samples.generate import artifacts, compare_parts
from cad_samples.mesh import read_glb
from cad_samples.selected_drivers import RectPocketTools, UnsupportedFCStd, inspect_target, preview_edit, verify
from cad_samples.selected_drivers.rect_input import parse
from cad_samples.snapshot import write_json

PREPARE = runpy.run_path(str(ROOT / "web/scripts/seed-multipart.py"))["prepare"]
CASES = (
    ("Alpha", [8000, 5000, 1200, 1100, 800, 2500, 1600, 400], 2, 46400, 45600, 800),
    ("Beta", [6600, 4200, 900, 2700, 1700, 1900, 1200, 325], 1.5, 24207, 23865, 342),
)

REOPEN = """
from hashlib import sha256
import json, sys
from pathlib import Path
sys.path.insert(0, "/usr/lib/freecad/lib")
import FreeCAD as App, Part, Sketcher
sys.path.insert(0, "/usr/share/freecad/Mod")
import PartDesign

observed = []
shapes = []
for filename, expected in zip(("root.FCStd", "child.FCStd"), json.load(sys.stdin), strict=True):
    path = Path(filename).resolve(strict=True)
    assert sha256(path.read_bytes()).hexdigest() == expected
    doc = App.openDocument(str(path))
    doc.recompute()
    b, s, g, p = doc.Body, doc.Stock, doc.Sketch, doc.Pocket
    assert b.Tip == p and b.Group == [s, g, p] and p.BaseFeature == s and p.Profile[0] == g
    assert p.TypeId == "PartDesign::Pocket" and p.Type == "Length" and not p.getEditorMode("Length")
    assert not any(o.ExpressionEngine for o in doc.Objects)
    assert not p.Reversed and not p.Midplane and not p.Suppressed and not p.UseCustomVector
    assert not g.ConstraintCount and g.GeometryCount == 4
    body = b.Shape.copy()
    assert body.isValid() and len(body.Solids) == 1
    face, = [f for f in body.Faces if f.normalAt(0, 0).z > 0.999999 and f.BoundBox.ZMax < -0.001]
    q = face.BoundBox
    cx, cy = (q.XMin + q.XMax) / 2, (q.YMin + q.YMax) / 2
    line = Part.makeLine(App.Vector(cx, cy, -51), App.Vector(cx, cy, 1))
    segment, = body.common(line).Edges
    observed.append([s.Length.Value, s.Width.Value, s.Height.Value, q.XMin, q.YMin, q.XLength, q.YLength,
                     p.Length.Value, q.ZMin, q.ZMax, face.Area, body.Volume, segment.Length])
    shapes.append(body)
    App.closeDocument(doc.Name)
    assert sha256(path.read_bytes()).hexdigest() == expected
removed = shapes[0].cut(shapes[1])
box = removed.BoundBox
observed.append([removed.Volume, shapes[1].cut(shapes[0]).Volume, box.XMin, box.YMin, box.ZMin,
                 box.XMax, box.YMax, box.ZMax])
Path("observed.json").write_text(json.dumps(observed, allow_nan=False))
"""


def read(path):
    return json.loads(path.read_bytes())


def uid():
    return str(uuid4())


def generate(root, data):
    return RectPocketTools(root, data=data, request_id=uid(), input_sha256=sha256(data).hexdigest())


def pick_for(tools):
    catalog = tools.inspect()
    _, _, _, x, y, dx, dy, d = tools.binding["dims100"]
    return {"cad_reference": catalog["reference"], "manifest_sha256": catalog["source_version"]["manifest_sha256"],
            "anchor_mm": [(2 * x + dx) / 200, (2 * y + dy) / 200, -d / 100], "binding": tools.binding}


def job_for(pick, target, amount):
    return {"request_id": uid(), "inspection": pick, "expected_old_mm": target["current_mm"],
            "decision": {"kind": "edit", "op": "add", "operand_mm": amount, "driver_id": target["driver_id"],
                         "selection_id": target["selection_id"]}}


def native_reopen(root, child, input_sha256):
    with TemporaryDirectory() as scratch:
        work = Path(scratch)
        pins = []
        for (snapshot, version), name in zip((root, child), ("root.FCStd", "child.FCStd"), strict=True):
            generated = (snapshot / "model.FCStd").read_bytes()
            expected = version["fcstd_sha256"]
            if expected == input_sha256 or sha256(generated).hexdigest() != expected:
                raise ValueError("Refusing to open anything but the two generated documents")
            (work / name).write_bytes(generated)
            pins.append(expected)
        env = {"HOME": scratch, "TMPDIR": scratch, "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin",
               "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
        result = subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", REOPEN], cwd=work, env=env,
                                input=json.dumps(pins), capture_output=True, text=True, timeout=45)
        if result.returncode:
            raise AssertionError(result.stderr)
        return read(work / "observed.json")


class NativeImport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name)
        cls.files = []
        for i, file in enumerate(make_documents(cls.work / "input")):
            other = cls.work / str(i) / "same.FCStd"
            other.parent.mkdir()
            cls.files.append(file.rename(other))
        with zipfile.ZipFile(cls.files[0]) as archive:
            cls.xml, cls.names = archive.read("Document.xml"), archive.namelist()

    def setUp(self):
        tmp = TemporaryDirectory(dir=self.work)
        self.addCleanup(tmp.cleanup)
        self.current = Path(tmp.name)
        self.output = self.current / "receipts"

    def close_values(self, values, expected):
        for value, want in zip(values, expected, strict=True):
            self.assertAlmostEqual(value, want, delta=1e-5)

    def test_two_real_documents_and_replays(self):
        for original, case in zip(self.files, CASES, strict=True):
            with self.subTest(name=case[0]):
                self.exercise(original, *case)

    def exercise(self, original, key, dims, step, initial_volume, final_volume, removed):
        data = original.read_bytes()
        expected_input = sha256(data).hexdigest()
        chain = [prefix + key for prefix in ("Piece", "Stock", "Outline", "Recess")]
        binding = {"kind": "rect-pocket-v1", "dims100": dims, "input_sha256": expected_input,
                   "chain_sha256": fingerprint(chain)}
        request_id = uid()
        length, width, t, x, y, dx, dy, before = [v / 100 for v in dims]
        after = before + step
        with patch("subprocess.run", wraps=subprocess.run) as native:
            tools = RectPocketTools(self.current / key, data=data, request_id=request_id, input_sha256=expected_input)
            root, version = tools._base, tools._version
            initial = artifacts(root.parent)
            self.assertEqual(stat.S_IMODE(root.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((root / "model.FCStd").stat().st_mode), 0o400)
            self.assertEqual(pin(root), version)
            self.assertNotEqual(version["fcstd_sha256"], expected_input)
            self.assertEqual(tools.binding, binding)
            identity, declared_base, packet = PREPARE(root, root.parent / "source")
            self.assertIsNone(declared_base)
            self.assertEqual(identity, version["identity"])
            self.assertEqual(identity["model_uid"], "local-pocket-" + request_id)
            self.assertEqual(identity["version"], "rect-pocket-v1")
            self.assertEqual(identity["part_id"], "Body")
            self.assertLess(len(json.dumps(packet)), 8 * 1024**2)
            self.assertEqual(b64decode(packet["artifacts"]["model.FCStd"]), (root / "model.FCStd").read_bytes())
            self.assertEqual(set(packet["source_files"]), {"layout.json", "model.py", "inventory.json"})
            declaration = b64decode(packet["source_files"]["model.py"]).decode()
            self.assertEqual(declaration, 'ROOT_SHA256 = "' + version["fcstd_sha256"] + '"\n')
            self.assertEqual(read(root / "provenance.json")["binding"], binding)
            for file in root.parent.rglob("*"):
                if file.is_file():
                    contents = file.read_bytes()
                    self.assertNotIn(data, contents)
                    for name in chain:
                        self.assertNotIn(name.encode(), contents)

            pick = pick_for(tools)
            target = inspect_target(tools, inspection=pick, output_root=self.output)
            self.assertEqual(target["status"], "inspected")
            self.assertEqual(target["reference"], pick["cad_reference"])
            self.close_values(target["anchor_mm"], pick["anchor_mm"])
            self.assertEqual((target["driver_id"], target["feature"], target["current_mm"]),
                             ("Pocket.Length", "Pocket", before))
            self.assertEqual((target["ops"], target["resolution_mm"], target["range_mm"]),
                             (["add"], 0.01, [before, t - 1]))
            self.assertEqual((target["axis"], target["frame"], target["normal"], target["effect_sign"]),
                             ("Z", "assembly", [0, 0, 1], -1))
            self.assertEqual((target["dependents"], target["missing"]), ([], ["operand_mm"]))
            self.assertNotIn("binding", target)

            def trial(job):
                return run_trial(tools, api_port=None, job=job, output_root=self.output)

            job = job_for(pick, target, step)
            ask = dict(job, request_id=uid(), decision={"kind": "ask", "missing": ["operand_mm"]})
            pending = trial(ask)
            self.assertEqual((pending["status"], pending["missing"]), ("awaiting_input", ["operand_mm"]))
            self.assertFalse((self.output / ask["request_id"] / "candidate").exists())
            self.assertEqual(native.call_count, 1)
            # A simultaneous duplicate and a later replay must both reuse the same claim.
            with ThreadPoolExecutor(max_workers=2) as pool:
                result, duplicate = pool.map(trial, [job, deepcopy(job)])
            self.assertEqual(result, duplicate)
            self.assertEqual(result["status"], "preview_only", result)
            self.assertIs(result["confirmation_required"], True)
            self.assertIs(result["write_supported"], False)
            self.assertEqual(result["parent"], version)
            self.assertEqual(result["version"]["identity"]["version"], "rect-pocket-v2")
            self.assertEqual(result["version"]["identity"]["model_uid"], identity["model_uid"])
            self.assertEqual(result["root_id"], result["parent_id"])
            self.assertEqual(result["root_id"], identity["preview_id"])
            self.assertEqual(result["candidate_id"], result["version"]["identity"]["preview_id"])
            self.assertEqual([result[k] for k in ("before_mm", "step_mm", "total_mm", "after_mm", "floor_z_mm")],
                             [before, step, step, after, -after])
            self.assertAlmostEqual(result["removed_mm3"], removed, delta=1e-4)
            prior = list(tools.diagnostics)
            self.assertEqual(trial(job), result)
            self.assertEqual(trial(ask), pending)
            self.assertEqual(trial(dict(job, expected_old_mm=before + 1))["reason"], "submission_conflict")
            self.assertEqual(tools.diagnostics, prior)
            self.assertEqual(native.call_count, 2)
            for invocation, depth in zip(native.call_args_list, (before, after), strict=True):
                self.assertEqual(invocation.args[0][:3], ["/usr/bin/python3", "-I", "-B"])
                self.assertEqual(json.loads(invocation.kwargs["input"]), [dims, round(depth * 100)])
                self.assertNotIn("OPENAI_API_KEY", invocation.kwargs["env"])
                self.assertFalse(Path(invocation.kwargs["cwd"]).exists())

        rid = job["request_id"]
        candidate = self.output / rid / "candidate/snapshot"
        self.assertEqual(pin(candidate), result["version"])
        self.assertNotEqual(pin(candidate)["fcstd_sha256"], version["fcstd_sha256"])
        proof = read(candidate / "provenance.json")
        self.assertEqual(proof["mark"]["decision"], job["decision"])
        self.assertEqual(proof["mark"]["inspection"], pick)
        self.assertEqual(proof["native_checks"], {"dependents": [], "dims100": dims})
        self.assertEqual(proof["parent"], version)
        self.assertEqual(proof["expected_old_mm"], before)
        for name in ("model.brep", "model.stl", "geometry-index.json", "model.glb"):
            content = read_trial_artifact(self.output, request_id=rid, name=name)
            self.assertEqual(sha256(content).hexdigest(), result["artifacts"][name]["sha256"])
        for name in ("model.FCStd", "../model.FCStd", "source/model.py"):
            with self.assertRaises(ValueError):
                read_trial_artifact(self.output, request_id=rid, name=name)
        for path, current, depth, volume in ((root, version, before, initial_volume),
                                             (candidate, result["version"], after, final_volume)):
            manifest, index, shape = frozen(path, current, binding=binding)
            self.assertEqual(manifest["parameters"], {"units": "mm", "pocket_depth_mm": depth})
            evidence = read(path / "provenance.json")
            self.assertEqual(evidence["binding"], binding)
            self.assertEqual(evidence["root_fcstd_sha256"], version["fcstd_sha256"])
            self.assertEqual(evidence["pocket_floor_reference"]["preview_id"], current["identity"]["preview_id"])
            self.assertNotIn("parts", index)
            self.assertEqual((len(shape.Solids()), len(shape.Faces()), len(shape.Edges())), (1, 11, 24))
            self.assertAlmostEqual(shape.Volume(), volume, delta=1e-4)
            self.assertEqual(read_glb(path / "model.glb")[0]["asset"]["extras"]["identity"], current["identity"])
            cut = read(path / "section/section.json")
            self.assertEqual(cut["plane"]["origin"], [0, y + dy / 2, 0])
            self.assertEqual(cut["plane"]["normal"], [0, 1, 0])
            self.assertTrue(any(math.isclose(edge["length_mm"], dx) and
                                math.isclose(edge["start_mm"][2], -depth) for edge in cut["edges"]))
            self.assertEqual(read(path / "readback.json")["native_file_sha256"], current["fcstd_sha256"])
        old = cq.Shape.importBrep(str(root / "model.brep"))
        new = cq.Shape.importBrep(str(candidate / "model.brep"))
        self.assertAlmostEqual(new.cut(old).Volume(), 0, delta=1e-4)
        self.assertAlmostEqual(old.cut(new).Volume(), removed, delta=1e-4)
        measurements = native_reopen((root, version), (candidate, result["version"]), expected_input)
        for observed, depth, volume in zip(measurements[:2], (before, after),
                                           (initial_volume, final_volume), strict=True):
            self.close_values(observed, (length, width, t, x, y, dx, dy, depth, -depth, -depth,
                                         dx * dy, volume, t - depth))
        self.close_values(measurements[-1], (removed, 0, x, y, -after, x + dx, y + dy, -before))
        self.assertEqual(initial, artifacts(root.parent))
        self.assertEqual(original.read_bytes(), data)
        counts = Counter(row["stage"] for row in tools.diagnostics)
        self.assertTrue(all(row["outcome"] == "ok" for row in tools.diagnostics))
        self.assertEqual(counts, {"static_parse": 1, "build_root": 1, "freecad_process": 2, "recompute": 7,
                                  "native_inspect": 4, "edit": 1, "verify": 1})
        print(key, "native readback", measurements, "host calls", dict(counts), flush=True)

    def test_pinned_wrong_cut_location_is_not_published_or_retried(self):
        tools = generate(self.current / "wrong-region", self.files[1].read_bytes())
        original = artifacts(tools._base.parent)
        pick = pick_for(tools)
        target = inspect_target(tools, inspection=pick, output_root=self.output)
        job = job_for(pick, target, 1.5)

        def wrong_region(pairs, before, after, output):
            report = compare_parts(pairs, before, after, output)
            # The normal manifest and pin will cover this internally consistent
            # report, but the wrong position cannot agree with the actual BREP.
            removed = report["changes"][0]["regions"]["removed"]
            for key in ("min", "max"):
                removed["bbox_mm"][key][0] += 1
            write_json(output / "diff.json", report)
            return report

        with patch("cad_samples.selected_drivers.partdesign.compare_parts", wrong_region):
            result = preview_edit(tools, job=job, output_root=self.output)
        self.assertEqual(result["reason"], "verification_failed")
        self.assertIn({"request_id": job["request_id"], "stage": "verify", "outcome": "failed"}, tools.diagnostics)
        self.assertFalse((self.output / job["request_id"] / "candidate").exists())
        events = list(tools.diagnostics)
        self.assertEqual(preview_edit(tools, job=job, output_root=self.output), result)
        self.assertEqual(events, tools.diagnostics)
        self.assertEqual(original, artifacts(tools._base.parent))

    def synthetic_zip(self, xml=None, names=None, links=(), payload=b"inert", method=zipfile.ZIP_DEFLATED):
        # No BREP data is needed. Repackage inert bytes under the exact cache names.
        out = BytesIO()
        with warnings.catch_warnings(), zipfile.ZipFile(out, "w") as z:
            warnings.simplefilter("ignore", UserWarning)
            for name in self.names if names is None else names:
                entry = zipfile.ZipInfo(name)
                if name in links:
                    entry.external_attr = (stat.S_IFLNK | 0o777) << 16
                content = (self.xml if xml is None else xml) if name == "Document.xml" else payload
                z.writestr(entry, content, compress_type=method)
        return out.getvalue()

    def assert_unsupported(self, raw, **overrides):
        args = dict(data=raw, request_id=uid(), input_sha256=sha256(raw).hexdigest())
        args.update(overrides)
        unused = self.current / "unsupported"
        with patch("subprocess.run") as native, self.assertRaisesRegex(UnsupportedFCStd, "^unsupported_fcstd$"):
            RectPocketTools(unused, **args)
        native.assert_not_called()
        self.assertFalse(unused.exists())

    def test_bad_container_and_bounded_xml(self):
        valid = self.synthetic_zip()
        self.assertEqual(parse(valid, sha256(valid).hexdigest())["dims100"], CASES[0][1])
        for options in ({"input_sha256": "f" * 64}, {"request_id": "bogus"}, {"data": bytearray(valid)}):
            self.assert_unsupported(valid, **options)
        for extra in ("Document.xml", "document.XML", "GuiDocument.xml", "unexpected", "nested/file",
                      "../member", r"dir\child", "/absolute", "cache.py", "a..b"):
            with self.subTest(extra=extra):
                self.assert_unsupported(self.synthetic_zip(names=self.names + [extra]))
        # Conflicting local/central names, encryption and a false uncompressed XML size.
        bad_name = valid.replace(b"Document.xml", b"Document.XML", 1)
        encrypted = bytearray(valid)
        encrypted[6] |= 1
        encrypted[encrypted.index(b"PK\x01\x02") + 8] |= 1
        size = bytearray(valid)
        size[22:26] = (1000).to_bytes(4, "little")
        directory = size.index(b"PK\x01\x02")
        size[directory+24:directory+28] = (1000).to_bytes(4, "little")
        archives = [b"", b"not a ZIP", b"x" * 32769, valid + b"x", valid[:-9], b"x" + valid,
                    bad_name, bytes(encrypted), bytes(size), self.synthetic_zip(names=self.names[:-1]),
                    self.synthetic_zip(names=self.names + [f"entry{i}" for i in range(20)]),
                    self.synthetic_zip(links={self.names[2]}), self.synthetic_zip(method=zipfile.ZIP_BZIP2),
                    self.synthetic_zip(payload=b"A" * 100000), self.synthetic_zip(payload=b"B" * 30000)]
        for i, raw in enumerate(archives):
            with self.subTest(archive=i):
                self.assert_unsupported(raw)

        def before_root(prefix):
            return self.xml.replace(b"<Document ", prefix + b"<Document ", 1)

        def inside_root(content):
            return self.xml.replace(b"</Document>", content + b"</Document>")

        invalid_xml = [
            self.xml[:35], self.xml.replace(b"utf-8", b"latin1"), self.xml.replace(b"Alpha", b"\xff"),
            before_root(b'<!DOCTYPE Document [<!ENTITY inert "ok">]>'), before_root(b"<!DOCTYPE Document>"),
            before_root(b"<?test inert?>"), inside_root(b'<xi:include xmlns:xi="http://www.w3.org/2001/XInclude"/>'),
            inside_root(b"<x>" * 25 + b"</x>" * 25), inside_root(b"<x/>" * 1600),
            inside_root(b" " * (256 * 1024)), self.xml.replace(b"PieceAlpha", b"x" * 513),
            self.xml.replace(b'SchemaVersion="4"', b'SchemaVersion="3"'),
            self.xml.replace(b'ProgramVersion="1.0R"', b'ProgramVersion="1.1R"'),
            self.xml.replace(b'FileVersion="1"', b'FileVersion="2"'),
        ]
        for i, raw in enumerate(invalid_xml):
            with self.subTest(xml=i):
                self.assert_unsupported(self.synthetic_zip(raw))

    def test_reject_unknown_or_contradictory_native_features_before_launch(self):
        # Structural defects only. Never test by executing a macro or opening the input.
        sketch = "./ObjectData/Object[@name='OutlineAlpha']/Properties/"
        pocket = "./ObjectData/Object[@name='RecessAlpha']/Properties/"
        stock = "./ObjectData/Object[@name='StockAlpha']/Properties/"
        body = "./ObjectData/Object[@name='PieceAlpha']/Properties/"
        geom = sketch + "Property[@name='Geometry']/GeometryList/Geometry/"
        for path, attr, value in (
                ("./Objects/Object", "type", "PartDesign::Pad"),
                ("./Objects/Object", "name", "RecessAlpha"),
                ("./Objects/ObjectDeps/Dep", "Name", "Origin"),
                ("./ObjectData/Object", "name", "Undeclared"),
                (".//Extension", "type", "CustomExtension"),
                (".//Property", "script", "unused"),
                (".//Property", "name", "UnknownProperty"),
                (".//ExpressionEngine", "count", "1"),
                (body + "Property[@name='Tip']/Link", "value", "StockAlpha"),
                (body + "Property[@name='Group']/LinkList/Link", "value", "RecessAlpha"),
                (body + "Property[@name='Placement']/PropertyPlacement", "Q0", ".5"),
                (stock + "Property[@name='Length']/Float", "value", "9.99"),
                (stock + "Property[@name='Width']/Float", "value", "200.01"),
                (stock + "Property[@name='Height']/Float", "value", "Nan"),
                (stock + "Property[@name='Placement']/PropertyPlacement", "Pz", "-13"),
                (stock + "Property[@name='AttachmentSupport']/LinkSubList", "count", "1"),
                (sketch + "Property[@name='Placement']/PropertyPlacement", "Px", "1"),
                (sketch + "Property[@name='AttachmentOffset']/PropertyPlacement", "Py", "0.01"),
                (sketch + "Property[@name='Constraints']/ConstraintList", "count", "1"),
                (sketch + "Property[@name='ExternalGeometry']/LinkSubList", "count", "1"),
                (geom + "Construction", "value", "1"),
                (geom + "GeoExtensions/GeoExtension", "geometryModeFlags", "0" * 30 + "10"),
                (geom + "LineSegment", "StartZ", "1"),
                (geom + "LineSegment", "EndY", "10"),
                (geom + "LineSegment", "StartX", "12"),
                (pocket + "Property[@name='Profile']/LinkSub", "value", "StockAlpha"),
                (pocket + "Property[@name='BaseFeature']/Link", "value", "PieceAlpha"),
                (pocket + "Property[@name='Type']/Integer", "value", "1"),
                (pocket + "Property[@name='Direction']/PropertyVector", "valueZ", "1"),
                (pocket + "Property[@name='Placement']/PropertyPlacement", "Pz", "0"),
                (pocket + "Property[@name='Offset']/Float", "value", "1"),
                (pocket + "Property[@name='TaperAngle']/Float", "value", "0.1"),
                (pocket + "Property[@name='Length']", "type", "App::PropertyFloat"),
                (pocket + "Property[@name='AlongSketchNormal']/Bool", "value", "false"),
                *((pocket + f"Property[@name='{key}']/Bool", "value", "true")
                  for key in ("Suppressed", "Reversed", "Midplane", "UseCustomVector")),
                *((pocket + "Property[@name='Length']/Float", "value", v)
                  for v in ("0", "0.09", "11", "12", "13", "true", "1e9999", "3.159", "4.0000000000000001"))):
            with self.subTest(path=path, attr=attr, value=value):
                doc = ET.fromstring(self.xml)
                elem = doc.find(path)
                self.assertNotEqual(elem.get(attr), value)
                elem.set(attr, value)
                self.assert_unsupported(self.synthetic_zip(ET.tostring(doc, encoding="utf-8")))
        for path, tag in (("./Objects", "Object"), (pocket[:-1], "Property"), (".//ExpressionEngine", "Expression")):
            doc = ET.fromstring(self.xml)
            elem = doc.find(path)
            if tag == "Expression":
                elem.set("count", "1")
                ET.SubElement(elem, tag, path="Length", expression="1 + 1")
            else:
                elem.append(deepcopy(elem.find(tag)))
                elem.set("Count", str(int(elem.get("Count")) + 1))
            self.assert_unsupported(self.synthetic_zip(ET.tostring(doc, encoding="utf-8")))

    def test_binding_face_and_driver_are_closed(self):
        data = self.files[0].read_bytes()
        tools = generate(self.current / "first", data)
        sibling = generate(self.current / "second", data)
        self.assertEqual(sibling.binding, tools.binding)
        self.assertEqual(sibling._version["identity"]["geometry_sha256"], tools._version["identity"]["geometry_sha256"])
        self.assertNotEqual(sibling._version["identity"]["preview_id"], tools._version["identity"]["preview_id"])
        pick, other = pick_for(tools), pick_for(sibling)
        binding, ref = pick["binding"], pick["cad_reference"]
        target = inspect_target(tools, inspection=pick, output_root=self.output)
        proposal = job_for(pick, target, 2)
        rows = read(tools._base / "geometry-index.json")["faces"]
        top, = [row["reference"] for row in rows if row["description"]["bbox_mm"]["min"][2] == 0]
        invalid = [other, dict(pick, cad_reference=top, anchor_mm=[4, 4, 0]),
                   dict(pick, cad_reference=dict(ref, geometry_sha256="a" * 64)),
                   dict(pick, cad_reference=dict(ref, model_uid=other["cad_reference"]["model_uid"])),
                   dict(pick, cad_reference=dict(ref, version="rect-pocket-v2")),
                   dict(pick, manifest_sha256=other["manifest_sha256"]), dict(pick, path="other"),
                   dict(pick, anchor_mm=[11, 12, -4]), dict(pick, anchor_mm=[12, 12, -1]),
                   dict(pick, anchor_mm=[True, 12, -4]), dict(pick, anchor_mm=[12, float("nan"), -4]),
                   {k: v for k, v in pick.items() if k != "binding"}]
        for delta in ({"input_sha256": "0" * 64}, {"chain_sha256": "f" * 64}, {"kind": "unknown"},
                      {"dims100": [8000.0, *binding["dims100"][1:]]}, {"dims100": CASES[1][1]}, {"extra": 1}):
            invalid.append(dict(pick, binding={**binding, **delta}))

        def rejected(job, producer=tools):
            result = run_trial(producer, job=job, output_root=self.output, api_port=None)
            self.assertEqual(result["status"], "rejected", result)
            self.assertFalse((self.output / job["request_id"] / "candidate").exists())

        with patch("subprocess.run") as native:
            for saved in invalid:
                self.assertEqual(inspect_target(tools, inspection=saved, output_root=self.output)["status"], "rejected")
                rejected(job_for(saved, target, 2))
            for operand in (0, -1, 0.001, 1.005, 2.000000000000001, 7.01, 8, True, "2", float("inf"), float("nan")):
                rejected(job_for(pick, target, operand))
            for delta in ({"driver_id": "Stock.Height"}, {"selection_id": "0" * 64}, {"op": "set"},
                          {"kind": "ask", "missing": ["axis"]}, {"text": "deeper"}):
                rejected(dict(proposal, request_id=uid(), decision={**proposal["decision"], **delta}))
            for delta in ({"expected_old_mm": 5}, {"expected_old_mm": True}, {"origin": {}},
                          {"path": "user.FCStd"}, {"python": ""}, {"reply_to": uid()}):
                rejected({**proposal, **delta, "request_id": uid()})
            rejected({k: v for k, v in proposal.items() if k != "expected_old_mm"})
            rejected(proposal, sibling)
            fake = type("FakeTool", (), {})()
            fake.__dict__.update(vars(tools))
            rejected(proposal, fake)
            self.assertEqual(inspect_target(fake, inspection=pick, output_root=self.output)["status"], "rejected")
            with self.assertRaises(ValueError):
                frozen(tools._base, tools._version, binding=dict(binding, input_sha256="a" * 64))
            # Same BREP and input, forged externally visible pin: the retained pin must still win.
            sibling._base, sibling._version = tools._base, tools._version
            rejected(proposal, sibling)
            # An unexpected native replacement is caught before any worker launch.
            damaged = tools._base / "model.FCStd"
            damaged.chmod(0o600)
            damaged.write_bytes(b"changed")
            rejected(proposal)
            native.assert_not_called()

    def test_arbitrary_names_integer_bounds_and_inert_caches(self):
        doc = ET.fromstring(self.xml)
        old_names = ["PieceAlpha", "StockAlpha", "OutlineAlpha", "RecessAlpha"]
        names = ["Shell_27", "Box1", "CurveXYZ", "CutOp003"]
        stock = doc.find("./ObjectData/Object[@name='StockAlpha']/Properties")
        pocket = doc.find("./ObjectData/Object[@name='RecessAlpha']/Properties")
        stock.find("Property[@name='Height']/Float").set("value", "50.0")
        stock.find("Property[@name='Length']/Float").set("value", format(145.81, ".16f"))
        for props in (stock, pocket):
            props.find("Property[@name='Placement']/PropertyPlacement").set("Pz", "-50")
        pocket.find("Property[@name='Length']/Float").set("value", "0.1")
        # The far endpoints are the results of double addition in the input
        # generator. 1.1 + 2.2 and a literal 3.3 serialize differently.
        x, y, dx, dy = 1.1, 11.26, 2.2, 12.93
        points = [(x, y), (x + dx, y), (x + dx, y + dy), (x, y + dy)]
        for line, a, b in zip(doc.findall(".//Property[@name='Geometry']//LineSegment"),
                              points, points[1:] + points[:1], strict=True):
            for field, value in zip(("StartX", "StartY", "EndX", "EndY"), (*a, *b), strict=True):
                line.set(field, format(value, ".16f"))
        # Labels carry no authority and need not be unique. The object records can be reordered.
        for label in doc.findall(".//Property[@name='Label']/String"):
            label.set("value", "ignored-private-label")
        records = doc.find("ObjectData")
        records[:] = reversed(list(records))
        xml, members = ET.tostring(doc, encoding="utf-8"), self.names
        for old, new in zip(old_names, names, strict=True):
            xml = xml.replace(old.encode(), new.encode())
            members = [entry.replace(old, new) for entry in members]
        self.assertIn(b"3.3000000000000003", xml)
        self.assert_unsupported(self.synthetic_zip(xml.replace(b"3.3000000000000003", b"3.3000000000000004"), members))
        raw = self.synthetic_zip(xml, members, payload=b"cache-must-not-be-read")
        tools = generate(self.current / "custom", raw)
        self.assertEqual(tools.binding["dims100"], [14581, 5000, 5000, 110, 1126, 220, 1293, 10])
        self.assertEqual(tools.binding["chain_sha256"], fingerprint(names))
        pick = dict(pick_for(tools), anchor_mm=[1.81, 11.72, -0.1])
        target = inspect_target(tools, inspection=pick, output_root=self.output)
        self.assertEqual(target["range_mm"], [0.1, 49])
        for step in (0.01, 48.9):
            job = job_for(pick, target, step)
            result = preview_edit(tools, job=job, output_root=self.output)
            self.assertEqual(result["status"], "preview_only", result)
            self.assertAlmostEqual(result["after_mm"], 0.1 + step)
            self.assertAlmostEqual(result["removed_mm3"], step * dx * dy, delta=1e-4)
            staged = self.output / result["snapshot"], result["version"]
            mark = read(staged[0] / "provenance.json")["mark"]
            with self.assertRaises(ValueError):
                verify((tools._base, tools._version), target, mark, staged)
            with self.assertRaises(ValueError):
                verify((tools._base, tools._version), target, dict(mark, before_mm=1), staged, rect=tools)
        for file in self.current.rglob("*"):
            if file.is_file():
                for token in (b"ignored-private-label", b"cache-must-not-be-read", b"CutOp003"):
                    self.assertNotIn(token, file.read_bytes())


if __name__ == "__main__":
    unittest.main(verbosity=2)

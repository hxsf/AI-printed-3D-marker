"""Acceptance through the read-only CAD CLI using PR #6's checked-in snapshots."""

from collections import Counter
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import cadquery as cq
from OCP.BRep import BRep_Tool
from OCP.ShapeUpgrade import ShapeUpgrade_ShapeDivideClosedEdges

from cad_samples.generate import artifacts
from cad_samples.mesh import export_meshes
from cad_samples.model import describe
from cad_samples.snapshot import digest, write_json

ROOT = Path(__file__).resolve().parents[1]
PAIR = ROOT / "artifacts" / "cad-sample"
A = PAIR / "a-countersink"
B = PAIR / "b-counterbore"


def read(path):
    return json.loads(path.read_text())


def index_reference(snapshot, kind, ordinal):
    collection = "faces" if kind == "face" else "edges"
    return read(snapshot / "geometry-index.json")[collection][ordinal - 1]["reference"]


def write_split_sample(directory):
    original = cq.Shape.importBrep(str(A / "model.brep"))
    divide = ShapeUpgrade_ShapeDivideClosedEdges(original.wrapped)
    divide.SetNbSplitPoints(1)
    if not divide.Perform():
        raise AssertionError("OCCT did not split the closed edges")
    shape = cq.Shape.cast(divide.Result())
    directory.mkdir()
    brep = directory / "model.brep"
    shape.exportBrep(str(brep))
    geometry_hash = digest(brep)
    identity = {
        **read(A / "manifest.json")["identity"],
        "version": "test-split-a",
        "preview_id": f"preview-test-split-{geometry_hash}",
        "geometry_sha256": geometry_hash,
    }
    mesh = export_meshes(cq.Shape.importBrep(str(brep)), directory, identity)
    stored = cq.Shape.importBrep(str(brep))
    index = {"schema": "cad-geometry-index/v1", "identity": identity}
    for kind, name, elements in (("face", "faces", stored.Faces()), ("edge", "edges", stored.Edges())):
        entries = []
        for ordinal, element in enumerate(elements, 1):
            element_id = f"{kind}-{ordinal:04d}"
            entries.append({
                "ordinal": ordinal,
                "element_id": element_id,
                "reference": {**identity, "kind": kind, "element_id": element_id},
                "description": describe(element, kind),
                **mesh[name][element_id],
            })
        index[name] = entries
    write_json(directory / "geometry-index.json", index)
    write_json(directory / "manifest.json", {
        "schema": "cad-sample-snapshot/v1", "identity": identity, "artifacts": artifacts(directory)
    })
    return original, stored


class CadReviewAcceptance(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="cad-review-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def run_review(self, command, snapshot, *args, error=None):
        result = subprocess.run(
            [sys.executable, "-m", "cad_samples.review", command, "--snapshot", str(snapshot),
             *map(str, args)],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        if error is not None:
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertIn(error, result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def cut(self, snapshot, name, origin, normal, *, revision=0, error=None):
        output = self.directory / f"{name}-{revision}"
        result = self.run_review("section", snapshot, "--section-id", name, "--revision", revision,
                                 "--origin", *origin, "--normal", *normal, "--output", output, error=error)
        if error is None:
            self.assertEqual(result, read(output / "section.json"))
            self.assertEqual(result["identity"], read(snapshot / "manifest.json")["identity"])
            self.assertEqual((result["section_id"], result["revision"]), (name, revision))
        return result, output

    def assert_exact_brep(self, result, output):
        path = output / result["brep"]["path"]
        self.assertEqual(digest(path), result["brep"]["sha256"])
        edges = cq.Shape.importBrep(str(path)).Edges()
        self.assertEqual(len(edges), len(result["edges"]))
        origin = result["plane"]["origin"]
        normal = result["plane"]["normal"]
        for metadata, edge in zip(result["edges"], edges):
            self.assertEqual(metadata["geometry_type"], edge.geomType())
            self.assertEqual(metadata["closed"], edge.IsClosed())
            self.assertAlmostEqual(metadata["length_mm"], edge.Length(), places=8)
            for fraction in (0, 0.19, 0.61, 1):
                point = edge.positionAt(fraction).toTuple()
                displacement = [coordinate - anchor for coordinate, anchor in zip(point, origin)]
                self.assertAlmostEqual(math.fsum(x * y for x, y in zip(displacement, normal)), 0, places=6)
        return edges

    def test_horizontal_curve_sections_read_back_on_both_fixed_snapshots(self):
        for snapshot, radius in ((A, 2.6), (B, 3.5)):
            with self.subTest(version=snapshot.name):
                result, output = self.cut(snapshot, snapshot.name, (0, 0, 5.1), (0, 0, 2))
                self.assertEqual(result["status"], "intersected")
                self.assertEqual(result["plane"]["normal"], [0, 0, 1])
                edges = self.assert_exact_brep(result, output)
                self.assertEqual(Counter(edge.geomType() for edge in edges), {"LINE": 4, "CIRCLE": 5})
                circles = [edge for edge in result["edges"] if edge["geometry_type"] == "CIRCLE"]
                by_centre = {tuple(round(v, 6) for v in edge["centre_mm"]): edge for edge in circles}
                self.assertAlmostEqual(by_centre[(18, 18, 5.1)]["radius_mm"], radius)
                self.assertAlmostEqual(by_centre[(0, 0, 5.1)]["radius_mm"], 13)
                self.assertGreater(len(by_centre[(18, 18, 5.1)]["display_polyline_uv_mm"]), 3)

    def test_oblique_plane_keeps_real_ellipses(self):
        origin, normal = (0, 0, 3), (0.025, -0.03, 1)
        result, output = self.cut(B, "oblique", origin, normal, revision=7)
        edges = self.assert_exact_brep(result, output)
        self.assertEqual(Counter(edge.geomType() for edge in edges), {"LINE": 4, "ELLIPSE": 5})
        centre, = [
            edge for edge in result["edges"] if edge["geometry_type"] == "ELLIPSE"
            and math.dist(edge["centre_mm"], origin) < 1e-8
        ]
        self.assertAlmostEqual(centre["major_radius_mm"], 13 * math.hypot(*normal))
        self.assertAlmostEqual(centre["minor_radius_mm"], 13)

    def test_coincident_empty_point_contact_and_errors_have_distinct_results(self):
        inside, _ = self.cut(B, "top-offset", (0, 0, 5.5), (0, 0, 1))
        on, on_path = self.cut(B, "top-offset", (0, 0, 6), (0, 0, 1), revision=1)
        outside, outside_path = self.cut(B, "top-offset", (0, 0, 6.5), (0, 0, 1), revision=2)
        self.assertEqual([r["status"] for r in (inside, on, outside)], ["intersected", "coincident", "empty"])
        self.assertEqual(on["coincident_faces"], [index_reference(B, "face", 3)])
        self.assertEqual(len(self.assert_exact_brep(on, on_path)), 9)
        self.assertEqual(outside["edges"], [])
        self.assertIsNone(outside["brep"])
        self.assertFalse((outside_path / "section.brep").exists())
        contact, _ = self.cut(B, "corner", (24, 24, 6), (1, 1, 1))
        self.assertEqual(contact["status"], "contact")
        self.assertEqual(contact["isolated_points_mm"], [[24, 24, 6]])
        self.assertEqual(contact["edges"], [])
        self.cut(B, "bad", (0, 0, 5.5), (0, 0, 0), error="Normal must be nonzero")
        self.cut(B, "top-offset", (0, 0, 5), (0, 0, 1), revision=1, error="File exists")
        self.assertEqual(on, read(on_path / "section.json"))

    def test_independent_planes_and_normal_reversal(self):
        y0, path0 = self.cut(B, "mounting", (0, 18, 0), (0, 1, 0))
        x0, path_x = self.cut(B, "fan", (0, 0, 0), (1, 0, 0))
        y1, _ = self.cut(B, "mounting", (0, -18, 0), (0, 1, 0), revision=1)
        reversed_y, _ = self.cut(B, "reverse", (0, 18, 0), (0, -1, 0))

        def lines(result):
            return {
                frozenset(tuple(round(value, 6) for value in point) for point in (e["start_mm"], e["end_mm"]))
                for e in result["edges"]
            }

        self.assertEqual(y0, read(path0 / "section.json"))
        self.assertEqual(x0, read(path_x / "section.json"))
        self.assertIn(frozenset(((0, -13, 0), (0, -13, 6))), lines(x0))
        self.assertIn(frozenset(((14.5, 18, 4.2), (16.3, 18, 4.2))), lines(y0))
        self.assertIn(frozenset(((14.5, -18, 6), (16.3, -18, 4.2))), lines(y1))
        self.assertEqual(lines(y0), lines(reversed_y))
        self.assertEqual(reversed_y["plane"]["horizontal_axis"], [-v for v in y0["plane"]["horizontal_axis"]])

    def test_picked_cad_normal_at_two_azimuths_and_tangents(self):
        picks = {
            A: ((20.247821067, 19.297780098, 5.1), (19.298731015, 20.249468104, 5.1)),
            B: ((21.030071438, 19.74941256, 5.1), (19.749216705, 21.029732207, 5.1)),
        }
        for snapshot, points in picks.items():
            for degrees, point in zip((30, 60), points):
                result = self.run_review(
                    "pick-direction", snapshot, "--reference", snapshot / "references/face.json",
                    "--point", *point, "--max-distance-mm", 0.05,
                )
                self.assertEqual(result["reference"], index_reference(snapshot, "face", 11))
                self.assertEqual(result["direction_kind"], "face_normal")
                angle = math.radians(degrees)
                x, y, z = result["point_mm"]
                self.assertAlmostEqual(math.atan2(y - 18, x - 18), angle, places=7)
                radial = math.hypot(x - 18, y - 18)
                self.assertAlmostEqual(radial, z - 2.5 if snapshot == A else 3.5, places=7)
                scale = math.sqrt(0.5) if snapshot == A else 1
                expected = (-scale * math.cos(angle), -scale * math.sin(angle), scale if snapshot == A else 0)
                self.assertLess(math.dist(result["direction"], expected), 1e-7)
        self.run_review("pick-direction", B, "--reference", A / "references/face.json",
                        "--point", *picks[A][0], "--max-distance-mm", 0.05, error="Reference version mismatch")
        curved = self.run_review("pick-direction", B, "--reference", B / "references/edge.json",
                                 "--point", 20.474873734, 20.474873734, 6, "--max-distance-mm", 0.05)
        self.assertEqual(curved["direction_kind"], "edge_tangent")
        self.assertLess(math.dist(curved["direction"], [-math.sqrt(0.5), math.sqrt(0.5), 0]), 1e-8)
        vertical_ref = self.directory / "vertical.json"
        write_json(vertical_ref, index_reference(B, "edge", 1))
        vertical = self.run_review("pick-direction", B, "--reference", vertical_ref,
                                   "--point", -24, -24, 3, "--max-distance-mm", 0.05)
        self.assertEqual(vertical["point_mm"], [-24, -24, 3])
        self.assertAlmostEqual(abs(vertical["direction"][2]), 1)
        horizontal, _ = self.cut(B, "from-edge", vertical["point_mm"], vertical["direction"])
        self.assertEqual(horizontal["status"], "intersected")
        self.assertEqual(
            Counter(edge["geometry_type"] for edge in horizontal["edges"]), {"LINE": 4, "CIRCLE": 5}
        )
        self.run_review("pick-direction", B, "--reference", vertical_ref, "--point", -24, -24, 6,
                        "--max-distance-mm", 0.05, error="unique interior point")

    def test_real_hole_and_shared_top_edge_on_both_fixed_snapshots(self):
        for snapshot in (A, B):
            with self.subTest(version=snapshot.name):
                top, shared = self.directory / "top.json", self.directory / "shared.json"
                write_json(top, index_reference(snapshot, "face", 3))
                write_json(shared, index_reference(snapshot, "edge", 2))
                listed = self.run_review("edge-loops", snapshot, "--face", top)
                self.assertEqual(listed["status"], "listed")
                self.assertEqual(Counter(len(c["edge_references"]) for c in listed["candidates"]), {1: 5, 4: 1})
                hole_ref = snapshot / "references/edge.json"
                hole = self.run_review("edge-loops", snapshot, "--edge", hole_ref)
                self.assertEqual(hole["status"], "resolved")
                loop, = hole["candidates"]
                self.assertEqual(loop["edge_references"], [read(hole_ref)])
                self.assertEqual({f["role"] for f in loop["face_boundaries"]}, {"inner", "periodic_trim"})
                outer = self.run_review("edge-loops", snapshot, "--edge", shared)
                self.assertEqual(outer["status"], "ambiguous")
                self.assertEqual(len(outer["candidates"]), 2)
                self.assertEqual(
                    {f["face_reference"]["element_id"] for c in outer["candidates"] for f in c["face_boundaries"]},
                    {"face-0001", "face-0003"},
                )
                restricted = self.run_review("edge-loops", snapshot, "--edge", shared, "--face", top)
                self.assertEqual(restricted["status"], "resolved")
                self.assertIn(restricted["candidates"][0]["loop_id"], [c["loop_id"] for c in outer["candidates"]])

    def test_seam_and_non_cad_references_do_not_produce_loops(self):
        candidate = self.directory / "edge.json"
        shape = cq.Shape.importBrep(str(B / "model.brep"))
        faces = shape.Faces()
        seam = next(
            ordinal for ordinal, edge in enumerate(shape.Edges(), 1)
            if not edge.IsClosed() and any(BRep_Tool.IsClosed_s(edge.wrapped, face.wrapped) for face in faces)
        )
        write_json(candidate, index_reference(B, "edge", seam))
        result = self.run_review("edge-loops", B, "--edge", candidate)
        self.assertEqual((result["status"], result["candidates"]), ("not_found", []))
        fake = {**read(candidate), "element_id": "triangle-42"}
        write_json(candidate, fake)
        self.run_review("edge-loops", B, "--edge", candidate, error="Unknown or malformed")
        self.run_review("edge-loops", B, "--edge", A / "references/edge.json", error="Reference version mismatch")

    def test_split_native_arcs_form_a_single_loop(self):
        snapshot = self.directory / "split"
        original, split = write_split_sample(snapshot)
        self.assertAlmostEqual(original.Volume(), split.Volume(), places=7)
        index = read(snapshot / "geometry-index.json")
        top = next(entry for entry in index["faces"] if abs(entry["description"]["centre_mm"][2] - 6) < 1e-8)
        arc = next(
            entry for entry in index["edges"] if entry["description"]["geometry_type"] == "CIRCLE"
            and all(entry["description"]["bbox_mm"]["min"][i] > limit
                    for i, limit in enumerate((14, 14, 5.9)))
        )
        top_path, arc_path = self.directory / "face.json", self.directory / "arc.json"
        write_json(top_path, top["reference"])
        write_json(arc_path, arc["reference"])
        result = self.run_review("edge-loops", snapshot, "--edge", arc_path, "--face", top_path)
        self.assertEqual(result["status"], "resolved")
        ring, = result["candidates"]
        self.assertEqual(len(ring["edge_references"]), 2)
        self.assertIn(arc["reference"], ring["edge_references"])
        arc_entries = [entry for entry in index["edges"] if entry["reference"] in ring["edge_references"]]
        self.assertEqual({entry["description"]["geometry_type"] for entry in arc_entries}, {"CIRCLE"})
        self.assertAlmostEqual(sum(entry["description"]["length_mm"] for entry in arc_entries), 2 * math.pi * 3.5)
        measured = self.run_review("measure-circle", snapshot, "--edge", arc_path)
        self.assertEqual(measured["status"], "measured")
        self.assertEqual(measured["geometry_type"], "CIRCLE")
        self.assertFalse(measured["closed"])
        self.assertEqual(measured["reference"], arc["reference"])
        self.assertAlmostEqual(measured["radius_mm"], 3.5)
        self.assertAlmostEqual(measured["diameter_mm"], 7.0)

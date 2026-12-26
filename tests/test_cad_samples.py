"""Generate isolated geometry fixtures, then query them with the archive CLI."""

from collections import Counter
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

import cadquery as cq


ROOT = Path(__file__).resolve().parents[1]
VARIANTS = ("a-countersink", "b-counterbore")


def read_json(path):
    return json.loads(Path(path).read_text())


def run_cli(*args, success=True, module="cad_samples"):
    env = {**os.environ, "XDG_CACHE_HOME": "/tmp/cad-sample-test-cache"}
    result = subprocess.run([sys.executable, "-m", module, *map(str, args)],
                            cwd=ROOT, env=env, text=True, capture_output=True,
                            timeout=120)
    if success and result.returncode:
        raise AssertionError(f"CLI failed ({result.returncode}): {result.stderr}\n{result.stdout}")
    return result


def build_fixture(output, *args, success=True):
    return run_cli("--output", output, *args, success=success, module="tests.fixtures.fan_seat")


def stl_triangles(path):
    data = path.read_bytes()
    count, = struct.unpack_from("<I", data, 80)
    if len(data) != 84 + 50 * count:
        raise AssertionError("STL count does not match its bytes")
    triangles = []
    for offset in range(84, len(data), 50):
        values = struct.unpack_from("<12fH", data, offset)
        triangles.append([values[3:6], values[6:9], values[9:12]])
    return triangles


def triangle_volume(triangles):
    volume = 0.0
    for a, b, c in triangles:
        cross = (b[1] * c[2] - b[2] * c[1],
                 b[2] * c[0] - b[0] * c[2],
                 b[0] * c[1] - b[1] * c[0])
        volume += sum(a[i] * cross[i] for i in range(3)) / 6.0
    return volume


def read_glb(path):
    """Independent reader so exporter and validator cannot share a parsing bug."""
    data = path.read_bytes()
    magic, version, size = struct.unpack_from("<4sII", data)
    if (magic, version, size) != (b"glTF", 2, len(data)):
        raise AssertionError("Invalid GLB header")
    json_size, kind = struct.unpack_from("<I4s", data, 12)
    if kind != b"JSON" or json_size % 4:
        raise AssertionError("Invalid GLB JSON chunk")
    doc = json.loads(data[20:20 + json_size])
    binary_size, kind = struct.unpack_from("<I4s", data, 20 + json_size)
    binary = data[28 + json_size:]
    if kind != b"BIN\0" or binary_size != len(binary) or binary_size % 4:
        raise AssertionError("Invalid GLB binary chunk")
    return doc, binary


def accessor_values(document, binary, accessor_id):
    accessor = document["accessors"][accessor_id]
    view = document["bufferViews"][accessor["bufferView"]]
    if accessor["componentType"] != 5126 or accessor["type"] != "VEC3":
        raise AssertionError("Expected float VEC3 accessor")
    if view["buffer"] != 0:
        raise AssertionError("GLB should be self-contained")
    offset = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
    stride = view.get("byteStride", 12)
    end = offset + stride * (accessor["count"] - 1) + 12
    if end > view.get("byteOffset", 0) + view["byteLength"] or end > len(binary):
        raise AssertionError("Accessor exceeds its buffer view")
    return [struct.unpack_from("<3f", binary, offset + stride * i)
            for i in range(accessor["count"])]


def section_segments(shape):
    result = set()
    for edge in shape.Edges():
        if edge.geomType() == "LINE":
            points = [tuple(round(c, 6) for c in v.toTuple())
                      for v in (edge.startPoint(), edge.endPoint())]
            result.add(tuple(sorted(points)))
    return result


class CadSampleAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="cad-acceptance-")
        cls.output = Path(cls.temp.name) / "fine"
        cls.coarse = Path(cls.temp.name) / "coarse"
        build_fixture(cls.output)
        build_fixture(cls.coarse, "--tolerance", "0.3",
                      "--angular-tolerance", "0.5")

    def test_default_build_repeats_the_complete_snapshot(self):
        repeated = Path(self.temp.name) / "repeated"
        build_fixture(repeated)
        for variant in VARIANTS:
            with self.subTest(variant=variant):
                first = self.output / variant
                again = repeated / variant
                manifest = read_json(first / "manifest.json")
                self.assertIn(b"'1970-01-01T00:00:00'", (again / "model.step").read_bytes())
                for name in ("manifest.json", *manifest["artifacts"]):
                    self.assertEqual((first / name).read_bytes(), (again / name).read_bytes(), name)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_real_cad_and_step_match_analytic_volume(self):
        cone_volume = math.pi * 1.8 * (1.7 ** 2 + 1.7 * 3.5 + 3.5 ** 2) / 3
        excess_cone = cone_volume - math.pi * 1.7 ** 2 * 1.8
        baseline = 48 * 48 * 6 - math.pi * 13 ** 2 * 6 - 4 * math.pi * 1.7 ** 2 * 6 - 4 * excess_cone
        removed = math.pi * 3.5 ** 2 * 1.8 - cone_volume
        for name, expected in zip(VARIANTS, (baseline, baseline - removed)):
            with self.subTest(name=name):
                folder = self.output / name
                shape = cq.Shape.importBrep(str(folder / "model.brep"))
                step = cq.importers.importStep(str(folder / "model.step")).val()
                self.assertTrue(shape.isValid())
                self.assertEqual(len(shape.Solids()), 1)
                self.assertTrue(step.isValid())
                self.assertAlmostEqual(shape.Volume(), expected, places=6)
                self.assertAlmostEqual(step.Volume(), expected, places=6)
                self.assertLess(shape.cut(step).Volume() + step.cut(shape).Volume(), 1e-6)

    def test_meshes_have_real_geometry_outward_winding_and_units(self):
        for name in VARIANTS:
            with self.subTest(name=name):
                folder = self.output / name
                triangles = stl_triangles(folder / "model.stl")
                self.assertGreater(len(triangles), 100)
                shape = cq.Shape.importBrep(str(folder / "model.brep"))
                self.assertAlmostEqual(triangle_volume(triangles), shape.Volume(), delta=shape.Volume() * 0.001)
                edge_counts = Counter()
                for triangle in triangles:
                    vertices = [tuple(round(c, 5) for c in vertex) for vertex in triangle]
                    for a, b in zip(vertices, vertices[1:] + vertices[:1]):
                        edge_counts[tuple(sorted((a, b)))] += 1
                self.assertEqual(set(edge_counts.values()), {2}, "STL must be watertight")
                doc, binary = read_glb(folder / "model.glb")
                self.assertEqual(doc["asset"]["version"], "2.0")
                self.assertEqual(doc["asset"]["extras"]["gltf_units"], "m")
                glb_triangles = []
                positions = []
                for node_id in doc["scenes"][doc["scene"]]["nodes"]:
                    node = doc["nodes"][node_id]
                    for primitive in doc["meshes"][node["mesh"]]["primitives"]:
                        self.assertEqual(primitive.get("mode", 4), 4)
                        points = accessor_values(doc, binary, primitive["attributes"]["POSITION"])
                        normals = accessor_values(doc, binary, primitive["attributes"]["NORMAL"])
                        self.assertEqual(len(points), len(normals))
                        self.assertEqual(len(points) % 3, 0)
                        for normal in normals:
                            self.assertAlmostEqual(sum(x * x for x in normal), 1.0, places=5)
                        positions.extend(points)
                        glb_triangles.extend(points[i:i + 3] for i in range(0, len(points), 3))
                self.assertEqual(len(glb_triangles), len(triangles))
                self.assertAlmostEqual(triangle_volume(glb_triangles) * 1e9,
                                       triangle_volume(triangles), places=3)
                for axis, bounds in enumerate(((-0.024, 0.024), (0, 0.006), (-0.024, 0.024))):
                    self.assertAlmostEqual(min(p[axis] for p in positions), bounds[0], places=8)
                    self.assertAlmostEqual(max(p[axis] for p in positions), bounds[1], places=8)

    def test_face_and_edge_references_resolve_in_same_snapshot(self):
        for name in VARIANTS:
            for kind in ("face", "edge"):
                with self.subTest(name=name, kind=kind):
                    folder = self.output / name
                    response = run_cli("resolve", "--snapshot", folder,
                                       "--reference", folder / "references" / f"{kind}.json")
                    resolved = json.loads(response.stdout)
                    self.assertEqual(resolved["status"], "resolved")
                    self.assertEqual(resolved["reference"], read_json(folder / "references" / f"{kind}.json"))
                    self.assertIn("geometry_type", resolved["description"])

    def test_cross_version_references_never_silently_rebind(self):
        for source, target in (VARIANTS, VARIANTS[::-1]):
            for kind in ("face", "edge"):
                with self.subTest(source=source, target=target, kind=kind):
                    result = run_cli("resolve", "--snapshot", self.output / target,
                                     "--reference", self.output / source / "references" / f"{kind}.json",
                                     success=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("Reference version mismatch", result.stderr)

    def test_references_without_preview_or_version_are_rejected(self):
        folder = self.output / VARIANTS[0]
        for kind in ("face", "edge"):
            for field in ("preview_id", "version"):
                with self.subTest(kind=kind, missing=field):
                    reference = read_json(folder / "references" / f"{kind}.json")
                    reference.pop(field)
                    path = Path(self.temp.name) / f"{kind}-without-{field}.json"
                    path.write_text(json.dumps(reference))
                    result = run_cli("resolve", "--snapshot", folder,
                                     "--reference", path, success=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("Reference version mismatch", result.stderr)

    def test_index_maps_every_glb_face_and_edge_to_archived_cad(self):
        for name in VARIANTS:
            folder = self.output / name
            index = read_json(folder / "geometry-index.json")
            shape = cq.Shape.importBrep(str(folder / "model.brep"))
            doc, binary = read_glb(folder / "model.glb")
            for kind, collection, elements in (("face", "faces", shape.Faces()),
                                                ("edge", "edges", shape.Edges())):
                self.assertEqual(len(index[collection]), len(elements))
                for item, element in zip(index[collection], elements):
                    with self.subTest(name=name, element=item["element_id"]):
                        self.assertEqual(item["reference"], {**index["identity"], "kind": kind,
                                                            "element_id": item["element_id"]})
                        self.assertEqual(item["description"]["geometry_type"], element.geomType())
                        metric = "area_mm2" if kind == "face" else "length_mm"
                        measure = element.Area() if kind == "face" else element.Length()
                        self.assertAlmostEqual(item["description"][metric], measure, places=8)
                        node = doc["nodes"][item["glb_node"]]
                        self.assertEqual(node["extras"]["cad_reference"], item["reference"])
                        primitive, = doc["meshes"][node["mesh"]]["primitives"]
                        self.assertEqual(primitive["extras"]["cad_reference"], item["reference"])
                        self.assertEqual(primitive["mode"], 4 if kind == "face" else 1)
                        points = accessor_values(doc, binary, primitive["attributes"]["POSITION"])
                        self.assertEqual(len(points), item["triangle_count"] * 3 if kind == "face"
                                         else item["segment_count"] * 2)
                        # Convert glTF coordinates back into the source CAD frame.
                        bounds = element.BoundingBox()
                        low, high = ((bounds.xmin, bounds.ymin, bounds.zmin),
                                     (bounds.xmax, bounds.ymax, bounds.zmax))
                        for x, y, z in points:
                            for axis, value in enumerate((x * 1000, -z * 1000, y * 1000)):
                                self.assertGreaterEqual(value, low[axis] - 1e-4)
                                self.assertLessEqual(value, high[axis] + 1e-4)

    def test_same_plane_kernel_sections_prove_diagonal_vs_flat_recess(self):
        segments = {}
        planes = []
        for name in VARIANTS:
            folder = self.output / name
            data = read_json(folder / "section.json")
            planes.append(data["plane"])
            section = cq.Shape.importBrep(str(folder / "section.brep"))
            self.assertGreater(len(section.Edges()), 0)
            for vertex in section.Vertices():
                self.assertAlmostEqual(vertex.Center().y, 18.0, places=8)
            self.assertIn("<svg", (folder / "section.svg").read_text())
            segments[name] = section_segments(section)
            recorded = {tuple(sorted((tuple(round(v, 6) for v in edge["start_mm"]),
                                      tuple(round(v, 6) for v in edge["end_mm"]))))
                        for edge in data["edges"]}
            self.assertEqual(recorded, segments[name])
        self.assertEqual(planes[0], planes[1])
        self.assertEqual(planes[0]["units"], "mm")
        self.assertEqual(planes[0]["origin"], [0.0, 18.0, 0.0])
        self.assertEqual(planes[0]["normal"], [0.0, 1.0, 0.0])
        self.assertEqual(planes[0]["view_direction"], [0.0, 1.0, 0.0])
        cone = tuple(sorted(((14.5, 18.0, 6.0), (16.3, 18.0, 4.2))))
        wall = tuple(sorted(((14.5, 18.0, 6.0), (14.5, 18.0, 4.2))))
        floor = tuple(sorted(((14.5, 18.0, 4.2), (16.3, 18.0, 4.2))))
        self.assertIn(cone, segments["a-countersink"])
        self.assertNotIn(cone, segments["b-counterbore"])
        self.assertIn(wall, segments["b-counterbore"])
        self.assertIn(floor, segments["b-counterbore"])
        self.assertNotIn(wall, segments["a-countersink"])

    def test_difference_is_measured_from_actual_cad_and_local_to_one_hole(self):
        before = cq.Shape.importBrep(str(self.output / VARIANTS[0] / "model.brep"))
        after = cq.Shape.importBrep(str(self.output / VARIANTS[1] / "model.brep"))
        diff = read_json(self.output / "diff" / "diff.json")
        self.assertEqual(len(diff["changes"]), 1)
        change = diff["changes"][0]
        self.assertEqual(change["type"], "modified")
        self.assertEqual(change["location_status"], "confirmed-by-kernel")
        self.assertIsNone(change["regions"]["added"])
        region = change["regions"]["removed"]
        actual = before.cut(after)
        expected_volume = math.pi * 1.8 * (3.5 ** 2 - (1.7 ** 2 + 1.7 * 3.5 + 3.5 ** 2) / 3)
        self.assertAlmostEqual(region["volume_mm3"], expected_volume, places=8)
        self.assertAlmostEqual(actual.Volume(), expected_volume, places=8)
        self.assertLess(after.cut(before).Volume(), 1e-7)
        for key, expected in (("min", (14.5, 14.5, 4.2)), ("max", (21.5, 21.5, 6.0))):
            for actual_coordinate, expected_coordinate in zip(region["bbox_mm"][key], expected):
                self.assertAlmostEqual(actual_coordinate, expected_coordinate, places=6)
        exported = cq.Shape.importBrep(str(self.output / "diff" / region["brep"]))
        self.assertTrue(exported.isValid())
        self.assertLess(exported.cut(actual).Volume() + actual.cut(exported).Volume(), 1e-7)
        self.assertGreater(len(stl_triangles(self.output / "diff" / region["stl"])), 0)
        doc, _ = read_glb(self.output / "diff" / region["glb"])
        self.assertGreater(len(doc["scenes"][doc["scene"]]["nodes"]), 0)

    def test_rebuilt_cad_is_unchanged_when_only_mesh_density_changes(self):
        target = Path(self.temp.name) / "retessellation-diff"
        result = run_cli("compare", "--before", self.output / VARIANTS[0],
                         "--after", self.coarse / VARIANTS[0], "--output", target)
        self.assertEqual(json.loads(result.stdout)["changes"], [])
        self.assertNotEqual((self.output / VARIANTS[0] / "model.glb").read_bytes(),
                            (self.coarse / VARIANTS[0] / "model.glb").read_bytes())
        self.assertEqual((self.output / VARIANTS[0] / "model.brep").read_bytes(),
                         (self.coarse / VARIANTS[0] / "model.brep").read_bytes())

    def test_corrupted_cad_or_index_cannot_resolve(self):
        for artifact in ("model.brep", "geometry-index.json"):
            with self.subTest(artifact=artifact):
                folder = Path(self.temp.name) / f"corrupt-{artifact}"
                shutil.copytree(self.output / VARIANTS[0], folder)
                with (folder / artifact).open("ab") as stream:
                    stream.write(b"\ncorrupted\n")
                result = run_cli("resolve", "--snapshot", folder,
                                 "--reference", folder / "references" / "face.json", success=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn(f"Artifact digest mismatch: {artifact}", result.stderr)

    def test_glb_from_another_version_cannot_silently_replace_preview(self):
        folder = Path(self.temp.name) / "swapped-preview"
        shutil.copytree(self.output / VARIANTS[1], folder)
        shutil.copyfile(self.output / VARIANTS[0] / "model.glb", folder / "model.glb")
        # The CAD and index still agree with B. Its displayed mesh must agree too.
        result = run_cli("resolve", "--snapshot", folder,
                         "--reference", folder / "references" / "face.json", success=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Artifact digest mismatch: model.glb", result.stderr)

    def test_build_refuses_to_overwrite_existing_snapshot(self):
        before = (self.output / VARIANTS[0] / "model.brep").read_bytes()
        result = build_fixture(self.output, success=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual((self.output / VARIANTS[0] / "model.brep").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

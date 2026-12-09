#!/usr/bin/env python3
"""Compare benchmark-only GLB encodings from one frozen BREP per tray."""
import argparse
import json
from pathlib import Path
import statistics
import struct
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

import cadquery as cq
import numpy as np

from cad_samples.mesh import export_meshes, read_glb
from cad_samples.review.section import section
from cad_samples.snapshot import digest, resolve, write_json
from cad_scale_runner_probe import measure
from cad_preview_glb_trial import expand, export_trial, primitive

FIXTURE = Path(__file__).parent / "fixtures/cad_scale_tray.py"
TOLERANCE_MM = 0.05
ANGLE_RAD = 0.12


def facts(directory):
    return {path.relative_to(directory).as_posix(): {"bytes": path.stat().st_size, "sha256": digest(path)}
            for path in sorted(directory.rglob("*")) if path.is_file()}


def compare_geometry(index, source, face_glb, edges_glb, edge_nodes):
    for key, trial in (("faces", face_glb), ("edges", edges_glb)):
        for row in index[key]:
            old = row["glb_node"]
            mapped = old if key == "faces" else edge_nodes[old]
            baseline_node, baseline = primitive(source[0], old)
            trial_node, actual = primitive(trial[0], mapped)
            assert baseline_node["name"] == trial_node["name"] == row["element_id"]
            assert row["reference"] == actual["extras"]["cad_reference"] == trial_node["extras"]["cad_reference"]
            assert actual["mode"] == baseline["mode"]
            original = expand(*source, baseline)
            expanded = expand(*trial, actual)
            assert original == expanded, row["element_id"]
            count = row["triangle_count"] if key == "faces" else row["segment_count"]
            assert len(expanded["POSITION"]) == count * (36 if key == "faces" else 24)
            assert ("indices" in actual) == (key == "faces"), row["element_id"]


def positions(index, glb):
    pieces = []
    offset = 0
    for row in index["faces"]:
        node, geom = primitive(glb[0], row["glb_node"])
        assert node["extras"]["cad_reference"] == row["reference"]
        # Re-expand triangle indices in their stored order and retain the v1 global STL ordinal.
        data = np.frombuffer(expand(*glb, geom)["POSITION"], dtype="<f4").reshape(-1, 3, 3)
        assert offset == row["stl_triangle_start"]
        assert len(data) == row["triangle_count"]
        offset += len(data)
        pieces.append(data)
    return np.concatenate(pieces).astype(np.float64)


def verify_stl(snapshot, triangles):
    stl = (snapshot / "model.stl").read_bytes()
    assert struct.unpack_from("<I", stl, 80)[0] == len(triangles)
    facets = np.frombuffer(stl, offset=84, dtype=np.dtype([
        ("normal", "<f4", 3), ("xyz", "<f4", (3, 3)), ("attributes", "<u2")
    ]))
    xyz = facets["xyz"].astype(np.float64)
    transformed = xyz[:, :, [0, 2, 1]] * [0.001, 0.001, -0.001]
    # The original STL rounds mm to float32 before the conversion to m.
    assert np.allclose(triangles, transformed, rtol=0, atol=2e-8)


def vertical_picks(triangles, index):
    """Cast vertical rays from above the tray and resolve hits through the frozen ranges."""
    a, b, c = np.moveaxis(triangles, 1, 0)
    u, v = b - a, c - a
    determinant = u[:, 0] * v[:, 2] - u[:, 2] * v[:, 0]
    inv = np.divide(1, determinant, out=np.zeros_like(determinant), where=np.abs(determinant) > 1e-15)
    stops = [row["stl_triangle_start"] + row["triangle_count"] for row in index["faces"]]
    probes = [(x, y) for x in (-109, -90, -17, 0, 39, 90, 112)
              for y in (-70, -67, -44, 0, 29, 66, 84)]
    result = []
    for x, y in probes:
        dx, dz = x * .001 - a[:, 0], -y * .001 - a[:, 2]
        s = (dx * v[:, 2] - dz * v[:, 0]) * inv
        t = (u[:, 0] * dz - u[:, 2] * dx) * inv
        hit = (inv != 0) & (s >= -1e-9) & (t >= -1e-9) & (s + t <= 1 + 1e-9)
        if not hit.any():
            result.append(None)
            continue
        heights = np.where(hit, a[:, 1] + s * u[:, 1] + t * v[:, 1], -np.inf)
        triangle = int(np.argmax(heights))
        row = index["faces"][int(np.searchsorted(stops, triangle, side="right"))]
        result.append((row["reference"]["part_id"], row["element_id"], triangle))
    assert any(pick is None for pick in result) and any(pick is not None for pick in result)
    return result


def exact_section(snapshot, where, y):
    return section(snapshot, where, section_id="frozen-tray", revision=0,
                   origin=[0, y, 0], normal=[0, -1, 0])


def sampled(values):
    return {"samples_s": [round(t, 6) for t in values], "median_s": round(statistics.median(values), 6)}


def trial(directory, variant, holes, repeats):
    model = FIXTURE.read_text()
    if holes == 192:
        model = model.replace("DENSE_HOLES = 84", "DENSE_HOLES = 192", 1)
    job = {"base_identity": {"model_uid": "public-scale-tray", "part_id": "tray",
                             "version": variant, "preview_id": f"trial-source-{holes}",
                             "geometry_sha256": "0" * 64},
           "files": {"model.py": model}}
    # The production runner imports exactly one project per process. Isolate those imports here, too.
    previous_path = sys.path.copy()
    try:
        encoded, phases = measure(directory, job)
        del encoded
    finally:
        sys.path[:] = previous_path
        for name in list(sys.modules):
            if name == "cad_project" or name.startswith("cad_project."):
                del sys.modules[name]
    snapshot = directory / "preview"
    # This benchmark fixture is the local frozen root, not a descendant of an archived preview.
    manifest_path = snapshot / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["base_preview_id"] = None
    write_json(manifest_path, manifest)
    identity = manifest["identity"]
    index = json.loads((snapshot / "geometry-index.json").read_text())
    # Validate the actual BREP index, not the requested hole count or its variant name.
    hole_walls = 0
    for row in index["faces"]:
        detail = row["description"]
        if detail["geometry_type"] != "CYLINDER":
            continue
        low, high = detail["bbox_mm"]["min"], detail["bbox_mm"]["max"]
        if (np.allclose(np.subtract(high, low), [5.2, 5.2, 5.0], rtol=0, atol=1e-6)
                and np.isclose(low[2], 0, rtol=0, atol=1e-6)):
            hole_walls += 1
    assert hole_walls == holes, (hole_walls, holes)
    before = facts(snapshot)
    y = -67 if holes == 66 else -70
    section_before = exact_section(snapshot, directory / "section", y)
    assert section_before["status"] == "intersected"

    base_seconds = [phases["mesh"]]
    for _ in range(repeats - 1):
        with TemporaryDirectory(prefix="legacy-", dir=directory) as scratch:
            # The mesh exporter copies and does not alter this imported BREP.
            shape = cq.Shape.importBrep(str(snapshot / "model.brep"))
            start = perf_counter()
            export_meshes(shape, Path(scratch), identity, TOLERANCE_MM, ANGLE_RAD)
            base_seconds.append(perf_counter() - start)
            assert digest(Path(scratch) / "model.glb") == before["model.glb"]["sha256"]
            assert digest(Path(scratch) / "model.stl") == before["model.stl"]["sha256"]

    original = read_glb(snapshot / "model.glb")
    original_positions = positions(index, original)
    verify_stl(snapshot, original_positions)
    picks = vertical_picks(original_positions, index)

    variants = {}
    for split in (False, True):
        mode = "indexed_split" if split else "indexed"
        output = directory / mode
        output.mkdir()
        seconds = []
        for _ in range(repeats):
            start = perf_counter()
            export_trial(snapshot, output, identity, split=split)
            seconds.append(perf_counter() - start)
        files = facts(output)
        if split:
            # First-view load reads only the solid and the small routing map.
            manifest = json.loads((output / "preview-map.json").read_bytes())
            assert manifest["identity"] == identity
            assert manifest["geometry_index_sha256"] == before["geometry-index.json"]["sha256"]
            face_glb = read_glb(output / manifest["faces"])
            assert len(face_glb[0]["nodes"]) == len(index["faces"])
            first = files[manifest["faces"]]["bytes"] + files["preview-map.json"]["bytes"]
            assert vertical_picks(positions(index, face_glb), index) == picks
            # Simulate opting into the edge layer only after the first-view checks.
            edge_glb = read_glb(output / manifest["deferred_edges"])
            remap = dict(manifest["edge_nodes"])
            assert set(remap.values()) == set(range(len(edge_glb[0]["nodes"])))
            assert len(remap) == len(index["edges"])
        else:
            face_glb = edge_glb = read_glb(output / "indexed.glb")
            assert len(face_glb[0]["nodes"]) == len(index["faces"]) + len(index["edges"])
            remap = {entry["glb_node"]: entry["glb_node"] for entry in index["edges"]}
            assert vertical_picks(positions(index, face_glb), index) == picks
            first = files["indexed.glb"]["bytes"]
        for doc, _ in (face_glb, edge_glb):
            assert doc["asset"]["extras"]["identity"] == identity
        compare_geometry(index, original, face_glb, edge_glb, remap)
        variants[mode] = {"files": files, "first_view_bytes": first,
                          "all_preview_bytes": sum(item["bytes"] for item in files.values()),
                          "prototype_encode": sampled(seconds),
                          "legacy_export_plus_prototype_s": round(statistics.median(base_seconds) +
                                                                   statistics.median(seconds), 6)}

    # Read the same authoritative snapshot with the existing exact CAD paths.
    checked = resolve(snapshot, index["faces"][len(index["faces"]) // 2]["reference"])
    assert checked["status"] == "resolved"
    section_after = exact_section(snapshot, directory / "section-check", y)
    assert section_after == section_before
    assert facts(directory / "section") == facts(directory / "section-check")
    assert facts(snapshot) == before
    return {"holes": hole_walls, "cad_identity": identity, "frozen_files": before,
            "faces": len(index["faces"]), "edges": len(index["edges"]), "triangles": len(original_positions),
            "stl_ranges_and_expanded_glb_match": True, "all_face_and_edge_references_match": True,
            "raycast": {"probe_count": len(picks), "face_hits": sum(pick is not None for pick in picks),
                        "face_and_stl_triangle_ordinals_match": True},
            "exact_section": {"y_mm": y, "files": facts(directory / "section"), "unchanged": True},
            "legacy": {"first_view_bytes": before["model.glb"]["bytes"],
                       "all_preview_bytes": before["model.glb"]["bytes"],
                       "stock_export_glb_and_stl": sampled(base_seconds)},
            **variants}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--keep-artifacts", type=Path,
                        help="Create a new directory holding the frozen originals and trial files")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be at least one")
    results = []
    if args.keep_artifacts:
        args.keep_artifacts.mkdir(parents=True)
    for variant, holes in [("ordinary", 66), ("dense", 192)]:
        if args.keep_artifacts:
            directory = args.keep_artifacts / str(holes)
            directory.mkdir()
            results.append(trial(directory, variant, holes, args.repeats))
        else:
            with TemporaryDirectory(prefix=f"cad-preview-{holes}-") as scratch:
                results.append(trial(Path(scratch), variant, holes, args.repeats))
    output = {"experiment": "local preview re-encoding, not a snapshot format",
              "cadquery": cq.__version__, "linear_deflection_mm": TOLERANCE_MM,
              "angular_deflection_rad": ANGLE_RAD, "trays": results}
    args.evidence.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()

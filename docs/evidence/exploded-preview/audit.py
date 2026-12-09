"""Read a public snapshot without changing any of its archived files."""

import hashlib
import json
import re
import struct
import sys
from collections import Counter
from pathlib import Path

import cadquery as cq
from cad_samples.mesh import read_glb
from cad_samples.snapshot import load_snapshot


def point_bounds(points):
    return [[round(value, 7) for value in axis] for axis in
            (list(map(min, zip(*points))), list(map(max, zip(*points))))]


def shape_bounds(shape):
    box = shape.BoundingBox()
    return [[round(v, 7) for v in point] for point in
            [(box.xmin, box.ymin, box.zmin), (box.xmax, box.ymax, box.zmax)]]


def midpoint(bounds):
    return [(lo + hi) / 2 for lo, hi in zip(*bounds)]


def audit(path):
    manifest, index, shape = load_snapshot(path)
    glb, binary = read_glb(path / "model.glb")
    scene = next(scene for scene in glb["scenes"] if scene["name"] == "Solid with CAD edges")
    assert set(scene["nodes"]) == {entry["glb_node"] for kind in ("faces", "edges") for entry in index[kind]}
    assert all(not ({"matrix", "translation", "rotation", "scale", "children"} & glb["nodes"][node].keys())
               for node in scene["nodes"])
    positions = {part: [] for part in index["parts"]}
    counts = {part: Counter() for part in index["parts"]}
    for kind in ("faces", "edges"):
        for row in index[kind]:
            node = glb["nodes"][row["glb_node"]]
            assert node["extras"]["cad_reference"] == row["reference"]
            owner = row["reference"]["part_id"]
            counts[owner][kind] += 1
            mesh = glb["meshes"][node["mesh"]]
            primitive, = mesh["primitives"]
            assert primitive["extras"]["cad_reference"] == row["reference"]
            if kind == "faces":
                accessor = glb["accessors"][primitive["attributes"]["POSITION"]]
                view = glb["bufferViews"][accessor["bufferView"]]
                offset = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
                data = binary[offset: offset + accessor["count"] * 12]
                positions[owner].extend((x * 1000, -z * 1000, y * 1000)
                                        for x, y, z in struct.iter_unpack("<3f", data))

    step = (path / "model.step").read_text()
    entities = {int(key): re.sub(r"\s+", " ", value)
                for key, value in re.findall(r"^#(\d+) = ([\s\S]*?);", step, re.M)}
    occurrence_ids = [value.split("'")[1] for value in entities.values()
                      if value.startswith("NEXT_ASSEMBLY_USAGE_OCCURRENCE")]
    frames = []
    for value in entities.values():
        if value.startswith("ITEM_DEFINED_TRANSFORMATION"):
            pair = []
            for number in re.findall(r"#(\d+)", value):
                frame = entities[int(number)]
                assert frame.startswith("AXIS2_PLACEMENT_3D")
                pair.append([entities[int(entity)].split("('',")[-1][:-1]
                             for entity in re.findall(r"#(\d+)", frame)])
            assert pair[0] == pair[1]
            frames.append(pair)
    assert len(occurrence_ids) == len(frames) == 2
    step_solids = cq.importers.importStep(str(path / "model.step")).val().Solids()
    assert sorted(shape_bounds(solid) for solid in step_solids) == sorted(shape_bounds(solid) for solid in shape.Solids())

    root_bounds = shape_bounds(shape)
    root_center = midpoint(root_bounds)
    parts = {}
    epsilon = manifest["meshing"]["linear_deflection_mm"]
    for part, solid in zip(index["parts"], shape.Solids(), strict=True):
        brep = shape_bounds(solid)
        mesh = point_bounds(positions[part])
        faces = [row["description"]["bbox_mm"] for row in index["faces"] if row["reference"]["part_id"] == part]
        indexed = [[combine(face[key][axis] for face in faces) for axis in range(3)]
                   for key, combine in (("min", min), ("max", max))]
        assert indexed == brep
        assert all(abs(a - b) <= epsilon for ax, bx in zip(brep, mesh) for a, b in zip(ax, bx))
        center = midpoint(brep)
        parts[part] = {
            **counts[part], "brep_bbox_mm": brep, "indexed_face_union_bbox_mm": indexed,
            "glb_bbox_converted_to_cad_mm": mesh,
            "center_of_bounds_mm": center,
            "proposed_visual_delta_at_60_percent_mm": [round(0.6 * (p - c), 7) for p, c in zip(center, root_center)],
        }
    return {
        "identity": manifest["identity"],
        "sha256": {name: hashlib.sha256((path / name).read_bytes()).hexdigest()
                   for name in ("manifest.json", "model.brep", "model.step", "model.stl", "model.glb", "geometry-index.json")},
        "index_fields": sorted(index), "scene_nodes_checked": len(scene["nodes"]),
        "glb_scene_has_per_part_transforms_or_grouping": False, "step_occurrence_numbers": occurrence_ids,
        "step_occurrence_transform_frames": frames, "step_solids_match_brep_bounds": True,
        "step_occurrence_to_review_part_map_in_index": False,
        "root_bbox_mm": root_bounds, "root_center_of_bounds_mm": root_center, "parts": parts,
    }


root = Path(sys.argv[1])
print(json.dumps({"cadquery": cq.__version__, "results": [audit(root / version)
    for version in ("fixture-v1", "fixture-v2")]}, ensure_ascii=False, indent=2))

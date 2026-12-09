"""Generate self-contained CAD snapshots and exact kernel difference evidence."""

import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import re
import shutil

import cadquery as cq

from .mesh import export_meshes
from .model import (EDITED_RECESS_DEPTH_MM, MODEL_UID, PART_ID, PARAMETERS, SECTION,
                    VARIANTS, bbox, describe, is_edited_recess, make_model, section_shape)
from .snapshot import digest, load_snapshot, write_json


def empty_directory(path: Path) -> None:
    if path.exists() and any(path.iterdir()):
        raise ValueError(f"Output directory is not empty: {path}; choose a new output")
    path.mkdir(parents=True, exist_ok=True)


def artifacts(path: Path) -> dict:
    return {str(p.relative_to(path)): {"sha256": digest(p), "bytes": p.stat().st_size}
            for p in sorted(path.rglob("*")) if p.is_file() and p.name != "manifest.json"}


def export_step(shape: cq.Shape, path: Path) -> None:
    shape.exportStep(str(path), unit="MM")
    # OCCT adds the wall clock to FILE_NAME. For this reproducible sample,
    # normalize that header field before hashing, without editing STEP entities.
    header, separator, entities = path.read_bytes().partition(b"\nENDSEC;")
    header, count = re.subn(
        rb"(?m)^(FILE_NAME\('[^']*',')\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?=',)",
        rb"\g<1>1970-01-01T00:00:00", header,
    )
    if not separator or count != 1:
        raise ValueError("Unexpected OCCT STEP header; cannot normalize export timestamp")
    path.write_bytes(header + separator + entities)


def export_section(shape: cq.Shape, directory: Path, identity: dict) -> None:
    section = section_shape(shape)
    section.exportBrep(str(directory / "section.brep"))
    # This fixture's exact section contains straight lines. Refuse to render
    # an inaccurate chord if a future model adds a curved intersection.
    edges = []
    lines = []
    for edge in section.Edges():
        if edge.geomType() != "LINE":
            raise ValueError("Section SVG renderer supports exact straight edges only")
        a, b = [list(edge.positionAt(t).toTuple()) for t in (0, 1)]
        edges.append({"geometry_type": "LINE", "start_mm": a, "end_mm": b,
                      "length_mm": edge.Length()})
        lines.append(f'<line x1="{a[0]}" y1="{-a[2]}" x2="{b[0]}" y2="{-b[2]}"/>')
    write_json(directory / "section.json", {"schema": "cad-section/v1", "identity": identity,
               "plane": SECTION, "method": "OpenCascade BRepAlgoAPI_Section on model.brep",
               "edges": edges})
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="-28 -12 56 20">'
           '<rect x="-28" y="-12" width="56" height="20" fill="white"/>'
           '<g stroke="#173c59" stroke-width="0.18" fill="none">' + ''.join(lines) + '</g>'
           '<text x="-24" y="-9" font-size="1.4">CAD section: Y = 18 mm; X right, Z up</text>'
           '<text x="-24" y="4" font-size="1.2">' + identity["version"] + '</text></svg>\n')
    (directory / "section.svg").write_text(svg)


def build_snapshot(root: Path, variant: str, source_hash: str, tolerance: float, angular_tolerance: float,
                   *, base_preview_id: str | None = None) -> dict:
    directory = root / variant
    directory.mkdir()
    shape = make_model(variant)
    shape.exportBrep(str(directory / "model.brep"))
    # Face/edge ordinals are defined by this archived BREP, never a reconstruction.
    shape = cq.Shape.importBrep(str(directory / "model.brep"))
    geometry_hash = digest(directory / "model.brep")
    export_step(shape, directory / "model.step")
    kernel = {"cadquery": cq.__version__, "cadquery-ocp": importlib.metadata.version("cadquery-ocp")}
    mesh_parameters = {"linear_deflection_mm": tolerance, "angular_deflection_radians": angular_tolerance}
    fingerprint = json.dumps({"geometry": geometry_hash, "source": source_hash,
                              "step": digest(directory / "model.step"), "kernel": kernel,
                              "mesh": mesh_parameters, "version": variant,
                              "base_preview_id": base_preview_id}, sort_keys=True).encode()
    identity = {"model_uid": MODEL_UID, "part_id": PART_ID, "version": variant,
                "preview_id": "preview-" + hashlib.sha256(fingerprint).hexdigest(),
                "geometry_sha256": geometry_hash}
    mesh = export_meshes(shape, directory, identity, tolerance, angular_tolerance)
    # Meshing can add triangulations that change BREP bbox estimates. Index the
    # fresh archived geometry to keep lookup independent of tessellation.
    shape = cq.Shape.importBrep(str(directory / "model.brep"))
    index = {"schema": "cad-geometry-index/v1", "identity": identity, "units": "mm",
             "coordinate_system": SECTION["coordinate_system"], "faces": [], "edges": []}
    for kind, elements in (("face", shape.Faces()), ("edge", shape.Edges())):
        key = "faces" if kind == "face" else "edges"
        for ordinal, element in enumerate(elements, 1):
            element_id = f"{kind}-{ordinal:04d}"
            reference = {**identity, "kind": kind, "element_id": element_id}
            index[key].append({"element_id": element_id, "ordinal": ordinal,
                               "reference": reference, "description": describe(element, kind),
                               **mesh[key][element_id]})
    write_json(directory / "geometry-index.json", index)
    export_section(shape, directory, identity)
    (directory / "references").mkdir()
    # Select actual kernel elements at the edited hole (not hard-coded ordinals).
    depth = EDITED_RECESS_DEPTH_MM if VARIANTS[variant] == "flat" else PARAMETERS["recess_depth"]
    for kind in ("face", "edge"):
        entries = index["faces" if kind == "face" else "edges"]
        face_type = "CONE" if variant == "a-countersink" else "CYLINDER"
        wanted = face_type if kind == "face" else "CIRCLE"
        candidates = [e for e in entries if e["description"]["geometry_type"] == wanted
                      and is_edited_recess(e["description"], depth, kind)]
        if len(candidates) != 1:
            raise ValueError(f"Cannot uniquely identify edited-hole {kind}")
        write_json(directory / "references" / f"{kind}.json", candidates[0]["reference"])
    manifest = {"schema": "cad-sample-snapshot/v1", "identity": identity,
                "base_preview_id": base_preview_id, "units": {"CAD": "mm", "STL": "mm", "GLB": "m"},
                "parameters": {**PARAMETERS, "edited_recess": VARIANTS[variant], "edited_recess_depth_mm": depth},
                "source": {"path": "../source", "sha256": source_hash},
                "kernel": kernel,
                "meshing": mesh_parameters, "volume_mm3": shape.Volume(), "bbox_mm": bbox(shape),
                "artifacts": artifacts(directory)}
    write_json(directory / "manifest.json", manifest)
    return manifest


def compare(before: Path, after: Path, output: Path) -> dict:
    old_manifest, _, old = load_snapshot(before)
    new_manifest, _, new = load_snapshot(after)
    if old_manifest["identity"]["model_uid"] != new_manifest["identity"]["model_uid"]:
        raise ValueError("Cannot automatically pair different model UIDs")
    return compare_part(old, new, old_manifest["identity"], new_manifest["identity"], PART_ID, output)


def compare_part(old, new, before, after, part_id, output):
    return compare_parts([(part_id, old, new)], before, after, output)


def compare_parts(pairs, before, after, output):
    """Archive differences for explicitly paired parts with unique stable IDs."""
    pairs = list(pairs)
    if len({part for part, _, _ in pairs}) != len(pairs):
        raise ValueError("Duplicate part identity")
    empty_directory(output)
    changes = []
    for i, (part_id, old, new) in enumerate(pairs, 1):
        change_id = f"solid-difference-{i}"
        prefix = f"{change_id}/" if len(pairs) > 1 else ""
        regions = compare_regions(old, new, before, after, part_id, output, prefix, change_id)
        if any(regions.values()):
            changes.append({"change_id": change_id, "type": "modified", "part_id": part_id,
                            "location_status": "confirmed-by-kernel", "regions": regions})
    result = {"schema": "cad-geometric-diff/v1", "units": "mm", "before": before, "after": after,
              "method": "OpenCascade exact BREP boolean subtraction in both directions",
              "volume_tolerance_mm3": 1e-7, "changes": changes,
              "scope": "Explicitly matched aligned parts", "artifacts": artifacts(output)}
    write_json(output / "diff.json", result)
    return result


def compare_regions(old, new, before, after, part_id, output, prefix, change_id):
    regions = {}
    for name, delta in (("removed", old.cut(new)), ("added", new.cut(old))):
        solids = [s for s in delta.Solids() if s.Volume() > 1e-7]
        if not solids:
            regions[name] = None
            continue
        geometry = cq.Compound.makeCompound(solids)
        if not geometry.isValid():
            raise ValueError("Invalid kernel difference")
        target = output / f"{prefix}{name}"
        target.mkdir(parents=True)
        geometry.exportBrep(str(target / "model.brep"))
        identity = {"kind": "difference-region", "region_id": name, "part_id": part_id,
                    "before_preview_id": before["preview_id"],
                    "after_preview_id": after["preview_id"]}
        if prefix:
            identity["change_id"] = change_id
        export_meshes(geometry, target, identity)
        regions[name] = {"volume_mm3": sum(s.Volume() for s in solids),
                         "bbox_mm": bbox(cq.Shape.importBrep(str(target / "model.brep"))),
                         "solid_count": len(solids), "glb": f"{prefix}{name}/model.glb", "stl": f"{prefix}{name}/model.stl",
                         "brep": f"{prefix}{name}/model.brep"}
    return regions


def archive_source(output: Path) -> str:
    source = output / "source"
    source.mkdir()
    for path in sorted(Path(__file__).parent.glob("*")):
        if path.suffix in (".py", ".txt"):
            shutil.copyfile(path, source / path.name)
    source_inventory = artifacts(source)
    source_hash = hashlib.sha256(json.dumps(source_inventory, sort_keys=True).encode()).hexdigest()
    write_json(source / "inventory.json", source_inventory)
    return source_hash


def build(output: Path, tolerance: float = 0.05, angular_tolerance: float = 0.12) -> dict:
    if not math.isfinite(tolerance) or tolerance <= 0 or not math.isfinite(angular_tolerance) or not 0 < angular_tolerance <= math.pi:
        raise ValueError("Meshing tolerances must be finite and positive; angular tolerance <= pi")
    empty_directory(output)
    source_hash = archive_source(output)
    manifests = [build_snapshot(output, v, source_hash, tolerance, angular_tolerance) for v in VARIANTS]
    manifests[1]["base_preview_id"] = manifests[0]["identity"]["preview_id"]
    write_json(output / "b-counterbore" / "manifest.json", manifests[1])
    diff = compare(output / "a-countersink", output / "b-counterbore", output / "diff")
    result = {"schema": "cad-sample-pair/v1", "model_uid": MODEL_UID,
              "snapshots": [{"path": v, "identity": m["identity"]} for v, m in zip(VARIANTS, manifests)],
              "diff": "diff/diff.json", "change_count": len(diff["changes"])}
    write_json(output / "pair.json", result)
    return result


def build_candidate(output: Path, base: Path) -> dict:
    before, _, solid = load_snapshot(base)
    identity = before["identity"]
    variant = "b-counterbore"
    if (identity["model_uid"], identity["part_id"], identity["version"]) != (MODEL_UID, PART_ID, variant):
        raise ValueError("Depth edits require the fan-seat B counterbore snapshot")
    previous_depth = before["parameters"].get("edited_recess_depth_mm", PARAMETERS["recess_depth"])
    depth = EDITED_RECESS_DEPTH_MM
    top = PARAMETERS["thickness"]
    if not (0 < previous_depth < top and 0 < depth < top) or previous_depth == depth:
        raise ValueError("New recess depth must differ from the base and remain within the plate")
    expected_base = make_model(variant, previous_depth)
    if solid.cut(expected_base).Volume() > 1e-7 or expected_base.cut(solid).Volume() > 1e-7:
        raise ValueError("Archived BREP differs from the supported fan-seat base geometry")

    empty_directory(output)
    meshing = before["meshing"]
    manifest = build_snapshot(output, variant, archive_source(output), meshing["linear_deflection_mm"],
                              meshing["angular_deflection_radians"], base_preview_id=identity["preview_id"])
    candidate = output / variant
    difference = compare(base, candidate, candidate / "diff")
    changes = difference["changes"]
    region = "removed" if depth > previous_depth else "added"
    opposite = "added" if region == "removed" else "removed"
    if len(changes) != 1 or changes[0]["regions"][opposite] is not None or not changes[0]["regions"][region]:
        raise ValueError("Kernel comparison did not find a single-direction recess change")
    delta = changes[0]["regions"][region]
    radius, hole_radius = PARAMETERS["recess_radius"], PARAMETERS["hole_radius"]
    expected_volume = math.pi * (radius ** 2 - hole_radius ** 2) * abs(depth - previous_depth)
    x, y = PARAMETERS["edited_hole"]
    low = (x - radius, y - radius, top - max(depth, previous_depth))
    high = (x + radius, y + radius, top - min(depth, previous_depth))
    if (not math.isclose(delta["volume_mm3"], expected_volume, abs_tol=1e-6)
            or math.dist(delta["bbox_mm"]["min"], low) > 1e-6
            or math.dist(delta["bbox_mm"]["max"], high) > 1e-6):
        raise ValueError("Kernel delta does not match the annotated hole's expected depth change")

    manifest["artifacts"] = artifacts(candidate)
    write_json(candidate / "manifest.json", manifest)
    return manifest

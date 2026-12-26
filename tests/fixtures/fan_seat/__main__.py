"""Generate a frozen pair for offline geometric comparisons."""
import argparse
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import shutil
import sys

import cadquery as cq

from cad_samples.generate import artifacts, compare, empty_directory, export_step
from cad_samples.mesh import export_meshes
from cad_samples.model import bbox, describe
from cad_samples.snapshot import digest, write_json
from .model import (EDITED_RECESS_DEPTH_MM, MODEL_UID, PART_ID, PARAMETERS, SECTION,
                    VARIANTS, is_edited_recess, make_model, section_shape)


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


def archive_source(output: Path) -> str:
    source = output / "source"
    source.mkdir()
    shutil.copyfile(Path(__file__).with_name("model.py"), source / "model.py")
    shutil.copyfile(Path(__file__).resolve().parents[3] / "cad_samples" / "requirements.txt", source / "requirements.txt")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--tolerance", type=float, default=0.05)
    parser.add_argument("--angular-tolerance", type=float, default=0.12)
    args = parser.parse_args()
    try:
        result = build(args.output, args.tolerance, args.angular_tolerance)
    except (ValueError, OSError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

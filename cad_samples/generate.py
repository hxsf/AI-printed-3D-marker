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
from .model import MODEL_UID, PART_ID, PARAMETERS, SECTION, VARIANTS, bbox, describe, make_model, section_shape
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


def build_snapshot(root: Path, variant: str, source_hash: str, tolerance: float, angular_tolerance: float) -> dict:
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
                              "mesh": mesh_parameters, "version": variant}, sort_keys=True).encode()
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
    for kind in ("face", "edge"):
        entries = index["faces" if kind == "face" else "edges"]
        candidates = [e for e in entries if e["description"]["bbox_mm"]["min"][0] > 14
                      and e["description"]["bbox_mm"]["min"][1] > 14
                      and e["description"]["bbox_mm"]["min"][2] > 4.1]
        if kind == "face":
            wanted = "CONE" if variant == "a-countersink" else "CYLINDER"
            candidates = [e for e in candidates if e["description"]["geometry_type"] == wanted]
        else:
            candidates = [e for e in candidates if e["description"]["geometry_type"] == "CIRCLE"
                          and e["description"]["bbox_mm"]["min"][2] > 5.9]
        if len(candidates) != 1:
            raise ValueError(f"Cannot uniquely identify edited-hole {kind}")
        write_json(directory / "references" / f"{kind}.json", candidates[0]["reference"])
    manifest = {"schema": "cad-sample-snapshot/v1", "identity": identity,
                "base_preview_id": None, "units": {"CAD": "mm", "STL": "mm", "GLB": "m"},
                "parameters": {**PARAMETERS, "edited_recess": VARIANTS[variant]},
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
    empty_directory(output)
    regions = {}
    for name, delta in (("removed", old.cut(new)), ("added", new.cut(old))):
        solids = [s for s in delta.Solids() if s.Volume() > 1e-7]
        if not solids:
            regions[name] = None
            continue
        geometry = cq.Compound.makeCompound(solids)
        if not geometry.isValid():
            raise ValueError("Invalid kernel difference")
        target = output / name
        target.mkdir()
        geometry.exportBrep(str(target / "model.brep"))
        identity = {"kind": "difference-region", "region_id": name,
                    "before_preview_id": old_manifest["identity"]["preview_id"],
                    "after_preview_id": new_manifest["identity"]["preview_id"]}
        export_meshes(geometry, target, identity)
        regions[name] = {"volume_mm3": sum(s.Volume() for s in solids),
                         "bbox_mm": bbox(cq.Shape.importBrep(str(target / "model.brep"))),
                         "solid_count": len(solids), "glb": f"{name}/model.glb", "stl": f"{name}/model.stl",
                         "brep": f"{name}/model.brep"}
    changes = []
    if any(regions.values()):
        changes.append({"change_id": "solid-difference-1", "type": "modified", "part_id": PART_ID,
                        "location_status": "confirmed-by-kernel", "regions": regions,
                        "highlight": "Overlay each region GLB in its CAD-aligned position; removed is viewed on before, added on after"})
    result = {"schema": "cad-geometric-diff/v1", "units": "mm",
              "before": old_manifest["identity"], "after": new_manifest["identity"],
              "method": "OpenCascade exact BREP boolean subtraction in both directions",
              "volume_tolerance_mm3": 1e-7, "changes": changes,
              "scope": "Single aligned part; no guessed cross-version face correspondence",
              "artifacts": artifacts(output)}
    write_json(output / "diff.json", result)
    return result


def build(output: Path, tolerance: float = 0.05, angular_tolerance: float = 0.12) -> dict:
    if not math.isfinite(tolerance) or tolerance <= 0 or not math.isfinite(angular_tolerance) or not 0 < angular_tolerance <= math.pi:
        raise ValueError("Meshing tolerances must be finite and positive; angular tolerance <= pi")
    empty_directory(output)
    source = output / "source"
    source.mkdir()
    for path in sorted(Path(__file__).parent.glob("*")):
        if path.suffix in (".py", ".txt"):
            shutil.copyfile(path, source / path.name)
    source_inventory = artifacts(source)
    source_hash = hashlib.sha256(json.dumps(source_inventory, sort_keys=True).encode()).hexdigest()
    write_json(source / "inventory.json", source_inventory)
    manifests = [build_snapshot(output, v, source_hash, tolerance, angular_tolerance) for v in VARIANTS]
    manifests[1]["base_preview_id"] = manifests[0]["identity"]["preview_id"]
    write_json(output / "b-counterbore" / "manifest.json", manifests[1])
    diff = compare(output / "a-countersink", output / "b-counterbore", output / "diff")
    result = {"schema": "cad-sample-pair/v1", "model_uid": MODEL_UID,
              "snapshots": [{"path": v, "identity": m["identity"]} for v, m in zip(VARIANTS, manifests)],
              "diff": "diff/diff.json", "change_count": len(diff["changes"])}
    write_json(output / "pair.json", result)
    return result

"""Export CAD artifacts and compute exact differences on version-bound solids."""
from pathlib import Path
import re

import cadquery as cq

from .mesh import export_meshes
from .model import bbox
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
    # Normalize the FILE_NAME timestamp before hashing, leaving STEP entities untouched.
    header, separator, entities = path.read_bytes().partition(b"\nENDSEC;")
    header, count = re.subn(
        rb"(?m)^(FILE_NAME\('[^']*',')\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?=',)",
        rb"\g<1>1970-01-01T00:00:00", header,
    )
    if not separator or count != 1:
        raise ValueError("Unexpected OCCT STEP header; cannot normalize export timestamp")
    path.write_bytes(header + separator + entities)


def compare(before: Path, after: Path, output: Path) -> dict:
    old_manifest, _, old = load_snapshot(before)
    new_manifest, _, new = load_snapshot(after)
    left, right = old_manifest["identity"], new_manifest["identity"]
    if left["model_uid"] != right["model_uid"] or left["part_id"] != right["part_id"]:
        raise ValueError("Cannot automatically pair different models or parts")
    return compare_part(old, new, left, right, left["part_id"], output)


def compare_part(old, new, before, after, part_id, output):
    return compare_parts([(part_id, old, new)], before, after, output)


def compare_parts(pairs, before, after, output, *, check_mesh=None):
    """Compare declared parts in order. An explicit None parent means a new solid."""
    pairs = list(pairs)
    if len({part for part, _, _ in pairs}) != len(pairs):
        raise ValueError("Duplicate part identity")
    empty_directory(output)
    changes = []
    for i, (part_id, old, new) in enumerate(pairs, 1):
        change_id = f"solid-difference-{i}"
        prefix = f"{change_id}/" if len(pairs) > 1 else ""
        regions = compare_regions(old, new, before, after, part_id, output, prefix, change_id, check_mesh)
        if any(regions.values()):
            changes.append({"change_id": change_id, "type": "added" if old is None else "modified",
                            "part_id": part_id,
                            "location_status": "confirmed-by-kernel", "regions": regions})
    result = {"schema": "cad-geometric-diff/v1", "units": "mm", "before": before, "after": after,
              "method": "OpenCascade exact BREP boolean subtraction in both directions",
              "volume_tolerance_mm3": 1e-7, "changes": changes,
              "scope": "Explicitly matched aligned parts", "artifacts": artifacts(output)}
    if any(old is None for _, old, _ in pairs):
        result["method"] = "OpenCascade BREP differences for existing parts and full solids for additions"
        result["scope"] = "Explicitly matched parts followed by declared additions"
    write_json(output / "diff.json", result)
    return result


def compare_regions(old, new, before, after, part_id, output, prefix, change_id, check_mesh=None):
    regions = {"removed": None, "added": None}
    if old is None:
        # A new part is independent, even if it touches or overlaps another
        # solid. Never subtract the assembly from its material.
        if not new.isValid() or len(new.Solids()) != 1 or new.Volume() <= 0:
            raise ValueError("An added part must be one positive-volume solid")
        deltas = (("added", new),)
    else:
        deltas = (("removed", old.cut(new)), ("added", new.cut(old)))
    for name, delta in deltas:
        solids = delta.Solids() if old is None else [s for s in delta.Solids() if s.Volume() > 1e-7]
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
        export_meshes(geometry, target, identity, check_mesh=check_mesh)
        regions[name] = {"volume_mm3": sum(s.Volume() for s in solids),
                         "bbox_mm": bbox(cq.Shape.importBrep(str(target / "model.brep"))),
                         "solid_count": len(solids), "glb": f"{prefix}{name}/model.glb", "stl": f"{prefix}{name}/model.stl",
                         "brep": f"{prefix}{name}/model.brep"}
    return regions

"""Compare explicitly named archived parts using their preserved BREP placements.

The producer declares stable identity as (model_uid, part_id). No geometric
matching, alignment, centroid matching, or face tracking is performed here.
"""
import hashlib
import json
import math
from pathlib import Path

import cadquery as cq

from .generate import artifacts, empty_directory
from .mesh import export_meshes
from .model import bbox
from .snapshot import digest, load_snapshot, write_json

SCHEMA = "cad-part-comparison/v1"
VOLUME_TOLERANCE_MM3 = 1e-7
ROTATION_TOLERANCE = 1e-12
TRANSLATION_TOLERANCE_MM = 1e-9


def _matrix(shape):
    transform = shape.wrapped.Location().Transformation()
    matrix = [[transform.Value(row, column) for column in range(1, 5)]
              for row in range(1, 4)]
    matrix.append([0.0, 0.0, 0.0, 1.0])
    if not all(math.isfinite(value) for row in matrix for value in row):
        raise ValueError("Part placement contains a non-finite value")
    # A pose is a proper rigid transform, not a scale or mirror of local shape.
    rotation = [row[:3] for row in matrix[:3]]
    for a in range(3):
        for b in range(3):
            dot = sum(rotation[a][i] * rotation[b][i] for i in range(3))
            if not math.isclose(dot, float(a == b), rel_tol=0, abs_tol=ROTATION_TOLERANCE):
                raise ValueError("Part placement must be rigid")
    a, b, c = rotation
    determinant = (a[0] * (b[1] * c[2] - b[2] * c[1])
                   - a[1] * (b[0] * c[2] - b[2] * c[0])
                   + a[2] * (b[0] * c[1] - b[1] * c[0]))
    if not math.isclose(determinant, 1.0, rel_tol=0, abs_tol=ROTATION_TOLERANCE):
        raise ValueError("Part placement must be a proper rigid transform")
    return matrix


def _placement_changed(before, after):
    return any(not math.isclose(before[row][column], after[row][column], rel_tol=0,
                                abs_tol=TRANSLATION_TOLERANCE_MM if column == 3 else ROTATION_TOLERANCE)
               for row in range(3) for column in range(4))


def verify_unchanged_part(before, after):
    """No alignment: check original placement and material in both directions."""
    if _placement_changed(_matrix(before), _matrix(after)):
        raise ValueError("An unselected part moved")
    for delta in (before.cut(after), after.cut(before)):
        if not delta.isValid() or sum(s.Volume() for s in delta.Solids()) > VOLUME_TOLERANCE_MM3:
            raise ValueError("An unselected part changed shape")


def _declared_parts(index, shape):
    names = index.get("parts")
    if names is None:
        return None
    # load_snapshot already checked this per-snapshot declaration against topology.
    return dict(zip(names, shape.Solids(), strict=True))


def _row(part_id, before, after, reason):
    return {
        "part_id": part_id,
        "pairing_status": "unpaired",
        "pairing_method": "declared_part_id",
        "classification": "unpaired",
        "reason": reason,
        "shape_changed": None,
        "placement_changed": None,
        "before_local_to_world_mm": _matrix(before) if before is not None else None,
        "after_local_to_world_mm": _matrix(after) if after is not None else None,
        "pose_basis": "brep-toploc-location",
        "regions": {"removed": None, "added": None},
    }


def _region(delta, placement, output, prefix, identity):
    solids = [solid for solid in delta.Solids() if solid.Volume() > VOLUME_TOLERANCE_MM3]
    if not solids:
        return None
    local = cq.Compound.makeCompound(solids)
    world = local.moved(placement)
    if not local.isValid() or not world.isValid():
        raise ValueError("Invalid kernel part difference")
    directory = output / prefix
    directory.mkdir(parents=True)
    world.exportBrep(str(directory / "model.brep"))
    saved = cq.Shape.importBrep(str(directory / "model.brep"))
    export_meshes(saved, directory, identity)
    return {"volume_mm3": sum(solid.Volume() for solid in saved.Solids()),
            "bbox_mm": bbox(saved), "solid_count": len(saved.Solids()),
            "glb": f"{prefix}/model.glb", "stl": f"{prefix}/model.stl",
            "brep": f"{prefix}/model.brep"}


def compare_snapshots(before: Path, after: Path, output: Path) -> dict:
    """Write comparison/parts.json and world-space regions for frozen snapshots.

    Each input is validated by load_snapshot. Missing explicit parts on an
    otherwise valid single-solid archive means there is no stable part pairing.
    Malformed multipart archives remain invalid; this does not weaken import
    validation to manufacture an identity.
    """
    before, after, output = Path(before), Path(after), Path(output)
    old_manifest, old_index, old_shape = load_snapshot(before)
    new_manifest, new_index, new_shape = load_snapshot(after)
    old_identity, new_identity = old_manifest["identity"], new_manifest["identity"]
    old_parts, new_parts = _declared_parts(old_index, old_shape), _declared_parts(new_index, new_shape)
    input_indices = {"before": digest(before / "geometry-index.json"),
                     "after": digest(after / "geometry-index.json")}
    fingerprint = json.dumps([SCHEMA, old_identity, new_identity, input_indices,
                              VOLUME_TOLERANCE_MM3, ROTATION_TOLERANCE, TRANSLATION_TOLERANCE_MM],
                             sort_keys=True, separators=(",", ":")).encode()
    comparison_id = "part-comparison-" + hashlib.sha256(fingerprint).hexdigest()
    same_model = old_identity["model_uid"] == new_identity["model_uid"]
    rows = []
    pairs = []
    if old_parts is None or new_parts is None or not same_model:
        reason = "missing-stable-part-id" if old_parts is None or new_parts is None else "different-model-uid"
        for side, parts, shape in (("before", old_parts, old_shape), ("after", new_parts, new_shape)):
            entries = sorted(parts.items()) if parts is not None else [(None, solid) for solid in shape.Solids()]
            for part_id, solid in entries:
                row = _row(part_id, solid if side == "before" else None,
                           solid if side == "after" else None, reason)
                row["unpaired_side"] = side
                rows.append(row)
    else:
        for part_id in sorted(old_parts.keys() | new_parts.keys()):
            old, new = old_parts.get(part_id), new_parts.get(part_id)
            if old is None or new is None:
                row = _row(part_id, old, new, "part-id-only-on-one-side")
                row["unpaired_side"] = "after" if old is None else "before"
            elif old.wrapped.Location().IsIdentity() and new.wrapped.Location().IsIdentity():
                # Identity placements do not prove design placement was retained.
                row = _row(part_id, old, new, "placement-unavailable")
            else:
                row = _row(part_id, old, new, "stable-declared-part-id")
                row["pairing_status"] = "paired"
                pairs.append((len(rows), old, new))
            rows.append(row)
    empty_directory(output)
    for position, old, new in pairs:
        row = rows[position]
        # Remove only the archived, explicit TopLoc placement. No alignment is estimated.
        local_old, local_new = old.located(cq.Location()), new.located(cq.Location())
        moved = _placement_changed(row["before_local_to_world_mm"], row["after_local_to_world_mm"])
        for side, delta, placement in (("removed", local_old.cut(local_new), old.location()),
                                       ("added", local_new.cut(local_old), new.location())):
            identity = {"kind": "part-comparison-region", "comparison_id": comparison_id,
                        "part_id": row["part_id"], "side": side,
                        "before_preview_id": old_identity["preview_id"],
                        "after_preview_id": new_identity["preview_id"]}
            prefix = f"part-{position + 1}/{side}"
            row["regions"][side] = _region(delta, placement, output, prefix, identity)
        changed = any(region is not None for region in row["regions"].values())
        row.update(shape_changed=changed, placement_changed=moved,
                   classification=("placement_and_shape_changed" if moved and changed else
                                   "placement_changed" if moved else "shape_changed" if changed else "unchanged"))
    report = {"schema": SCHEMA, "comparison_id": comparison_id,
              "before": old_identity, "after": new_identity, "units": "mm",
              "pairing_method": "declared_part_id",
              "pairing_basis": "Producer-declared stable (model_uid, part_id); never inferred from geometry",
              "input_geometry_index_sha256": input_indices,
              "volume_tolerance_mm3": VOLUME_TOLERANCE_MM3,
              "placement_tolerance": {"rotation": ROTATION_TOLERANCE, "translation_mm": TRANSLATION_TOLERANCE_MM},
              "parts": rows, "artifacts": artifacts(output),
              "scope": "Explicit declared part IDs and preserved BREP TopLoc placements",
              "limitations": ["No automatic alignment or feature tracking",
                              "Both identity placements are unpaired because baked design placement is unavailable",
                              "Local shape change uses bidirectional exact BREP volume differences above tolerance"]}
    write_json(output / "parts.json", report)
    return report

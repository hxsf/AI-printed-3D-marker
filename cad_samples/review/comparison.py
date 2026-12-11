"""Section the exact archived region also used by a verified Diff GLB."""
import json
import math
from pathlib import Path
import re

import cadquery as cq

from ..snapshot import digest, load_snapshot
from .section import intersect_shape, make_plane


def legacy_region(snapshot, manifest, index, comparison_id, part_id, side):
    """Resolve one existing root-part Diff; never rewrite or invent an archive."""
    report_path = snapshot / "diff/diff.json"
    inventory = manifest["artifacts"]
    if ("comparison/parts.json" in inventory or "parts" in index
            or "diff/diff.json" not in inventory or side not in ("removed", "added")):
        raise ValueError("Legacy comparison requires an archived root-part Diff")
    report = json.loads(report_path.read_text())
    report_sha = digest(report_path)
    descriptor = inventory["diff/diff.json"]
    if (descriptor.get("sha256") != report_sha
            or descriptor.get("bytes") != report_path.stat().st_size
            or comparison_id != f"legacy-diff:{report_sha}:solid-difference-1"):
        raise ValueError("Legacy comparison ID does not match the frozen report")
    before, after = report.get("before", {}), report.get("after", {})
    identity_keys = {"model_uid", "part_id", "preview_id", "version", "geometry_sha256"}
    if (not isinstance(before, dict) or set(before) != identity_keys
            or not all(isinstance(value, str) and value for value in before.values())
            or not re.fullmatch(r"[a-f0-9]{64}", before["geometry_sha256"])
            or report.get("schema") != "cad-geometric-diff/v1" or report.get("units") != "mm"
            or report.get("volume_tolerance_mm3") != 1e-7
            or after != manifest["identity"] or before["preview_id"] != manifest["base_preview_id"]
            or before["preview_id"] == after["preview_id"]
            or before["model_uid"] != after["model_uid"]
            or before["part_id"] != after["part_id"] or part_id != after["part_id"]):
        raise ValueError("Legacy comparison does not match the frozen root-part pair")
    changes = report.get("changes")
    if not isinstance(changes, list) or len(changes) != 1:
        raise ValueError("Legacy comparison requires one uniquely identified change")
    change = changes[0]
    if (change.get("change_id") != "solid-difference-1" or change.get("part_id") != part_id
            or change.get("type") != "modified" or change.get("location_status") != "confirmed-by-kernel"):
        raise ValueError("Legacy comparison change is not uniquely bound")
    regions = change.get("regions")
    if not isinstance(regions, dict) or set(regions) != {"added", "removed"} or regions[side] is None:
        raise ValueError("Legacy comparison has no region on the requested side")
    expected = set()
    for direction, region in regions.items():
        if region is None:
            continue
        volume = region.get("volume_mm3")
        count = region.get("solid_count")
        bounds = region.get("bbox_mm", {})
        minimum, maximum = bounds.get("min"), bounds.get("max")
        if (not isinstance(volume, (int, float)) or not math.isfinite(volume) or volume <= 0
                or type(count) is not int or count < 1
                or not isinstance(minimum, list) or not isinstance(maximum, list)
                or len(minimum) != 3 or len(maximum) != 3
                or not all(isinstance(a, (int, float)) and isinstance(b, (int, float))
                           and math.isfinite(a) and math.isfinite(b) and a <= b
                           for a, b in zip(minimum, maximum))):
            raise ValueError("Legacy comparison region measurements are invalid")
        for extension in ("brep", "glb", "stl"):
            name = f"{direction}/model.{extension}"
            declared = report.get("artifacts", {}).get(name)
            path = snapshot / "diff" / name
            if (region.get(extension) != name or not isinstance(declared, dict)
                    or declared != inventory.get("diff/" + name)
                    or not path.is_file() or path.stat().st_size == 0
                    or declared.get("bytes") != path.stat().st_size
                    or declared.get("sha256") != digest(path)):
                raise ValueError("Legacy comparison region differs from its frozen inventory")
            expected.add(name)
    if (set(report.get("artifacts", {})) != expected
            or {name for name in inventory if name.startswith("diff/")} !=
            {"diff/diff.json", *("diff/" + name for name in expected)}):
        raise ValueError("Legacy comparison artifact set is ambiguous")
    region = regions[side]
    return report_path, report, region, snapshot / "diff" / region["brep"], report["artifacts"][region["brep"]]


def comparison_section(snapshot: Path, output: Path, *, comparison_id: str, part_id: str,
                       side: str, section_id: str, revision: int, origin, normal):
    if not section_id.strip() or revision < 0:
        raise ValueError("Section ID must be nonempty and revision must be nonnegative")
    if output.resolve().is_relative_to(snapshot.resolve()):
        raise ValueError("Section output must be outside the source snapshot")
    manifest, index, _ = load_snapshot(snapshot)
    if comparison_id.startswith("legacy-diff:"):
        report_path, report, region, brep_path, declared = legacy_region(
            snapshot, manifest, index, comparison_id, part_id, side)
    else:
        report_path, report, region, brep_path, declared = part_region(
            snapshot, manifest, index, comparison_id, part_id, side)
    shape = cq.Shape.importBrep(str(brep_path))
    volume = sum(solid.Volume() for solid in shape.Solids())
    if (not shape.isValid() or not shape.Solids() or not math.isfinite(volume)
            or not math.isclose(volume, region["volume_mm3"], abs_tol=1e-7, rel_tol=1e-9)):
        raise ValueError("Comparison region is not the declared solid")
    plane, frame = make_plane(origin, normal)
    frame["coordinate_system"] = index["coordinate_system"]
    # Region faces have no original face identity; do not invent native references.
    binding = {"comparison_id": comparison_id, "part_id": part_id, "side": side,
               "report_sha256": digest(report_path), "region_sha256": declared["sha256"],
               "before": report["before"], "after": report["after"]}
    return intersect_shape(shape, output, plane=plane, frame=frame,
                           identity=manifest["identity"], section_id=section_id,
                           revision=revision, coincident=[], comparison=binding)


def part_region(snapshot, manifest, index, comparison_id, part_id, side):
    """Keep the existing multipart report selection and guards unchanged."""
    report_path = snapshot / "comparison/parts.json"
    if "comparison/parts.json" not in manifest["artifacts"]:
        raise ValueError("Snapshot has no archived part comparison")
    report = json.loads(report_path.read_text())
    if (report.get("schema") != "cad-part-comparison/v1" or report.get("units") != "mm"
            or report.get("comparison_id") != comparison_id
            or report.get("after") != manifest["identity"]
            or report.get("before", {}).get("preview_id") != manifest["base_preview_id"]
            or side not in ("removed", "added") or part_id not in index.get("parts", [])):
        raise ValueError("Part comparison does not match the archived pair")
    matching = [part for part in report["parts"] if part.get("part_id") == part_id]
    if len(matching) != 1 or matching[0].get("pairing_status") != "paired":
        raise ValueError("Part comparison is not uniquely paired")
    region = matching[0]["regions"][side]
    if region is None:
        raise ValueError("Part has no shape-change region on the requested side")
    path = region["brep"]
    if not isinstance(path, str) or not re.fullmatch(r"part-[1-9][0-9]*/" + side + r"/model\.brep", path):
        raise ValueError("Invalid part comparison region path")
    declared = report["artifacts"][path]
    if declared != manifest["artifacts"].get("comparison/" + path):
        raise ValueError("Comparison region inventory differs from the archive")
    brep_path = snapshot / "comparison" / path
    if digest(brep_path) != declared["sha256"] or brep_path.stat().st_size != declared["bytes"]:
        raise ValueError("Comparison region digest mismatch")
    return report_path, report, region, brep_path, declared

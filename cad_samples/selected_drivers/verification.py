"""Reopen both pinned BREPs and verify the selected feature before publication."""

import json
import math

import cadquery as cq

from ..freecad_pcb.archive import PARTDESIGN_UID, fingerprint, frozen
from ..freecad_pcb.selected import lineage
from ..model import bbox
from ..review.direction import pick_direction
from .partdesign import DRIVER as POCKET, ROOT_BREP, ROOT_SHA256, pocket_floor
from .rect import RectPocketTools, floor as rect_floor
from .rect_values import units100
from .r1 import DRIVER as LEFT, left_top

LENGTH = 1e-5
VOLUME = 1e-4


def _near(actual, expected, tolerance=LENGTH):
    if not abs(actual - expected) <= tolerance:
        raise ValueError("Measured geometry differs from the requested edit")


def _same_volume(a, b):
    _near(a.cut(b).Volume(), 0, VOLUME)
    _near(b.cut(a).Volume(), 0, VOLUME)


def _material(shape, depth):
    # Intersection must be one continuous segment of material from the base
    # to the floor, independent of the native feature's reported length.
    if (len(shape.Solids()), len(shape.Faces()), len(shape.Edges())) != (1, 23, 63):
        raise ValueError("Unexpected PartDesign topology")
    axis = cq.Edge.makeLine((0, 0, -110), (0, 0, 10))
    segment, = shape.intersect(axis).Edges()
    _near(segment.BoundingBox().zmin, -100)
    _near(segment.BoundingBox().zmax, -depth)
    _near(segment.Length(), 100 - depth)


def _rect_material(shape, depth, dims):
    length, width, t, x, y, dx, dy, _ = [n / 100 for n in dims]
    stock = cq.Solid.makeBox(length, width, t, (0, 0, -t))
    recess = cq.Solid.makeBox(dx, dy, depth, (x, y, -depth))
    _same_volume(shape, stock.cut(recess))
    centre = (x + dx / 2, y + dy / 2)
    axis = cq.Edge.makeLine((*centre, -t - 1), (*centre, 1))
    segment, = shape.intersect(axis).Edges()
    _near(segment.BoundingBox().zmin, -t)
    _near(segment.BoundingBox().zmax, -depth)
    _near(segment.Length(), t - depth)


def _verify_pocket(old, new, before, after, selected, proof, readback, version, dims):
    _, old_index, parent = old
    _, new_index, body = new
    if dims is None:
        if before != 15 or not before < after <= 17:
            raise ValueError("Unexpected PartDesign depth")
        ref, floor = pocket_floor(parent, old_index, before)
        next_ref, lowered = pocket_floor(body, new_index, after)
        _material(parent, before)
        _material(body, after)
    else:
        if not dims[-1] == units100(before) < units100(after) <= dims[2] - 100:
            raise ValueError("Unexpected rectangular pocket depth")
        ref, floor = rect_floor(parent, old_index, before, dims=dims)
        next_ref, lowered = rect_floor(body, new_index, after, dims=dims)
        _rect_material(parent, before, dims)
        _rect_material(body, after, dims)
    if (ref != selected
            or next_ref != proof["pocket_floor_reference"] or readback["type"] != "Length"
            or readback["feature"] != "Pocket" or readback["part_id"] != "Body"
            or readback["native_file_sha256"] != version["fcstd_sha256"]):
        raise ValueError("Unexpected Pocket binding")
    _near(lowered.Area(), floor.Area())
    for item in (proof, readback):
        _near(item["floor_z_mm"], lowered.BoundingBox().zmax)
        _near(item["pocket_depth_mm"], after)
    removed = parent.cut(body)
    _near(body.cut(parent).Volume(), 0, VOLUME)
    _near(removed.Volume(), floor.Area() * (after - before), VOLUME)
    _near(parent.Volume() - body.Volume(), removed.Volume(), VOLUME)
    # A matching amount of material removed elsewhere must also fail.
    expected = cq.Solid.extrudeLinear(floor.outerWire(), floor.innerWires(), (0, 0, before - after))
    _same_volume(removed, expected)
    if dims is not None:
        x, y, dx, dy = [n / 100 for n in dims[3:7]]
        _near(removed.Volume(), dx * dy * (after - before), VOLUME)
        _near(math.dist(bbox(removed)["min"], (x, y, -after)), 0)
        _near(math.dist(bbox(removed)["max"], (x + dx, y + dy, -before)), 0)
    return removed


def _verify_r1(old, new, before, after, selected, proof, readback):
    _, old_index, parent = old
    _, new_index, body = new
    if (not 10 <= before < after <= 11 or left_top(parent, old_index, before) != selected
            or left_top(body, new_index, after) != proof["left_top_reference"]):
        raise ValueError("Unexpected R1 binding")
    base, left, right = parent.Solids()
    next_base, raised, next_right = body.Solids()
    _same_volume(base, next_base)
    _same_volume(right, next_right)
    _near(left.BoundingBox().zmax, before + 3)
    _near(raised.BoundingBox().zmax, after + 3)
    for item in (proof, readback):
        _near(item["left_top_mm"], raised.BoundingBox().zmax)
        _near(item["left_height_mm"], after)
    added = raised.cut(left)
    _near(left.cut(raised).Volume(), 0, VOLUME)
    _near(added.Volume(), 64 * (after - before), VOLUME)
    _same_volume(added, cq.Solid.makeBox(8, 8, after - before, (5, 8, before + 3)))
    return added


def _verify_binding(parent, selection, expected, proof, pocket, dims):
    source, old_version = parent
    before, after = expected["before_mm"], expected["after_mm"]
    decision = expected["decision"]
    driver, feature = (POCKET, "Pocket") if pocket else (LEFT, "left")
    selected = {k: selection[k] for k in ("feature", "reference", "anchor_mm", "normal")}
    target = {k: v for k, v in selection.items() if k not in ("status", "selection_id")}
    token = fingerprint([old_version, expected["origin"], expected["inspection"], target])
    initial = dims[-1] / 100 if dims is not None else (15 if pocket else 10)
    edge = lineage(expected["root_version"], old_version, initial, before, after)
    if (old_version != proof["parent"] or old_version != expected["source_version"]
            or selection["root_id"] != edge["root_id"] or selection["parent_id"] != edge["parent_id"]
            or any(expected[k] != v for k, v in edge.items()) or expected["scope"] != "preview_only"
            or fingerprint(proof["mark"]) != fingerprint(expected) or expected["selection"] != selected
            or selection["selection_id"] != token or proof["expected_old_mm"] != before
            or decision["selection_id"] != selection["selection_id"] or selection["feature"] != feature
            or not driver == proof["driver"] == selection["driver_id"] == decision["driver_id"]
            or selection["current_mm"] != before or decision["kind"] != "edit" or round(after, 2) != after
            or decision["op"] not in (("add",) if pocket else ("add", "set"))
            or decision["operand_mm"] != (after if decision["op"] == "set" else edge["step_mm"])):
        raise ValueError("Wrong parent, selection or edit")
    if pocket and (expected["origin"] is not None or expected["root_version"] != old_version
                   or proof["root_fcstd_sha256"] != old_version["fcstd_sha256"]):
        raise ValueError("Only the original root may be edited")
    if pocket and dims is None and (old_version["fcstd_sha256"] != ROOT_SHA256
                                    or old_version["identity"]["geometry_sha256"] != ROOT_BREP):
        raise ValueError("Only the original PartDesignExample may be edited")
    if dims is not None:
        pick = expected["inspection"]
        if units100(decision["operand_mm"]) != units100(after) - units100(before):
            raise ValueError("Unexpected pocket increment")
        saved = pick_direction(source, pick["cad_reference"], pick["anchor_mm"], 0.05)
        if saved["reference"] != selected["reference"] or list(saved["direction"]) != selected["normal"]:
            raise ValueError("Changed saved pocket face")
        _near(math.dist(saved["point_mm"], selected["anchor_mm"]), 0)
    anchor = pick_direction(source, selected["reference"], selected["anchor_mm"], LENGTH)
    if list(anchor["direction"]) != selected["normal"] or anchor["direction"] != (0, 0, 1):
        raise ValueError("Unexpected face normal")
    return selected["reference"]


def verify(parent, selection, expected, staged, *, rect=None):
    """Both endpoints are (snapshot, pin) pairs from the locked local host."""
    snapshot, version = staged
    binding = dims = None
    if rect is not None:
        if (type(rect) is not RectPocketTools or not rect.matches(expected["inspection"])
                or parent != (rect._base, rect._version)):
            raise ValueError("Missing retained rectangular pocket root")
        binding = rect.binding
        dims = binding["dims100"]
    old, new = frozen(*parent, binding=binding), frozen(*staged, binding=binding)
    proof = json.loads((snapshot / "provenance.json").read_bytes())
    readback = json.loads((snapshot / "readback.json").read_bytes())
    diff = json.loads((snapshot / "diff/diff.json").read_bytes())
    prior, identity = parent[1]["identity"], version["identity"]
    before, after = expected["before_mm"], expected["after_mm"]
    pocket = rect is not None or prior["model_uid"] == PARTDESIGN_UID
    parameter = "pocket_depth_mm" if pocket else "left_height_mm"
    if ((not pocket and prior["model_uid"] != "public-review-fixture-r1")
            or identity["model_uid"] != prior["model_uid"] or identity["part_id"] != prior["part_id"]
            or new[0]["base_preview_id"] != prior["preview_id"] or identity["preview_id"] == prior["preview_id"]
            or before != old[0]["parameters"][parameter] or after != new[0]["parameters"][parameter]
            or diff["before"] != prior or diff["after"] != identity):
        raise ValueError("Mismatched CAD versions")
    ref = _verify_binding(parent, selection, expected, proof, pocket, dims)
    if pocket:
        change = _verify_pocket(old, new, before, after, ref, proof, readback, version, dims)
        part, changed, unchanged = "Body", "removed", "added"
        fields = ("pocket_depth_mm", "floor_z_mm", "removed_mm3")
    else:
        change = _verify_r1(old, new, before, after, ref, proof, readback)
        part, changed, unchanged = "left", "added", "removed"
        fields = ("left_top_mm", "added_mm3")
    _verify_difference(snapshot, new[0], proof, diff, change, part, changed, unchanged, pocket)
    return {key: proof[key] for key in fields}


def verify_continuation(old, expected, staged, *, source_base_preview_id):
    """Check the incoming edge again and measure the direct parent against the staged child."""
    snapshot, version = staged
    pick = expected["inspection"]
    binding = pick["binding"]
    before, after = expected["before_mm"], expected["after_mm"]
    dims = [*binding["dims100"][:7], units100(before)]
    new = frozen(snapshot, version, binding=binding)
    proof = json.loads((snapshot / "provenance.json").read_bytes())
    actual = json.loads((snapshot / "readback.json").read_bytes())
    diff = json.loads((snapshot / "diff/diff.json").read_bytes())
    parent, root = expected["source_version"], expected["root_version"]
    prior, identity = parent["identity"], version["identity"]
    selection = expected["selection"]
    if (fingerprint(proof["mark"]) != fingerprint(expected) or proof["parent"] != parent
            or expected["origin"] is None or prior != old[0]["identity"]
            or expected["root_id"] != root["identity"]["preview_id"]
            or proof["root_fcstd_sha256"] != root["fcstd_sha256"]
            or old[0]["base_preview_id"] != source_base_preview_id
            or old[0]["parameters"]["pocket_depth_mm"] != before
            or new[0]["base_preview_id"] != prior["preview_id"] or expected["parent_id"] != prior["preview_id"]
            or diff["before"] != prior or diff["after"] != identity
            or proof["native_checks"] != {"dependents": [], "dims100": dims}
            or proof["expected_old_mm"] != before or selection["normal"] != [0, 0, 1]):
        raise ValueError("Invalid direct parent measurement")
    _near(math.dist(selection["anchor_mm"], [*pick["anchor_mm"][:2], -before]), 0)
    removed = _verify_pocket(old, new, before, after, selection["reference"], proof, actual, version, dims)
    _verify_difference(snapshot, new[0], proof, diff, removed, "Body", "removed", "added", True)
    return {key: proof[key] for key in ("pocket_depth_mm", "floor_z_mm", "removed_mm3")}


def _verify_difference(snapshot, manifest, proof, diff, change, part, changed, unchanged, pocket):
    entry, = diff["changes"]
    region = entry["regions"][changed]
    if (entry["part_id"] != part or entry["regions"][unchanged] is not None or not region
            or region["volume_mm3"] != proof[changed + "_mm3"] or region["solid_count"] != 1):
        raise ValueError("Unexpected material change")
    _near(region["volume_mm3"], change.Volume(), VOLUME)
    box = bbox(change)
    for key in ("min", "max"):
        _near(math.dist(region["bbox_mm"][key], box[key]), 0)
    path = "removed/model.brep" if pocket else "solid-difference-2/added/model.brep"
    if region["brep"] != path or "diff/" + path not in manifest["artifacts"]:
        raise ValueError("Expected one pinned material region")
    _same_volume(change, cq.Shape.importBrep(str(snapshot / "diff" / path)))

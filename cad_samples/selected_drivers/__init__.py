"""Selection-bound inspection and typed edits on retained producers only."""

from contextlib import nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

import cadquery as cq

from ..freecad_pcb import PcbTools, _ask, _reject
from ..freecad_pcb.archive import PROFILE, clearance, fingerprint, frozen, selections
from ..freecad_pcb.host import _once, _parent, _valid_id
from ..freecad_pcb.selected import _current, _stage_board, lineage
from ..review.direction import pick_direction
from .partdesign import PartDesignTools
from .rect import RectPocketTools
from .rect_input import UnsupportedFCStd
from .rect_values import units100
from .r1 import DRIVER, R1Tools, left_top, write_r1
from .verification import verify

__all__ = ["R1Tools", "PartDesignTools", "RectPocketTools", "UnsupportedFCStd",
           "inspect_target", "preview_edit", "verify"]
_POCKETS = (PartDesignTools, RectPocketTools)
_PRODUCERS = (R1Tools, PcbTools, *_POCKETS)


@dataclass(frozen=True)
class _Target:
    snapshot: Path
    version: dict
    driver: dict
    info: dict
    shape: cq.Shape


def _resolve(tools, port, root, origin, pick):
    pocket = type(tools) in _POCKETS
    rect = type(tools) is RectPocketTools
    if pocket and (origin is not None or type(pick) is not dict or type(pick.get("anchor_mm")) is not list):
        raise ValueError("Expected a PartDesign root pick")
    if rect and not tools.matches(pick):
        raise ValueError("The selection is not bound to this producer")
    snapshot, version = _parent(tools, root, origin, pick)
    manifest, index, shape = frozen(snapshot, version, binding=tools.binding if rect else None)
    readback = json.loads((snapshot / "readback.json").read_bytes())
    catalog = tools._catalog(manifest, index, shape, readback) if pocket else tools.inspect()
    if (pick["manifest_sha256"] != tools._version["manifest_sha256"]
            or catalog["source_version"] != tools._version):
        raise ValueError("Wrong root")
    point = list(pick["anchor_mm"])
    if len(point) != 3 or any(type(v) not in (float, int) for v in point):
        raise ValueError("Expected one saved CAD pick")
    if type(tools) is R1Tools or pocket:
        fields = {"cad_reference", "anchor_mm", "manifest_sha256"}
        if rect:
            fields.add("binding")
        if set(pick) != fields or pick["cad_reference"] != catalog["reference"]:
            raise ValueError("Only the pinned feature face is editable")
    if pocket:
        ref, driver = catalog["reference"], catalog["driver"]
        current, axis, missing = driver["value_mm"], "Z", ["operand_mm"]
    elif type(tools) is R1Tools:
        current = readback["left_height_mm"]
        if current != manifest["parameters"]["left_height_mm"] or readback["left_top_mm"] != 3 + current:
            raise ValueError("Invalid left height")
        ref = left_top(shape, index, current)
        point[2] += current - 10
        driver = {"name": DRIVER, "value_mm": current, "range_mm": [10, 11],
                  "editable_feature": "left", "dependents": [], "fixed": ["base", "right"]}
        axis, missing = "Z", ["operand_mm"]
    else:
        if (type(port) is not int or not 0 < port <= 65535 or not _current(port, pick)
                or catalog["clearance"] is not None or pick["cad_identity"] != tools._version["identity"]
                or pick["cad_reference"] != catalog["selections"]["Board"]["reference"]):
            raise ValueError("Not the current saved PCB face")
        current = readback["board_x_mm"]
        if current != manifest["parameters"]["board_x_mm"]:
            raise ValueError("BoardX mismatch")
        # Transfer the user's off-centre anchor through this driver's displacement,
        # then resolve the semantic site and project again on the *parent* BREP.
        point[0] += current - catalog["driver"]["value_mm"]
        ref = selections(shape, index, current)["Board"]["reference"]
        driver = {**catalog["driver"], "value_mm": current}
        axis = "X"
        missing = pick["missing_measurements"] if origin is None else []
        if origin is not None:
            prior = json.loads((snapshot / "provenance.json").read_bytes())["clearance"]
            if prior["basis"] != PROFILE or not prior["passes"]:
                raise ValueError("Unverified parent sweep")
    projection = pick_direction(snapshot, ref, point, 0.05)
    if projection["direction"] != (0, 0, 1):
        raise ValueError("Only the upward face is editable")
    target = {"feature": driver["editable_feature"], "driver_id": driver["name"],
              "current_mm": current, "frame": "assembly", "axis": axis,
              "dependents": driver["dependents"], "fixed": driver["fixed"], "missing": missing,
              "root_id": tools._version["identity"]["preview_id"], "parent_id": version["identity"]["preview_id"],
              "reference": ref, "anchor_mm": list(projection["point_mm"]), "normal": list(projection["direction"])}
    if pocket:
        target.update({key: driver[key] for key in ("range_mm", "resolution_mm", "ops", "effect_sign")})
    target["selection_id"] = fingerprint([version, origin, pick, target])
    return _Target(snapshot, version, driver, target, shape)


def _record(tools, stage, rid):
    return tools.record(stage, rid) if type(tools) in _POCKETS else nullcontext()


def inspect_target(tools, *, inspection, output_root, origin=None, api_port=None, request_id=None):
    """Resolve an original pick on a pinned parent.

    PCB uses the complete saved API inspection. R1 and PartDesign take the retained root's
    manifest_sha256, cad_reference and a single anchor_mm. A rebuilt root
    additionally requires the complete retained binding. The host supplies
    output_root and api_port. A candidate origin must name its completed receipt.
    """
    if type(tools) not in _PRODUCERS:
        return _reject("host_unavailable")
    if request_id is not None and not _valid_id(request_id):
        return _reject("invalid_request")
    try:
        with _record(tools, "native_inspect", request_id):
            target = _resolve(tools, api_port, Path(output_root).resolve(), origin, inspection)
        return {"status": "inspected", **target.info}
    except (KeyError, ValueError, OSError, RuntimeError, TypeError, OverflowError):
        return _reject("stale_selection")


def _stage_native(tools, trial, source, mark, still_current):
    with TemporaryDirectory(dir=trial.directory) as temp:
        stage = Path(temp) / "candidate"
        with _record(tools, "edit", mark["request_id"]):
            if type(tools) in _POCKETS:
                version, _ = tools._write(stage, mark)
            else:
                version, _ = write_r1(stage, mark["after_mm"], parent=source.snapshot,
                                      mark=mark, expected_old_mm=mark["before_mm"])
        with _record(tools, "verify", mark["request_id"]):
            evidence = verify((source.snapshot, source.version), source.info, mark, (stage / "snapshot", version),
                              rect=tools if type(tools) is RectPocketTools else None)
        if not still_current():
            return _reject("stale_selection")
        stage.rename(trial.directory / "candidate")
    return {"status": "preview_only", "write_supported": False, "confirmation_required": True,
            "version": version, "parent": source.version, "driver": source.info["driver_id"], **evidence,
            "model": "model.glb", "diff": "diff/diff.json", "section": "section/section.json"}


def _compute_edit(tools, port, job, trial, *, legacy=False):
    root, origin, pick = trial.directory.parent, job.get("origin"), job["inspection"]
    try:
        with _record(tools, "native_inspect", job["request_id"]):
            source = _resolve(tools, port, root, origin, pick)
    except (KeyError, ValueError, OSError, RuntimeError, TypeError, OverflowError):
        return _reject("stale_selection")
    target = source.info
    before = target["current_mm"]
    if job.get("expected_old_mm", before) != before:
        return _reject("stale_parameter")
    ids = {key: target[key] for key in ("selection_id", "driver_id")}
    decision = ({"kind": "edit", **ids, "op": "add", "operand_mm": job["delta_x_mm"]}
                if legacy else job["decision"])
    kind = decision.get("kind")
    if kind == "ask" and set(decision) == {"kind", "missing"}:
        missing = decision["missing"]
        allowed = set(target["missing"])
        if type(tools) is PcbTools:
            allowed.update(("operand_mm", "direction"))
        if (type(missing) is list and missing and all(type(key) is str for key in missing)
                and len(set(missing)) == len(missing) and set(missing) <= allowed):
            return {**_ask(*missing), **ids}
    if kind == "reject" and set(decision) == {"kind", "reason"}:
        reason = decision["reason"]
        if type(reason) is str and re.fullmatch("[a-z][a-z0-9_]{0,63}", reason):
            return _reject(reason)
    if (kind != "edit" or set(decision) != {"kind", "selection_id", "driver_id", "op", "operand_mm"}
            or decision["op"] not in source.driver.get("ops", ("set", "add"))):
        return _reject("invalid_decision")
    if any(decision[k] != value for k, value in ids.items()):
        return _reject("stale_selection")
    n = decision["operand_mm"]
    rect = type(tools) is RectPocketTools
    if rect:
        try:
            step = units100(n)
        except ValueError:
            return _reject("invalid_operand")
        dims = tools.binding["dims100"]
        if step == 0 or dims[-1] + step > dims[2] - 100:
            return _reject("outside_driver_range")
        after = (dims[-1] + step) / 100
    else:
        if type(n) not in (int, float) or not -28 <= n <= 28 or round(n, 2) != n:
            return _reject("invalid_operand")
        after = float(n) if decision["op"] == "set" else round(before + n, 2)
    low, high = source.driver["range_mm"]
    pcb = type(tools) is PcbTools
    if not low <= after <= high or (after >= before if pcb else after <= before):
        return _reject("outside_driver_range")
    if pcb:
        size, gap = job.get("sweep_size_mm"), job.get("minimum_gap_mm")
        if ((size is not None and size != PROFILE["sweep_size_mm"])
                or (gap is not None and (type(gap) not in (int, float) or gap != PROFILE["minimum_gap_mm"]))):
            return _reject("stale_clearance_basis")
        missing = [key for key, value in (("harness_insertion_envelope_mm", size), ("minimum_gap_mm", gap))
                   if origin is None and value is None]
        if missing:
            return _ask(*missing)
    initial = before if rect else {PcbTools: 20, R1Tools: 10, PartDesignTools: 15}[type(tools)]
    edge = lineage(tools._version, source.version, initial, before, after)
    mark = {"scope": "preview_only", "source_version": source.version, "root_version": tools._version,
            "origin": origin, "inspection": pick, "decision": decision, **edge,
            "selection": {k: target[k] for k in ("feature", "reference", "anchor_mm", "normal")},
            "request_id": trial.directory.name, "job_sha256": trial.job_sha256}

    def still_current():
        return (_parent(tools, root, origin, pick)[1] == source.version
                and (not pcb or _current(port, pick)))

    if pcb:
        evidence = clearance(source.shape)
        if origin is not None and not evidence["passes"]:
            return _reject("stale_clearance_basis")
        mark.update(harness_inspection_sha256=fingerprint(pick), original_clearance=evidence,
                    intent={"kind": "translate", "axis": "X", "frame": "assembly",
                            "direction": -1, "magnitude_mm": -edge["step_mm"]})
        result = _stage_board(tools, source.snapshot, mark, source.driver, evidence, trial, still_current)
    else:
        try:
            result = _stage_native(tools, trial, source, mark, still_current)
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
            return _reject("verification_failed")
    if result["status"] == "preview_only":
        result.update(**edge, **ids, origin=origin)
    return result


def preview_edit(tools, *, job, output_root, api_port=None):
    """Admit a request_id, original inspection, optional origin and typed decision.

    kind=edit binds selection_id and driver_id to the selected parent. Its
    operand_mm is an absolute driver value for set, a signed step for add.
    PartDesign requires expected_old_mm and only admits add on the pinned root.
    No conversational text or reply ID is interpreted here.
    """
    if type(tools) not in _PRODUCERS or not tools._base.is_dir():
        return _reject("host_unavailable")
    required = {"request_id", "inspection", "decision"}
    allowed = required | {"origin", "expected_old_mm"}
    if type(tools) is PcbTools:
        allowed.update(("sweep_size_mm", "minimum_gap_mm"))
    elif type(tools) in _POCKETS:
        required.add("expected_old_mm")
        allowed = required
    if (type(job) is not dict or not required <= job.keys() <= allowed or not _valid_id(job["request_id"])
            or type(job["decision"]) is not dict or type(job["inspection"]) is not dict
            or ("origin" in job and type(job["origin"]) is not dict)
            or ("expected_old_mm" in job and type(job["expected_old_mm"]) not in (int, float))):
        return _reject("invalid_request")
    if type(tools) is RectPocketTools and not tools.matches(job["inspection"]):
        return _reject("stale_selection")
    return _once(tools, job, output_root, lambda frozen, trial: _compute_edit(tools, api_port, frozen, trial))

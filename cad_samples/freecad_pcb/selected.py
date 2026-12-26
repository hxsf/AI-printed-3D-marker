"""Internal, local trial on the producer's own PCB. No archive import or acceptance."""

from contextlib import closing
from copy import copy, deepcopy
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
from uuid import UUID

from . import PcbTools, _ask, _reject
from .archive import PROFILE, clearance, fingerprint, frozen


@dataclass(frozen=True)
class BoardShift:
    expected_old_mm: float
    delta_x_mm: float


@dataclass(frozen=True)
class PublicHarness:
    """Host-supplied public +X sweep on the fixture centreline, tied to one exact pick."""

    inspection_sha256: str
    sweep_size_mm: tuple[float, float, float]
    minimum_gap_mm: float


@dataclass(frozen=True)
class _Trial:
    directory: Path
    job_sha256: str


def lineage(root, parent, initial, before, after):
    """These are CAD identities. API preview UUIDs remain in the original saved inspection."""
    return {"root_id": root["identity"]["preview_id"], "parent_id": parent["identity"]["preview_id"],
            "before_mm": before, "step_mm": round(after - before, 2), "after_mm": after,
            "total_mm": round(after - initial, 2)}


def _stage_board(tools, parent, mark, driver, prior, trial, still_current):
    # Use a request-local view of this producer. A sibling request must never
    # observe another one's parent pointer, including during native recompute.
    source = copy(tools)
    source._base, source._version = parent, mark["source_version"]
    result = source._move(mark, driver, mark["before_mm"], prior, still_current=still_current,
                          trial_dir=trial.directory if trial else None)
    if result["status"] != "candidate":
        return result
    return {**result, "status": "preview_only", "write_supported": False, "confirmation_required": True,
            **{k: mark[k] for k in ("root_id", "parent_id", "step_mm", "total_mm")}}


def _current(port, pick):
    # The trusted host selects its API port. Never follow redirects or send the
    # movement, clearance data, model or local paths to the API.
    try:
        sid = UUID(str(pick["session_id"]))
        body = {k: pick[k] for k in ("message_id", "attachment_id", "reference", "manifest_sha256")}
        with closing(HTTPConnection("127.0.0.1", port, timeout=35)) as conn:
            conn.request("POST", f"/v1/sessions/{sid}/pcb-inspect", json.dumps(body),
                         {"Content-Type": "application/json"})
            reply = conn.getresponse()
            return reply.status == 200 and fingerprint(json.load(reply)) == fingerprint(pick)
    except (HTTPException, OSError, KeyError, ValueError, TypeError):
        return False


def preview_selected(tools: PcbTools, *, api_port: int, inspection: dict,
                     shift: BoardShift, harness: PublicHarness | None = None,
                     _trial: _Trial | None = None):
    """Revalidate the host's inspect receipt before computing and releasing a local preview."""
    if type(api_port) is not int or not 0 < api_port <= 65535 or type(shift) is not BoardShift:
        return _reject("invalid_request")
    dx = shift.delta_x_mm
    if type(dx) not in (int, float) or not -8 <= dx < 0 or round(dx, 2) != dx:
        return _reject("outside_driver_range")
    if harness is None:
        return _ask("harness_clearance_basis")
    pick = deepcopy(inspection)
    if not _current(api_port, pick):
        return _reject("stale_selection")
    if (type(harness) is not PublicHarness or harness.inspection_sha256 != fingerprint(pick)
            or harness.sweep_size_mm != tuple(PROFILE["sweep_size_mm"])
            or type(harness.minimum_gap_mm) not in (int, float)
            or harness.minimum_gap_mm != PROFILE["minimum_gap_mm"]):
        return _reject("stale_clearance_basis")

    catalog = tools.inspect()
    if catalog["status"] != "inspected":
        return catalog
    version, driver = catalog["source_version"], catalog["driver"]
    site = catalog["selections"]["Board"]
    if (pick["intent"] != "inspect" or pick["write_supported"] is not False
            or catalog["clearance"] is not None or pick["cad_identity"] != version["identity"]
            or pick["manifest_sha256"] != version["manifest_sha256"]
            or pick["cad_reference"] != site["reference"] or pick["feature"] != site["feature"]
            or pick["driver"] != {"name": driver["name"], "value_mm": driver["value_mm"],
                                  "frame": "assembly", "axis": "X", "dependents": driver["dependents"]}):
        return _reject("source_target_mismatch")
    try:
        _, _, shape = frozen(tools._base, version)
        prior = clearance(shape)
    except (ValueError, OSError, RuntimeError, KeyError):
        return _reject("verification_failed")
    if type(shift.expected_old_mm) not in (float, int) or shift.expected_old_mm != driver["value_mm"]:
        return _reject("stale_parameter")
    old = shift.expected_old_mm
    mark = {"scope": "preview_only", "source_version": version, "inspection": pick,
            **lineage(version, version, old, old, round(old + dx, 2)),
            "harness_inspection_sha256": harness.inspection_sha256, "original_clearance": prior,
            "selection": {**site, "anchor_mm": pick["anchor_mm"]},
            "intent": {"kind": "translate", "frame": "assembly", "axis": "X",
                       "direction": -1, "magnitude_mm": -dx}}
    if _trial is not None:
        mark.update(request_id=_trial.directory.name, job_sha256=_trial.job_sha256)
    return _stage_board(tools, tools._base, mark, driver, prior, _trial, lambda: _current(api_port, pick))

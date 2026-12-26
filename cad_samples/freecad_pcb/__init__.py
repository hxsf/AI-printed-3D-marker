"""Two local JSON tools for a public, single-driver FreeCAD fixture."""

from copy import deepcopy
import json
import math
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from ..generate import empty_directory
from .archive import MOVING, PROFILE, frozen, selections, write_snapshot

TRANSLATION = re.compile(
    r"(?:把整块控制板)?沿装配 *([XYZ]) *轴(正|负)方向移动(?: *([0-9]{1,2}(?:\.[0-9]{1,2})?) *mm)?[。]?"
)
OPINIONS = {"这片加料": "add", "这片去料": "remove", "这片保留": "preserve"}


def _intent(text):
    if not isinstance(text, str) or len(text) > 128:
        return None
    if text in OPINIONS:
        return {"kind": "region_feedback", "operation": OPINIONS[text]}
    match = TRANSLATION.fullmatch(text)
    if not match:
        return None
    axis, direction, amount = match.groups()
    return {"kind": "translate", "frame": "assembly", "axis": axis,
            "direction": 1 if direction == "正" else -1,
            "magnitude_mm": float(amount) if amount else None}


def _ask(*missing):
    return {"status": "awaiting_input", "missing": list(missing)}


def _reject(code):
    return {"status": "rejected", "reason": code}


class PcbTools:
    """The trusted host allocates the output and supplies any public sweep evidence.

    There is no file import, script dispatch, or acceptance/publish operation.
    Only inspect and preview take tool input. Both return JSON-compatible values.
    """

    def __init__(self, root: Path, *, with_harness=False):
        if type(with_harness) is not bool:
            raise ValueError("Select the fixed public harness or omit it")
        self._root = Path(root).resolve()
        empty_directory(self._root)
        self._base = self._root / "base" / "snapshot"
        self._version, _ = write_snapshot(self._base.parent, 20, with_harness=with_harness)

    def inspect(self, request=None):
        """Read the bound version, or normalize one of its picks plus one sentence."""
        try:
            manifest, index, shape = frozen(self._base, self._version)
            x = manifest["parameters"]["board_x_mm"]
            sites = selections(shape, index, x)
            evidence = json.loads((self._base / "provenance.json").read_text())
        except (ValueError, OSError, RuntimeError, KeyError):
            return _reject("source_changed")
        driver = {"name": "Layout.BoardX", "value_mm": x, "range_mm": [12, 28],
                  "editable_feature": "Board", "dependents": list(MOVING[1:]),
                  "fixed": ["Housing", "CableOpening"]}
        result = {"status": "inspected", "driver": driver, "clearance": evidence["clearance"]}
        if request is None:
            return {**result, "source_version": deepcopy(self._version), "selections": sites}
        if not isinstance(request, dict) or request.keys() - {"selection", "text"}:
            return _reject("invalid_request")
        pick = request.get("selection")
        if not isinstance(pick, dict) or not isinstance(pick.get("feature"), str):
            return _ask("single_target")
        ref = pick.get("reference")
        if not isinstance(ref, dict) or ref.get("preview_id") != self._version["identity"]["preview_id"]:
            return _reject("stale_version")
        site = sites.get(pick["feature"])
        if site != pick or any(type(n) not in (int, float) for n in pick["anchor_mm"]):
            return _reject("unresolved_selection")
        intent = _intent(request.get("text"))
        if not intent:
            return _ask("explicit_intent")
        result["mark"] = {"source_version": deepcopy(self._version), "selection": site,
                          "text": request["text"], "intent": intent}
        if intent["kind"] == "region_feedback":
            result["status"] = "annotation_only"
        return result

    def preview(self, request):
        """Recheck the source, pick, sentence and old value before touching a copy."""
        if not isinstance(request, dict) or request.keys() - {"mark", "expected_old_mm"}:
            return _reject("invalid_request")
        mark = request.get("mark")
        if not isinstance(mark, dict):
            return _ask("single_target")
        if mark.get("source_version") != self._version:
            return _reject("stale_version")
        checked = self.inspect({"selection": mark.get("selection"), "text": mark.get("text")})
        if "mark" not in checked:
            return checked
        if checked["mark"] != mark:
            return _reject("mark_mismatch")
        if checked["status"] == "annotation_only":
            return _reject("annotation_only")
        driver = checked["driver"]
        target = mark["selection"]["feature"]
        if target in driver["dependents"]:
            return _reject("dependent_feature")
        if target != driver["editable_feature"]:
            return _reject("fixed_feature")
        intent = checked["mark"]["intent"]
        if (type(mark["intent"]["direction"]) is not int
                or isinstance(mark["intent"]["magnitude_mm"], bool)):
            return _reject("mark_mismatch")
        if intent["axis"] != "X":
            return _reject("unsupported_axis")
        return self._move(checked["mark"], driver, request.get("expected_old_mm"), checked["clearance"])

    def _move(self, mark, driver, old, evidence, *, still_current=None, trial_dir=None):
        """Stage a validated BoardX intent. Session-bound trials must also recheck the saved pick."""
        intent = mark["intent"]
        if old is not None and (type(old) not in (float, int) or old != driver["value_mm"]):
            return _reject("stale_parameter")
        amount = intent["magnitude_mm"]
        missing = [name for name, value in (("expected_old_mm", old), ("magnitude_mm", amount),
                                            ("harness_clearance_basis", evidence))
                   if value is None]
        if missing:
            return _ask(*missing)
        if evidence["basis"] != PROFILE:
            return _reject("stale_clearance_basis")
        low, high = driver["range_mm"]
        x = round(old + intent["direction"] * amount, 2)
        if not (amount > 0 and math.isfinite(x) and low <= x <= high):
            return _reject("outside_driver_range")
        # Only the internal host supplies a private request directory. Never
        # change this producer's root or promote a trial to the next parent.
        workspace = self._root if trial_dir is None else trial_dir
        output = workspace / "candidate"
        if output.exists():
            return _reject("candidate_exists")
        try:
            with TemporaryDirectory(dir=workspace) as tmp:
                stage = Path(tmp) / "candidate"
                version, proof = write_snapshot(stage, x, parent=self._base, mark=mark,
                                                expected_old_mm=old, with_harness=True)
                frozen(self._base, self._version)
                if still_current is not None and not still_current():
                    return _reject("stale_selection")
                if not proof["clearance"]["passes"]:
                    if trial_dir is not None:
                        return {**_reject("insufficient_clearance"), "before_mm": old,
                                "after_mm": x, "clearance": proof["clearance"]}
                    return _reject("insufficient_clearance")
                stage.rename(output)
        except (ValueError, OSError, RuntimeError, KeyError, subprocess.SubprocessError):
            return _reject("verification_failed")
        return {"status": "candidate", "parent": proof["parent"], "version": version,
                "driver": driver["name"], "before_mm": old, "after_mm": x,
                "delta_mm": proof["delta_mm"], "clearance": proof["clearance"],
                "snapshot": "candidate/snapshot", "diff": "diff/diff.json",
                "model": "model.glb", "section": "section/section.json"}

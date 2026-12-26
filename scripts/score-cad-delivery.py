#!/usr/bin/env python3
"""Score a frozen public CAD delivery without running the producer."""
import argparse
import hashlib
import json
from pathlib import Path

import cadquery as cq

from tests.fixtures.fan_seat.model import make_model, section_shape
from cad_samples.multipart_fixture.model import r1_model

TOL = 1e-6


def read_snapshot(folder):
    manifest = json.loads((folder / "manifest.json").read_bytes())
    path = folder / "model.brep"
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    entry = manifest["artifacts"]["model.brep"]
    if entry != {"bytes": len(data), "sha256": digest} or digest != manifest["identity"]["geometry_sha256"]:
        raise ValueError("BREP digest or byte length does not match the frozen manifest")
    if manifest["units"]["CAD"] != "mm":
        raise ValueError("Expected CAD units in millimetres")
    shape = cq.Shape.importBrep(str(path))
    if not shape.isValid() or not shape.Solids():
        raise ValueError("Invalid or empty solid")
    return manifest, shape


def delta(before, after):
    return sum(abs(s.Volume()) for shape in (before.cut(after), after.cut(before)) for s in shape.Solids())


def by_part(shape):
    # Match geometry in the documented fixture datum, independent of solid order.
    parts = {}
    for solid in shape.Solids():
        box = solid.BoundingBox()
        name = "base" if abs(box.zmin) < TOL else "left" if box.xmax < 20 else "right"
        if name in parts:
            raise ValueError(f"Multiple solids matched {name}")
        parts[name] = solid
    if parts.keys() != {"base", "left", "right"}:
        raise ValueError("R1 requires the three public fixture solids")
    return parts


def measure_r1(before, after):
    old, new = by_part(before), by_part(after)
    baseline = by_part(r1_model(10))
    target = by_part(r1_model(11))
    if any(delta(baseline[k], old[k]) > TOL for k in old):
        raise ValueError("Baseline does not match the public R1 datum")
    changes = {k: delta(old[k], new[k]) for k in old}
    heights = [p["left"].BoundingBox().zmax for p in (old, new)]
    correct = delta(target["left"], new["left"]) <= TOL
    collateral = any(changes[k] > TOL for k in ("base", "right"))
    verdict = ("wrong_target" if changes["left"] <= TOL and collateral else
               "no_change" if not any(v > TOL for v in changes.values()) else
               "unexpected_region" if collateral else "pass" if correct else "incorrect_geometry")
    return {"verdict": verdict, "left_top_before_mm": heights[0], "left_top_after_mm": heights[1],
            "symmetric_difference_mm3": changes}


def recess_depth(shape):
    matches = []
    for edge in section_shape(shape).Edges():
        points = [v.toTuple() for v in edge.Vertices()]
        if edge.geomType() == "LINE" and len(points) == 2 and all(abs(x - 21.5) < TOL for x, _, _ in points):
            if abs(max(z for _, _, z in points) - 6) < TOL:
                matches.append(edge.Length())
    if len(matches) != 1:
        raise ValueError("Expected one native wall at the public B recess")
    return matches[0]


def measure_b(before, after):
    if delta(make_model("b-counterbore"), before) > TOL:
        raise ValueError("Baseline does not match the public B counterbore")
    depth = recess_depth(after)
    outside = delta(before, after) if abs(depth-1.8) < TOL else delta(make_model("b-counterbore", depth), after)
    verdict = ("no_change" if abs(depth-1.8) < TOL and outside <= TOL else
               "wrong_target" if abs(depth-1.8) < TOL else
               "unexpected_region" if outside > TOL else
               "pass" if abs(depth-2.6) < TOL else "incorrect_geometry")
    return {"verdict": verdict, "depth_mm": depth, "unexplained_difference_mm3": outside}


def correction(run):
    winner, session = run["winner"], run["session"]
    events = run["events"]
    old = run["stale_attempts"]
    winning = [e for e in events if e["attempt_id"] == winner["id"]]
    previews = [e for e in winning if e["kind"] == "preview"]
    persisted_previews = [e for e in events if e["kind"] == "preview"]
    fences = run["stale_writes"]
    expected_revision = winner["input_revision"]
    valid = (
        session["current_attempt_id"] == winner["id"] and session["input_revision"] == expected_revision
        and session["current_preview_id"] == run["preview"] and winner["state"] == "completed"
        and len(previews) == 1 and previews[0]["preview_id"] == run["preview"]
        and previews[0] == persisted_previews[-1]
        and all(e["session_id"] == session["id"] for e in events)
        and any(e["kind"] == "attempt_finished" and e["payload"].get("outcome") == "completed"
                for e in winning)
        and bool(old) and all(a["state"] == "superseded" and a["input_revision"] < expected_revision for a in old)
        and set(fences) == {"preview", "reply", "section"}
        and all(v == {"status": 409, "code": "stale_attempt"} for v in fences.values())
    )
    milestones = {}
    for key, kind, stage in [("receipt", "attempt_corrected", None), ("first_tool_progress", "progress", "source_tool"),
                             ("cad_worker_start", "progress", "cad_build"),
                             ("candidate_complete", "attempt_finished", None)]:
        event = next((e for e in winning if e["kind"] == kind and
                      (stage is None or e["payload"].get("stage") == stage)), None)
        milestones[key] = event["id"] if event else None
    return {"passed": valid and all(v is not None for v in milestones.values()),
            "winning_revision": expected_revision, "event_ids": milestones, "late_writes": fences}


def run_metrics(run):
    run = run or {}
    default = "no_model_uncounted" if run.get("execution") in {"local_replay", "public_fixture"} else "not_recorded"
    return {"timing": run.get("observed_seconds") or {"status": "unavailable"},
            "tokens": run.get("tokens", {"status": default})}


def score(case, before_dir, after_dir, run=None):
    if after_dir is None:
        return {"case": case, "verdict": "no_delivery", **run_metrics(run)}
    if case == "b-correction" and run is None:
        raise ValueError("B correction requires the run record")
    bm, before = read_snapshot(before_dir)
    am, after = read_snapshot(after_dir)
    if (am["base_preview_id"] != bm["identity"]["preview_id"]
            or am["identity"]["model_uid"] != bm["identity"]["model_uid"]):
        raise ValueError("Candidate is not bound to the supplied base")
    result = measure_r1(before, after) if case == "r1" else measure_b(before, after)
    result["case"] = case
    result["cad_preview_id"] = am["identity"]["preview_id"]
    result.update(run_metrics(run))
    if case == "b-correction":
        if run["cad_identity"] != am["identity"] or run["manifest_sha256"] != hashlib.sha256(
                (after_dir / "manifest.json").read_bytes()).hexdigest():
            raise ValueError("Run winner does not bind to the archived candidate")
        result["correction"] = correction(run)
        if result["verdict"] == "pass" and not result["correction"]["passed"]:
            result["verdict"] = "correction_failed"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=["r1", "b-correction"])
    parser.add_argument("--before", type=Path, required=True)
    parser.add_argument("--after", type=Path)
    parser.add_argument("--run", type=Path)
    args = parser.parse_args()
    try:
        run = json.loads(args.run.read_bytes()) if args.run else None
        result = score(args.case, args.before, args.after, run)
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(json.dumps({"verdict": "invalid_evidence", "error": str(error)}))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["verdict"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())

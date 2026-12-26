"""Two controlled typed decisions, real FCStd documents and an independent R1 score."""

from hashlib import sha256
import json
import os
from pathlib import Path
from shutil import copytree, ignore_patterns
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from pcb_inspect_http import ROOT, PcbTools, frozen, rearchive, run, saved_face, seed
from freecad_pcb import expected_parts, files, read

from cad_samples.freecad_pcb.archive import native
from cad_samples.freecad_pcb.host import read_trial_artifact, run_trial
from cad_samples.selected_drivers import R1Tools, inspect_target, preview_edit
from cad_samples.snapshot import load_snapshot


def edit(target, operand, op="add"):
    return {"kind": "edit", "selection_id": target["selection_id"], "driver_id": target["driver_id"],
            "op": op, "operand_mm": operand}


def request(pick, decision, **extras):
    return {"request_id": str(uuid4()), "inspection": pick, "decision": decision, **extras}


def replay(call, job, answer):
    # Not even a new BREP projection, API query or FreeCAD worker on replay.
    with (patch("cad_samples.freecad_pcb.archive.native") as build,
          patch("cad_samples.freecad_pcb.archive.load_snapshot") as load,
          patch("cad_samples.selected_drivers._resolve") as resolve,
          patch("cad_samples.freecad_pcb.host.preview_selected") as preview):
        assert call(dict(reversed(job.items()))) == answer
        for operation in (build, load, resolve, preview):
            operation.assert_not_called()


def check_files(output, result):
    folder = output / result["snapshot"]
    assert result["status"] == "preview_only" and result["confirmation_required"] and not result["write_supported"]
    for name in ("model.glb", "model.stl", "model.brep", "geometry-index.json", "diff/diff.json", "provenance.json"):
        data = read_trial_artifact(output, request_id=result["request_id"], name=name)
        assert data == (folder / name).read_bytes()
        assert sha256(data).hexdigest() == result["artifacts"][name]["sha256"]
    assert read(folder / "manifest.json")["base_preview_id"] == result["parent_id"]
    assert read(folder / "diff/diff.json")["before"] == result["parent"]["identity"]
    return folder


# A separate FreeCAD process reopens both real deliverables and constructs a
# deliberately wrong right-only change in memory without saving either parent.
REOPEN = """
from pathlib import Path
import sys
sys.path.insert(0, '/usr/lib/freecad/lib')
import FreeCAD as App, Part
for path, height in zip(map(Path, sys.argv[1:]), (10, 11), strict=True):
    doc = App.openDocument(str(path / 'model.FCStd'))
    doc.recompute()
    assert doc.Left.Height.Value == height and doc.Left.Shape.BoundBox.ZMax == height + 3
    assert doc.Right.Height.Value == 8 and doc.BasePlate.Height.Value == 3
    solids = Part.read(str(path / 'model.brep')).Solids
    for obj, solid in zip((doc.BasePlate, doc.Left, doc.Right), solids, strict=True):
        assert obj.Shape.cut(solid).Volume < 1e-7 and solid.cut(obj.Shape).Volume < 1e-7
    if height == 10:
        doc.Right.Height = 9
        doc.recompute()
        Part.Compound([doc.BasePlate.Shape, doc.Left.Shape, doc.Right.Shape]).exportBrep('wrong/model.brep')
    App.closeDocument(doc.Name)
"""


def score_r1(root, before, after):
    wrong = root / "wrong"
    wrong.mkdir()
    env = {"HOME": str(root), "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT),
           "TMPDIR": str(root), "OPENBLAS_NUM_THREADS": "1"}
    subprocess.run(["/usr/bin/python3", "-I", "-c", REOPEN, before, after], cwd=root, env=env,
                   timeout=35, check=True, capture_output=True)
    data = (wrong / "model.brep").read_bytes()
    digest = sha256(data).hexdigest()
    base = read(before / "manifest.json")["identity"]
    (wrong / "manifest.json").write_text(json.dumps({
        "identity": {"preview_id": "wrong", "model_uid": base["model_uid"], "geometry_sha256": digest},
        "base_preview_id": base["preview_id"], "units": {"CAD": "mm"},
        "artifacts": {"model.brep": {"bytes": len(data), "sha256": digest}}}))
    record = root / "run.json"
    record.write_text(json.dumps({"execution": "public_fixture"}))
    for candidate, verdict, code in ((after, "pass", 0), (wrong, "wrong_target", 1)):
        proc = subprocess.run([sys.executable, "-B", ROOT / "scripts/score-cad-delivery.py", "r1",
                               "--before", before, "--after", candidate, "--run", record],
                              text=True, env=env, capture_output=True, timeout=60)
        assert proc.returncode == code, (proc.stdout, proc.stderr)
        result = json.loads(proc.stdout)
        assert result["verdict"] == verdict, result
        if code == 0:
            assert (result["left_top_before_mm"], result["left_top_after_mm"]) == (13, 14)
            delta = result["symmetric_difference_mm3"]
            assert delta["base"] == delta["right"] == 0 and abs(delta["left"] - 64) < 1e-7
        print(json.dumps(result), flush=True)


def verify_r1():
    with TemporaryDirectory() as tmp:
        root, output = Path(tmp), Path(tmp) / "trials"
        tools = R1Tools(root / "producer")
        before = root / "producer/base/snapshot"
        original = files(before.parent)
        catalog = tools.inspect()
        pick = {"manifest_sha256": catalog["source_version"]["manifest_sha256"],
                "cad_reference": catalog["reference"], "anchor_mm": [8.5, 11, 13.01]}
        target = inspect_target(tools, inspection=pick, output_root=output)
        assert target["anchor_mm"] == [8.5, 11, 13] and target["normal"] == [0, 0, 1]
        assert target["feature"] == "left" and target["driver_id"] == "Left.Height"
        assert target["current_mm"] == 10 and target["axis"] == "Z" and target["fixed"] == ["base", "right"]
        assert target["missing"] == ["operand_mm"]

        def call(job):
            return preview_edit(tools, job=job, output_root=output)

        _, index, shape = load_snapshot(before)
        right = next(row["reference"] for row, face in zip(index["faces"], shape.Faces(), strict=True)
                     if row["reference"]["part_id"] == "right" and face.Center().z == 11)
        with patch("cad_samples.freecad_pcb.archive.native", wraps=native) as builds:
            for ref in (right, catalog["reference"]):
                bad = {**pick, "cad_reference": ref, "anchor_mm": [30, 12, 11]}
                assert inspect_target(tools, inspection=bad, output_root=output)["status"] == "rejected"
            query = request(pick, {"kind": "ask", "missing": ["operand_mm"]})
            question = call(query)
            assert question["status"] == "awaiting_input" and question["missing"] == ["operand_mm"]
            assert question["selection_id"] == target["selection_id"]
            replay(call, query, question)
            for invalid in ({"kind": "reject", "reason": "wrong_target"}, {"kind": "ask", "missing": ["direction"]},
                            "加高 1 mm", edit(target, True),
                            edit(target, "1 mm"), edit(target, float("nan")), edit(target, 1, "exec"),
                            {**edit(target, 1), "driver_id": "Right.Height"},
                            {**edit(target, 1), "text": "加高 1 mm"}):
                assert call(request(pick, invalid))["status"] == "rejected"
            assert not list(output.glob("*/candidate"))
            builds.assert_not_called()
            job = request(pick, edit(target, 1), expected_old_mm=10)
            answer = call(job)
            assert builds.call_count == 1
            replay(call, job, answer)
            assert call({**job, "decision": edit(target, .5)})["reason"] == "submission_conflict"
            assert builds.call_count == 1
        after = check_files(output, answer)
        assert answer["parent"] == catalog["source_version"] and answer["left_top_mm"] == 14
        assert (answer["before_mm"], answer["after_mm"]) == (10, 11)
        assert abs(answer["added_mm3"] - 64) < 1e-7
        origin = {"kind": "candidate", "request_id": job["request_id"], "candidate_id": answer["candidate_id"],
                  "manifest_sha256": answer["version"]["manifest_sha256"]}
        updated = inspect_target(tools, inspection=pick, output_root=output, origin=origin)
        assert updated["anchor_mm"] == [8.5, 11, 14] and updated["current_mm"] == 11
        assert updated["selection_id"] != target["selection_id"]
        score_r1(root, before, after)
        # A distinct, non-reference increment cannot be answered by the sample v2.
        partial = call(request(pick, edit(target, .5)))
        assert partial["left_top_mm"] == 13.5 and abs(partial["added_mm3"] - 32) < 1e-7
        assert files(before.parent) == original


def verify_pcb(client):
    with TemporaryDirectory() as tmp:
        root, output = Path(tmp) / "producer", Path(tmp) / "trials"
        tools = PcbTools(root)
        original = files(root)
        catalog = tools.inspect()
        prepared = seed.prepare(root / "base/snapshot", root / "base/source")
        sid, preview = seed.archive(client.url, prepared)
        route, _, _, click, save = saved_face(client, sid, preview, catalog["selections"]["Board"])
        pick = client.request("POST", route, save(click))
        port = urlsplit(client.url).port
        before = frozen(client)

        def call(job):
            return run_trial(tools, api_port=port, output_root=output, job=job)

        def inspect(origin=None):
            return inspect_target(tools, api_port=port, output_root=output, inspection=pick, origin=origin)

        basis = {"sweep_size_mm": [18, 6, 6], "minimum_gap_mm": 1}
        first = {"request_id": str(uuid4()), "inspection": pick,
                 "expected_old_mm": 20, "delta_x_mm": -4, **basis}
        previous = call(first)
        checked = check_files(output, previous)
        retained = files(checked.parent)
        parent = {"kind": "candidate", "request_id": first["request_id"],
                  "candidate_id": previous["candidate_id"], "manifest_sha256": previous["version"]["manifest_sha256"]}
        root_target = inspect()
        assert root_target["current_mm"] == 20 and root_target["anchor_mm"] == [19, 11, 12.6]
        assert root_target["missing"] == pick["missing_measurements"]
        # Create a newer sibling first. Explicit origin must still select the older X16.
        absolute = request(pick, edit(root_target, 15, "set"), expected_old_mm=20, **basis)
        sibling = call(absolute)
        source = inspect(parent)
        assert source["current_mm"] == 16 and source["anchor_mm"] == [15, 11, 12.6]
        assert source["missing"] == []
        assert source["selection_id"] != root_target["selection_id"]
        assert source["reference"]["preview_id"] == parent["candidate_id"]
        assert source["reference"]["element_id"] == root_target["reference"]["element_id"]
        assert source["axis"] == "X" and source["normal"] == [0, 0, 1]
        assert source["driver_id"] == "Layout.BoardX"
        assert source["dependents"] == ["KnobHole", "Recess", "Stop"]
        relative = {**first, "request_id": str(uuid4()), "origin": parent,
                    "expected_old_mm": 16, "delta_x_mm": -1}
        child = call(relative)
        for answer, direct, step in ((sibling, catalog["source_version"], -5), (child, previous["version"], -1)):
            snapshot = check_files(output, answer)
            assert answer["parent"] == direct and answer["parent_id"] == direct["identity"]["preview_id"]
            assert answer["root_id"] == root_target["root_id"] and answer["total_mm"] == -5
            assert answer["step_mm"] == step and answer["before_mm"] == 15 - step and answer["after_mm"] == 15
            assert answer["clearance"]["gap_mm"] == 3 and answer["clearance"]["overlap_mm3"] == 0
            assert answer["delta_mm"] == {key: [step if key not in ["Housing", "CableOpening"] else 0, 0, 0]
                                          for key in ("Board", "KnobHole", "Recess", "Stop", "Housing", "CableOpening")}
            proof = read(snapshot / "provenance.json")
            assert proof["parent"] == direct and proof["mark"]["source_version"] == direct
            target = source if step == -1 else root_target
            assert proof["mark"]["selection"]["reference"] == target["reference"]
            assert proof["mark"]["selection"]["anchor_mm"] == target["anchor_mm"]
            assert proof["mark"]["decision"]["selection_id"] == target["selection_id"]
            _, _, shape = load_snapshot(snapshot)
            for actual, expected in zip(shape.Solids(), expected_parts(15), strict=True):
                assert actual.cut(expected).Volume() < 1e-7 and expected.cut(actual).Volume() < 1e-7
        assert child["candidate_id"] != sibling["candidate_id"] and child["parent_id"] != sibling["parent_id"]
        same_brep = child["version"]["identity"]["geometry_sha256"] == sibling["version"]["identity"]["geometry_sha256"]
        assert same_brep
        replay(call, absolute, sibling)
        replay(call, relative, child)
        replay(call, first, previous)
        assert call({**relative, "origin": {**parent, "manifest_sha256": "0" * 64}})["reason"] == "submission_conflict"

        with patch("cad_samples.freecad_pcb.archive.native", wraps=native) as build:
            with patch("cad_samples.selected_drivers.clearance") as sweep:
                ask = request(pick, {"kind": "ask", "missing": ["direction"]}, origin=parent)
                assert call(ask)["missing"] == ["direction"]
                sweep.assert_not_called()
            assert call(request(pick, edit(source, -6), origin=parent))["reason"] == "outside_driver_range"
            assert call(request(pick, edit(root_target, -1), origin=parent))["reason"] == "stale_selection"
            assert call(request(pick, edit(source, -1), origin=parent, expected_old_mm=20))["reason"] == "stale_parameter"
            assert call(request(pick, edit(source, -1), reply_to=parent["request_id"]))["reason"] == "invalid_request"
            for field, val in (("manifest_sha256", "0" * 64), ("candidate_id", sibling["candidate_id"]),
                               ("request_id", str(uuid4()))):
                assert inspect({**parent, field: val})["status"] == "rejected"
            for name in ("model.FCStd", "model.brep", "manifest.json", "geometry-index.json"):
                damaged = Path(tmp) / ("missing-" + name)
                copytree(output, damaged, ignore=ignore_patterns(name))
                bad = {**relative, "request_id": str(uuid4())}
                result = run_trial(tools, api_port=port, output_root=damaged, job=bad)
                assert result["status"] == "rejected" and not (damaged / bad["request_id"] / "candidate").exists()
            assert files(root) == original and files(checked.parent) == retained and frozen(client) == before
            rearchive(client, sid, preview, prepared)
            assert call({**relative, "request_id": str(uuid4())})["reason"] == "stale_selection"
            build.assert_not_called()
        assert len(list(output.glob("*/candidate"))) == 3
        print(json.dumps({"status": "passed", "x16_relative": [16, -1, 15], "x20_absolute": [20, -5, 15],
                          "both_total_mm": -5, "same_brep": same_brep, "distinct_parents": True,
                          "geometry_sha256": child["version"]["identity"]["geometry_sha256"],
                          "gap_mm": 3, "new_computations_on_replay": 0}), flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--r1-only"]:
        verify_r1()
    else:
        def verify(client):
            verify_r1()
            verify_pcb(client)

        run(verify, __doc__)

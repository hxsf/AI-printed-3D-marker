#!/usr/bin/env python3
"""Exercise two real CAD Agent sessions, stale writes, and checkpoint recovery."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys

import cadquery as cq

import http_contract


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    client = http_contract.HttpContract(methodName="runTest")
    try:
        client.setUp()
        verify(client, args.python)
    finally:
        client.doCleanups()


def verify(client, python):
    def seed():
        session = client.session()
        a = client.fake(client.start(session, 0))
        b = client.fake(client.start(session, 1, a["id"]), variant="v2")
        native = json.loads(client.request(
            "GET", f"/v1/previews/{b['id']}/artifacts/references/face.json", raw=True))
        annotation = client.annotate(b, {"preview_id": b["id"], "kind": "face",
                                       "entity_id": f"{native['part_id']}/{native['element_id']}"})
        return session["id"], a, b, annotation

    def start(sid, base, annotation, depth):
        current = client.request("GET", f"/v1/sessions/{sid}")
        goal = {"command": "set_recess_depth", "annotation_id": annotation["id"], "depth_mm": depth}
        return client.request("POST", f"/v1/sessions/{sid}/attempts", {
            "expected_input_revision": current["input_revision"],
            "base_preview_id": base["id"], "goal": json.dumps(goal),
        }, expected=201)

    def agent(attempt, pause=None):
        command = [str(http_contract.BIN_DIR / "cad-agent"), "--api", client.url,
                   "--attempt", attempt["id"], "--python", python]
        if pause is not None:
            command += ["--pause-after", pause]
        process = subprocess.Popen(command, cwd=http_contract.ROOT, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        client.processes.append(process)
        if pause is not None:
            assert http_contract.read_line(process, timeout=120) == f"READY {pause}"
        return process

    def receipt(process, *, release=False, status=201):
        stdout, stderr = process.communicate(input="\n" if release else None, timeout=120)
        assert process.returncode == (0 if status == 201 else 2), (stdout, stderr)
        result = json.loads(stdout)
        assert result["status"] == status, result
        return result

    def attempt_path(attempt):
        return f"/v1/attempts/{attempt['id']}"

    def files(preview):
        contents = {}
        for artifact in preview["snapshot"]["artifacts"]:
            data = client.request("GET", artifact["download_url"], raw=True)
            assert hashlib.sha256(data).hexdigest() == artifact["sha256"]
            assert len(data) == artifact["byte_length"]
            contents[artifact["name"]] = data
        return contents

    def state(sid):
        path = f"/v1/sessions/{sid}"
        return [client.request("GET", path + suffix) for suffix in ("", "/previews", "/events")]

    def write_tree(path, mapping):
        for name, content in mapping.items():
            destination = path / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)

    sid, seed_a, base, annotation = seed()
    other_sid, _, other_base, other_annotation = seed()
    original_a = files(seed_a)
    original_b = files(base)

    # Old Agent builds genuine files and waits before the upload. B wins first.
    old = start(sid, base, annotation, 2.1)
    client.reject("POST", attempt_path(old) + "/resume",
                  {"input_revision": old["input_revision"]}, "no_checkpoint")
    old_process = agent(old, "built")
    old_output = Path(old["workspace_path"]) / "candidate/b-counterbore"
    old_manifest = json.loads((old_output / "manifest.json").read_bytes())
    assert old_manifest["parameters"]["edited_recess_depth_mm"] == 2.1
    old_bytes = {name: (old_output / name).read_bytes() for name in ("model.glb", "model.stl")}
    old_checkpoint = client.request("GET", attempt_path(old))["checkpoint"]
    assert old_checkpoint["base_preview_id"] == base["id"] and old_checkpoint["annotation_id"] == annotation["id"]
    winner = start(sid, base, annotation, 2.4)
    result = receipt(agent(winner))
    preview = result["body"]
    frozen = files(preview)
    assert result["plan_source"] == "annotation" and preview["base_preview_id"] == base["id"]
    assert preview["cad_identity"]["preview_id"] != old_manifest["identity"]["preview_id"]
    assert all(data != frozen[name] for name, data in old_bytes.items())
    won_state = state(sid)
    assert won_state[0]["state"] == "idle" and won_state[0]["current_preview_id"] == preview["id"]
    assert [event["kind"] for event in won_state[2][-2:]] == ["preview", "attempt_finished"]

    client.reject("POST", attempt_path(old) + "/checkpoint",
                  {"input_revision": old["input_revision"], "checkpoint": {**old_checkpoint, "late": True}},
                  "stale_attempt")
    late = receipt(old_process, release=True, status=409)
    assert late["body"]["error"]["code"] == "stale_attempt"
    assert client.request("GET", attempt_path(old))["checkpoint"] == old_checkpoint
    client.reject("POST", attempt_path(winner) + "/resume",
                  {"input_revision": winner["input_revision"]}, "stale_attempt")
    for name in old_bytes:
        (Path(winner["workspace_path"]) / "candidate/b-counterbore" / name).write_bytes(b"changed workspace")
    assert state(sid) == won_state and files(seed_a) == original_a and files(base) == original_b
    assert files(preview) == frozen

    # Read the frozen source and models through HTTP. Reopen the actual BREP and
    # independently check both Boolean directions and the location of the difference.
    scratch = Path(client.temp.name)
    base_tree = scratch / "downloaded-base"
    write_tree(base_tree, {name: data for name, data in original_b.items() if not name.startswith("source/")})
    before = cq.Shape.importBrep(str(base_tree / "model.brep"))
    candidate_brep = scratch / "candidate-download.brep"
    candidate_brep.write_bytes(frozen["model.brep"])
    after = cq.Shape.importBrep(str(candidate_brep))
    removed = before.cut(after)
    expected_volume = math.pi * (3.5 ** 2 - 1.7 ** 2) * 0.6
    assert math.isclose(removed.Volume(), expected_volume, abs_tol=1e-6)
    assert after.cut(before).Volume() < 1e-7
    bbox = removed.BoundingBox()
    bounds = [[bbox.xmin, bbox.ymin, bbox.zmin], [bbox.xmax, bbox.ymax, bbox.zmax]]
    for observed, expected in zip(bounds, ([14.5, 14.5, 3.6], [21.5, 21.5, 4.2])):
        assert math.dist(observed, expected) < 1e-6
    delta = json.loads(frozen["diff/diff.json"])
    assert delta["before"] == base["cad_identity"] and delta["after"] == preview["cad_identity"]
    assert delta["changes"][0]["regions"]["added"] is None and "diff/removed/model.glb" in frozen
    assert b"EDITED_RECESS_DEPTH_MM = 2.4" in frozen["source/model.py"]
    assert frozen["source/model.py"].decode() == preview["source_python"]
    assert preview["parameters"]["edited_recess_depth_mm"] == 2.4

    replay_package = scratch / "replay-runtime" / "cad_samples"
    write_tree(replay_package, {name.removeprefix("source/"): content
                                for name, content in frozen.items() if name.startswith("source/")})
    replay = scratch / "replayed-candidate"
    replay_result = subprocess.run(
        [python, "-E", "-s", "-B", "-m", "cad_samples", "build-candidate",
         "--base", str(base_tree), "--output", str(replay)],
        cwd=replay_package.parent, capture_output=True, text=True, timeout=120,
    )
    assert replay_result.returncode == 0, replay_result.stderr
    for name, data in frozen.items():
        output = replay if name.startswith("source/") else replay / "b-counterbore"
        assert (output / name).read_bytes() == data, name

    # Kill a real Agent after it builds, with only its plan committed. An Agent
    # already running in another session then builds and publishes during the gap.
    crashed = start(sid, base, annotation, 2.8)
    crashed_process = agent(crashed, "built")
    checkpoint = client.request("GET", attempt_path(crashed))["checkpoint"]
    assert checkpoint["annotation_id"] == annotation["id"] and checkpoint["depth_mm"] == 2.8
    pending_manifest = (Path(crashed["workspace_path"]) / "candidate/b-counterbore/manifest.json").read_bytes()
    other = start(other_sid, other_base, other_annotation, 2.2)
    other_process = agent(other, "planned")
    assert crashed_process.pid != other_process.pid
    directories = {Path(attempt["workspace_path"]) for attempt in (old, winner, crashed, other)}
    assert len(directories) == 4
    assert Path(crashed["workspace_path"]).parent != Path(other["workspace_path"]).parent
    crashed_process.kill()
    assert crashed_process.wait(timeout=15) != 0 and other_process.poll() is None
    shutil.rmtree(crashed["workspace_path"])
    other_result = receipt(other_process, release=True)["body"]
    assert state(other_sid)[0]["current_preview_id"] == other_result["id"]

    successor = client.request("POST", attempt_path(crashed) + "/resume",
                               {"input_revision": crashed["input_revision"]}, expected=201)
    assert successor["id"] != crashed["id"] and Path(successor["workspace_path"]) not in directories
    assert successor["checkpoint"] == checkpoint and successor["goal"] == crashed["goal"]
    assert successor["input_revision"] == crashed["input_revision"] + 1
    assert state(sid)[0]["current_preview_id"] == preview["id"]
    client.reject("POST", attempt_path(crashed) + "/resume",
                  {"input_revision": crashed["input_revision"]}, "stale_attempt")
    replacement = receipt(agent(successor))
    assert replacement["plan_source"] == "api_checkpoint"
    recovered = replacement["body"]
    assert recovered["attempt_id"] == successor["id"] and recovered["parameters"]["edited_recess_depth_mm"] == 2.8
    assert recovered["snapshot"]["manifest_sha256"] == hashlib.sha256(pending_manifest).hexdigest()
    recovered_state = state(sid)
    assert recovered_state[0]["current_preview_id"] == recovered["id"]
    assert recovered_state[0]["state"] == "idle" and recovered_state[0]["checkpoint"] == checkpoint
    successor_events = [event for event in recovered_state[2] if event["attempt_id"] == successor["id"]]
    assert [event["kind"] for event in successor_events] == ["attempt_resumed", "preview", "attempt_finished"]
    assert successor_events[0]["payload"]["previous_attempt_id"] == crashed["id"]

    # The same annotation ID cannot be silently used with a different CAD version.
    wrong = start(sid, seed_a, annotation, 2.4)
    wrong_process = agent(wrong)
    _, stderr = wrong_process.communicate(timeout=30)
    assert wrong_process.returncode == 1 and "Annotation does not belong to the base preview" in stderr
    assert state(sid)[0]["current_preview_id"] == recovered["id"]
    assert files(preview) == frozen

    client.stop(client.api)
    client.start_api()
    assert client.request("GET", attempt_path(successor))["checkpoint"] == checkpoint
    assert state(sid)[0]["current_preview_id"] == recovered["id"]
    assert state(other_sid)[0]["current_preview_id"] == other_result["id"]
    assert files(base) == original_b and files(preview) == frozen
    print(json.dumps({
        "status": "passed", "cadquery": cq.__version__, "hole_centre_mm": [18, 18],
        "depth_mm": [1.8, 2.4], "removed_volume_mm3": removed.Volume(), "bounds_mm": bounds,
        "archive_source_replay": "all candidate files equal",
        "late_checkpoint": 409, "late_real_upload": late["status"],
        "late_archive_unchanged": True, "version_mismatch_rejected": True,
        "process_killed_after_build_before_publish": True,
        "independent_agent_built_and_completed_during_downtime": True,
        "replacement_plan_source": replacement["plan_source"], "replacement_depth_mm": 2.8,
        "recovered_manifest_matches_discarded_build": True,
        "recovered_checkpoint_after_api_restart": True,
    }))


if __name__ == "__main__":
    main()

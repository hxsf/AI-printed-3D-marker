#!/usr/bin/env python3
"""Dedicated cloud acceptance for direct parameters, CAD fences and immutable print records."""
import argparse
from base64 import b64encode
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys

import http_contract
from m4_queue_http import QUEUE, QueueHTTP, sha
from managed_agent_http import ManagedContract, wait_for


PARAMETER = "recess_depth_mm"


class ParametersHTTP(QueueHTTP, ManagedContract):
    request_timeout = 75


def attempt_path(attempt):
    return f"/v1/attempts/{attempt['id']}"


def preview_path(preview):
    return f"/v1/previews/{preview['id']}"


def parameter(value):
    return {"parameter_id": PARAMETER, "value": value}


def archived_assets(client, preview):
    return {row["name"]: client.request("GET", row["download_url"], raw=True)
            for row in preview["snapshot"]["artifacts"]}


def snapshot_payload(candidate, revision):
    manifest = (candidate / "manifest.json").read_bytes()
    inv = candidate.parent / "source"
    inventory = json.loads((inv / "inventory.json").read_bytes())

    def encoded(path):
        return b64encode(path.read_bytes()).decode()

    return {
        "complete": True, "input_revision": revision, "snapshot": {
            "manifest_base64": b64encode(manifest).decode(),
            "artifacts": {name: encoded(candidate / name) for name in json.loads(manifest)["artifacts"]},
            "source_files": {name: encoded(inv / name) for name in [*inventory, "inventory.json"]},
        },
    }


def wall_depth(client, preview, request_id, revision, expected):
    response = client.request("POST", preview_path(preview) + "/cad-review", {
        "operation": "section", "section_id": request_id, "revision": revision,
        "origin_mm": [0, 18, 0], "normal": [0, -1, 0],
    })
    assert response["preview_id"] == preview["id"]
    assert response["cad_identity"] == preview["cad_identity"]
    result = response["result"]
    assert result["revision"] == revision and result["section_id"] == request_id
    assert result["status"] == "intersected"
    wall, = (edge for edge in result["edges"] if edge["geometry_type"] == "LINE"
             and all(math.isclose(pt[0], 21.5, abs_tol=1e-7) and math.isclose(pt[1], 18, abs_tol=1e-7)
                     for pt in (edge["start_mm"], edge["end_mm"])))
    assert math.isclose(wall["length_mm"], expected, abs_tol=1e-7)
    return {"length_mm": wall["length_mm"], "start_mm": wall["start_mm"], "end_mm": wall["end_mm"],
            "section_brep_sha256": result["brep"]["sha256"], "section_revision": result["revision"]}


def check(client, args, docker, owned):
    session = client.session()
    sid = session["id"]
    sid_path = f"/v1/sessions/{sid}"
    edit_path = sid_path + "/parameter-edits"
    a_attempt = client.start(session, 0)
    a = client.fake(a_attempt, "v1")
    b_attempt = client.start(session, 1, a["id"])
    b = client.fake(b_attempt, "v2")
    client.request("POST", attempt_path(b_attempt) + "/finish", {
        "input_revision": b_attempt["input_revision"], "outcome": "completed",
    })
    assert client.request("GET", preview_path(b) + "/annotations") == []

    def declared(preview):
        return client.request("GET", preview_path(preview) + "/editable-parameters")

    assert declared(a) == {"preview_id": a["id"], "profile": None, "parameters": [], "manual_rebuild_available": False}
    expected = {"id": PARAMETER, "type": "number", "unit": "mm", "minimum": 0.1, "maximum": 5.9, "step": 0.01}
    original_declaration = declared(b)
    assert original_declaration == {
        "preview_id": b["id"], "profile": "fan-seat-b-counterbore/v1",
        "parameters": [{**expected, "value": 1.8}], "manual_rebuild_available": True,
    }
    baseline_files = archived_assets(client, b)
    baseline_section = wall_depth(client, b, "review-cut", 0, 1.8)
    approval = client.approve(b)
    slice_path = client.submit(approval)
    slice_ready = client.settle(slice_path)
    sliced_files = client.check_archive(slice_path, slice_ready, b, approval)
    sliced_files["receipt.json"] = client.raw_artifact(slice_path, "receipt.json")
    selection = client.current_selection(slice_path, slice_ready)
    queued = client.request("POST", QUEUE, selection, expected=201)
    client.check_binding(queued, b, approval, slice_ready, selection)
    frozen_slice = client.request("GET", slice_path)

    def start_input(base, value):
        return {"expected_input_revision": client.request("GET", sid_path)["input_revision"],
                "base_preview_id": base["id"], "parameter": parameter(value)}

    def edit(value, base=b):
        return client.request("POST", edit_path, start_input(base, value), expected=201)

    def container(attempt):
        name = f"marker-agent-{attempt['id']}"
        owned.add(name)
        return name

    def wait_for_kernel(attempt):
        name = container(attempt)
        workspace = Path(attempt["workspace_path"])
        wait_for("real CAD child reaches STEP export", lambda: (workspace / "cad-gate.json").is_file())
        gate = json.loads((workspace / "cad-gate.json").read_bytes())
        assert gate["phase"] == "step_exported"
        assert (workspace / "candidate/b-counterbore/model.brep").stat().st_size > 0
        info = json.loads(docker("inspect", name).stdout)[0]
        assert info["State"]["Running"] and info["HostConfig"]["NetworkMode"] == "none"

    before_invalid = client.request("GET", sid_path)
    original_events = client.request("GET", sid_path + "/events")
    for value in (0, 6, 2.401):
        client.reject("POST", edit_path, start_input(b, value), "invalid_parameter", 422)
    client.reject("POST", edit_path, start_input(b, 1.8), "parameter_unchanged", 422)
    client.reject("POST", edit_path, {**start_input(b, 2.4),
                  "parameter": {"parameter_id": "thickness", "value": 2.4}}, "invalid_parameter", 422)
    client.reject("POST", edit_path, {**start_input(b, 2.4),
                  "parameter": parameter("2 + 0.4")}, "bad_input", 422)
    client.reject("POST", edit_path, {**start_input(b, 2.4), "script": "print('unsafe')"}, "bad_input", 422)
    client.reject("POST", edit_path, start_input(a, 2.4), "parameters_unsupported", 422)
    assert client.request("GET", sid_path) == before_invalid
    assert client.request("GET", sid_path + "/events") == original_events

    old = edit(2.1)
    wait_for_kernel(old)
    assert client.request("GET", sid_path)["current_preview_id"] == b["id"]
    planned = client.request("GET", attempt_path(old))
    assert planned["checkpoint"] == {"schema": "manual-fan-seat-recess-depth/v1", "base_preview_id": b["id"], "depth_mm": 2.1}
    assert client.request("GET", preview_path(b) + "/annotations") == []
    annotation = client.annotate(b)
    history = client.request("GET", preview_path(b) + "/annotations")
    assert [item["id"] for item in history] == [annotation["id"]]

    # Independently rebuild the saved plan and hold its authentic 2.1 mm upload.
    # The managed process remains in its real CAD child so correction kills it through the normal entry point.
    held_dir = Path(client.temp.name) / "real-2.1-held"
    held_dir.mkdir()
    held = subprocess.Popen([
        str(args.bin_dir / "cad-agent"), "--api", client.url, "--attempt", old["id"],
        "--workspace", str(held_dir), "--python", sys.executable, "--pause-after", "built",
    ], cwd=http_contract.ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    client.processes.append(held)
    assert http_contract.read_line(held, timeout=80) == "READY built"
    old_candidate = held_dir / "candidate/b-counterbore"
    old_depth = json.loads((old_candidate / "manifest.json").read_bytes())["parameters"]["edited_recess_depth_mm"]
    assert old_depth == 2.1

    input_correction = {"input_revision": old["input_revision"], "parameter": parameter(2.4)}
    client.reject("POST", attempt_path(old) + "/correct-parameters",
                  {**input_correction, "parameter": parameter(2.401)}, "invalid_parameter", 422)
    newest = client.request("POST", attempt_path(old) + "/correct-parameters", input_correction, expected=201)
    assert newest["base_preview_id"] == b["id"] and newest["input_revision"] == old["input_revision"] + 1
    assert newest["checkpoint"] is None and newest["parameter_edit"]["result_preview_id"] is None
    assert client.request("GET", attempt_path(old))["state"] == "superseded"
    assert docker("inspect", container(old), check=False).returncode != 0
    client.reject("POST", attempt_path(old) + "/correct-parameters", input_correction, "stale_attempt")

    wait_for_kernel(newest)
    wrong_value = snapshot_payload(old_candidate, newest["input_revision"])
    client.reject("POST", attempt_path(newest) + "/previews", wrong_value, "parameter_snapshot_mismatch", 422)
    client.reject("POST", attempt_path(newest) + "/finish", {
        "input_revision": newest["input_revision"], "outcome": "completed",
    }, "parameter_snapshot_mismatch", 422)
    assert client.request("GET", sid_path)["current_preview_id"] == b["id"]
    (Path(newest["workspace_path"]) / "release-cad").touch()
    done = wait_for("winning parameter attempt archives", lambda: (
        record if (record := client.request("GET", attempt_path(newest)))["state"] == "completed" else None
    ))
    pid = done["parameter_edit"]["result_preview_id"]
    assert done["parameter_edit"] == {"parameter_id": PARAMETER, "value": 2.4, "result_preview_id": pid}
    winner = client.request("GET", f"/v1/previews/{pid}")
    assert winner["input_revision"] == done["input_revision"] and winner["attempt_id"] == newest["id"]
    assert client.request("GET", sid_path)["current_preview_id"] == pid
    assert declared(winner)["parameters"] == [{**expected, "value": 2.4}]
    winner_files = archived_assets(client, winner)
    glb = winner_files["model.glb"]
    assert struct.unpack_from("<4sII", glb) == (b"glTF", 2, len(glb))
    assert glb != baseline_files["model.glb"] and glb != (old_candidate / "model.glb").read_bytes()
    assert sha(glb) == next(asset["sha256"] for asset in winner["snapshot"]["artifacts"] if asset["name"] == "model.glb")
    new_section = wall_depth(client, winner, "review-cut", done["input_revision"], 2.4)

    state_at_publish = client.request("GET", sid_path)
    events_at_publish = client.request("GET", sid_path + "/events")
    output, stderr = held.communicate(input="\n", timeout=25)
    assert held.returncode == 2, stderr
    late = json.loads(output)
    assert late["status"] == 409 and late["body"]["error"]["code"] == "stale_attempt"
    assert client.request("GET", sid_path) == state_at_publish
    assert client.request("GET", sid_path + "/events") == events_at_publish

    # Use the derived declaration as a new base, then lose the actual child and
    # its one automatic checkpoint recovery. No new preview should be committed.
    wait_for("successful Agent exits", lambda: docker("inspect", container(newest), check=False).returncode != 0)
    failed = edit(2.7, winner)
    wait_for_kernel(failed)
    docker("kill", container(failed))
    retry = wait_for("the supervisor resumes the manual checkpoint", lambda: (
        record if (record := client.request("GET", sid_path))["current_attempt_id"] != failed["id"] else None
    ))
    replacement = client.request("GET", f"/v1/attempts/{retry['current_attempt_id']}")
    assert replacement["checkpoint"] == client.request("GET", attempt_path(failed))["checkpoint"]
    wait_for_kernel(replacement)
    docker("kill", container(replacement))
    terminal = wait_for("the recovered attempt fails without publishing", lambda: (
        record if (record := client.request("GET", attempt_path(replacement)))["state"] == "failed" else None
    ))
    assert terminal["parameter_edit"]["result_preview_id"] is None
    assert client.request("GET", sid_path)["current_preview_id"] == pid
    assert client.request("GET", preview_path(winner)) == winner
    assert client.request("GET", preview_path(b) + "/annotations") == history
    assert client.request("GET", sid_path + "/messages") == []
    assert client.request("GET", preview_path(winner) + "/annotations") == []
    assert declared(b) == original_declaration
    assert archived_assets(client, b) == baseline_files
    assert archived_assets(client, winner) == winner_files
    assert client.request("GET", slice_path) == frozen_slice
    assert client.request("GET", client.queue_path(queued)) == queued
    client.checked_downloads(queued, sliced_files)

    return {
        "status": "passed", "base_preview_id": b["id"], "base_declaration": original_declaration,
        "invalid_requests_left_revision_and_events_unchanged": True,
        "unsupported_preview_had_no_parameters": True, "manual_plan_has_no_annotation": True,
        "manual_attempt_events": [e for e in events_at_publish if e["attempt_id"] in (old["id"], newest["id"])],
        "stale_valid_candidate": {"input_revision": old["input_revision"], "depth_mm": old_depth,
                                  "glb_sha256": sha((old_candidate / "model.glb").read_bytes()), "http_status": late["status"]},
        "winning_candidate": {"id": pid, "input_revision": done["input_revision"], "glb_sha256": sha(glb),
                              "declaration": declared(winner), "section": new_section},
        "base_section": baseline_section, "wrong_candidate_value_rejected": True,
        "two_kernel_process_losses": {"previous_attempt": failed["id"], "terminal_attempt": replacement["id"],
                                     "final_state": terminal["state"], "retained_preview_id": pid},
        "history_unchanged": True, "unchanged_confirmed_slice_and_queue": {
            "slice_id": selection["slice_id"], "confirmation_id": selection["confirmation_id"],
            "queue_id": queued["id"], "frozen_preview_id": b["id"], "archive_files_count": len(sliced_files),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    parser.add_argument("--image", required=True, help="Build Dockerfile.agent target acceptance first")
    parser.add_argument("--socket", default="/var/run/docker.sock")
    parser.add_argument("--bambu-studio", type=Path, required=True)
    parser.add_argument("--bambu-profiles", type=Path, required=True)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    args.bin_dir = args.bin_dir.resolve()
    http_contract.BIN_DIR = args.bin_dir
    client = ParametersHTTP(methodName="runTest")
    client.api_args = ("--docker-socket", args.socket, "--agent-image", args.image,
                       "--cad-python", sys.executable, "--bambu-studio", str(args.bambu_studio.resolve()),
                       "--bambu-profiles", str(args.bambu_profiles.resolve()))
    owned = set()
    env = {key: value for key, value in os.environ.items() if key not in (
        "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")}

    def docker(*words, check=True):
        return subprocess.run(["docker", "--host", f"unix://{args.socket}", *words], env=env,
                              text=True, capture_output=True, check=check, timeout=30)

    try:
        client.setUp()
        result = check(client, args, docker, owned)
        encoded = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
        if args.evidence:
            args.evidence.write_text(encoded)
        print(encoded, end="")
    except Exception:
        print(client.api_log.read_text(errors="replace"), file=sys.stderr)
        for name in sorted(owned):
            logs = docker("logs", "--tail", "15", name, check=False)
            if logs.returncode == 0:
                print(logs.stdout + logs.stderr, file=sys.stderr)
        raise
    finally:
        client.doCleanups()
        for name in owned:
            docker("rm", "-f", name, check=False)


if __name__ == "__main__":
    main()

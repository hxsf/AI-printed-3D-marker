#!/usr/bin/env python3
"""Verify one text turn, observed source patches and real CAD through the managed API."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import http_contract
from cad_snapshot_contract import bundle
from managed_agent_http import ManagedContract, wait_for


COMPACT_MESH = {"profile": "compact", "linear_deflection_mm": 0.05, "angular_deflection_radians": 0.28}


def verify(client, owned, docker=None, compact=False):
    def get(path):
        return client.request("GET", path)

    session = client.session()
    root = f"/v1/sessions/{session['id']}"

    def seed(variant, parent=None, owner=session):
        owner_root = f"/v1/sessions/{owner['id']}"
        attempt = client.start(owner, get(owner_root)["input_revision"], parent)
        preview = client.fake(attempt, variant=variant)
        client.request("POST", f"/v1/attempts/{attempt['id']}/finish", {
            "input_revision": attempt["input_revision"], "outcome": "completed",
        })
        return preview

    a = seed("v1")
    base = seed("v2", a["id"])
    other = seed("v1")
    assert get(root)["current_preview_id"] == other["id"]

    def path(preview):
        return f"/v1/previews/{preview['id']}"

    def source(preview):
        return client.request("GET", path(preview) + "/artifacts/source/model.py", raw=True)

    def events(attempt):
        owner_root = f"/v1/sessions/{attempt['session_id']}"
        return [item for item in get(owner_root + "/events") if item["attempt_id"] == attempt["id"]]

    def begin(text, owner=session, selected=base):
        owner_root = f"/v1/sessions/{owner['id']}"
        revision = get(owner_root)["input_revision"]
        body = {"base_preview_id": selected["id"], "expected_input_revision": revision, "text": text}
        if compact:
            body["mesh_profile"] = "compact"

        def accepted():
            request = Request(client.url + owner_root + "/source-dialogues", json.dumps(body).encode(),
                              {"Content-Type": "application/json"}, method="POST")
            try:
                with urlopen(request, timeout=client.request_timeout) as response:
                    assert response.status == 201
                    return json.load(response)
            except HTTPError as error:
                with error:
                    value = json.load(error)
                assert error.code == 409 and value["error"]["code"] == "agent_busy", value
                assert get(owner_root)["input_revision"] == revision
                return None

        attempt = wait_for("source dialogue receipt", accepted, seconds=45)
        owned.add("marker-agent-" + attempt["id"])
        assert attempt["input_revision"] == revision + 1
        assert attempt["base_preview_id"] == selected["id"] and attempt["acceptance_event"] == events(attempt)[0]
        goal = {
            "command": "edit_cad_source", "text": text, "source_commit_id": selected["source_commit_id"],
        }
        if compact:
            goal["meshing"] = COMPACT_MESH
            assert attempt["acceptance_event"]["payload"]["meshing"] == COMPACT_MESH
        assert json.loads(attempt["goal"]) == goal
        return attempt

    def state(attempt, expected):
        def reached():
            row = get(f"/v1/attempts/{attempt['id']}")
            assert row["state"] in ("running", expected), (row, events(attempt))
            return row if row["state"] == expected else None

        return wait_for(f"source dialogue state {expected}", reached)

    def attempt_path(attempt):
        return f"/v1/attempts/{attempt['id']}"

    def container(attempt):
        return "marker-agent-" + attempt["id"]

    def paused(attempt):
        def at_gate():
            attempt_state = get(attempt_path(attempt))["state"]
            assert attempt_state == "running", (attempt_state, events(attempt))
            logs = docker("logs", container(attempt), check=False)
            return "READY source-patch" in logs.stdout.splitlines()

        wait_for("Agent is blocked after its checkpoint response", at_gate)
        return get(attempt_path(attempt))["checkpoint"]

    def release(attempt):
        fifo = Path(attempt["workspace_path"]) / "source-recovery.stdin"
        assert fifo.is_fifo()
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, b"\n")
        finally:
            os.close(fd)

    def recover(old):
        before = paused(old)
        assert len(before["patches"]) == 1 and get(root)["current_preview_id"] == other["id"]
        assert before.get("meshing") == (COMPACT_MESH if compact else None)
        assert [item["kind"] for item in events(old)] == ["attempt_started", "progress", "progress", "checkpoint"]
        update = {"input_revision": old["input_revision"], "checkpoint": {
            "schema": "cad-source-patch/v1", "expected_patches": 0,
            "patch": before["patches"][0], "cursor": before["cursor"],
        }}
        endpoint = attempt_path(old) + "/checkpoint"
        # A client retry after losing the acknowledgement yields the same durable receipt.
        assert client.request("POST", endpoint, update)["checkpoint"] == before
        assert len(events(old)) == 4

        other_session = client.session()
        other_root = f"/v1/sessions/{other_session['id']}"
        second_a = seed("v1", owner=other_session)
        second_base = seed("v2", second_a["id"], other_session)
        independent = begin("开口半径改为 11 mm", other_session, second_base)
        independent_checkpoint = paused(independent)
        process = docker("inspect", "-f", "{{.Id}} {{.State.Pid}}", container(independent)).stdout.strip()
        independent_state = get(other_root)

        # Discard the old working file before termination. It cannot be a recovery dependency.
        old_file = Path(old["workspace_path"]) / "source-edits/model.py"
        assert old_file.read_text() == before["files"]["model.py"]
        old_file.write_text("# disposable workspace corrupted by the acceptance test\n")
        docker("kill", "--signal", "KILL", container(old))

        def replacement():
            active = get(root)["current_attempt_id"]
            return get(f"/v1/attempts/{active}") if active != old["id"] else None

        new = wait_for("supervisor to fence old revision and assign a replacement", replacement)
        owned.add(container(new))
        assert new["input_revision"] == old["input_revision"] + 1
        assert new["workspace_path"] != old["workspace_path"]
        assert get(attempt_path(old))["state"] == "superseded"
        client.reject("POST", endpoint, update, "stale_attempt")
        client.reject("POST", attempt_path(old) + "/previews", {
            "input_revision": old["input_revision"], "snapshot": bundle("v2"),
        }, "stale_attempt")
        continued = paused(new)
        resumed, read, patch = events(new)
        assert resumed["kind"] == "attempt_resumed" and resumed["payload"]["previous_attempt_id"] == old["id"]
        if compact:
            assert resumed["payload"]["meshing"] == continued["meshing"] == COMPACT_MESH
            assert events(old)[-1]["payload"]["meshing"] == patch["payload"]["meshing"] == COMPACT_MESH
        assert [read["kind"], patch["kind"]] == ["progress", "checkpoint"]
        digest = before["patches"][0]["sha256"]
        assert read["payload"]["source_tool"]["sha256"] == digest
        assert continued["patches"][:1] == before["patches"] and len(continued["patches"]) == 2
        assert patch["payload"]["accepted_patches"] == 2
        assert get(root)["current_preview_id"] == other["id"]
        assert get(other_root) == independent_state
        assert get(attempt_path(independent))["checkpoint"] == independent_checkpoint
        assert docker("inspect", "-f", "{{.Id}} {{.State.Pid}}", container(independent)).stdout.strip() == process

        # Let the other session run real CAD while the replacement is still paused.
        release(independent)
        state(independent, "completed")
        independent_candidate = get(f"/v1/previews/{get(other_root)['current_preview_id']}")
        assert independent_candidate["attempt_id"] == independent["id"]
        assert independent_candidate["base_preview_id"] == second_base["id"]
        assert independent_candidate["parameters"]["fan_opening_radius"] == 11
        assert get(other_root)["input_revision"] == independent["input_revision"]
        assert get(root)["current_preview_id"] == other["id"]
        release(new)
        return new, {
            "signal": "SIGKILL",
            "original_attempt": old["id"], "replacement_attempt": new["id"],
            "original_revision": old["input_revision"], "replacement_revision": new["input_revision"],
            "accepted_patch_digest": digest, "restored_read_digest": read["payload"]["source_tool"]["sha256"],
            "patch_receipt_retry_idempotent": True, "old_workspace_corrupted_before_kill": True,
            "late_checkpoint_and_preview": "409 stale_attempt",
            "other_session": {"attempt_id": independent["id"], "same_pid_and_revision": True,
                              "candidate": independent_candidate["id"], "completed_during_recovery": True},
        }

    request_text = "开口半径改为 12 mm，通孔半径改为 1.9 mm"
    started = begin(request_text)
    recovery_result = None
    if docker:
        attempt, recovery_result = recover(started)
    else:
        attempt = started
    state(attempt, "completed")
    prefix = ["attempt_started", "progress", "progress", "checkpoint"]
    suffix = ["progress", "checkpoint", "progress", "preview", "attempt_finished"]
    if recovery_result:
        assert [event["kind"] for event in events(started)] == prefix
        assert [event["kind"] for event in events(attempt)] == ["attempt_resumed", *suffix]
        log = events(started) + events(attempt)
    else:
        log = events(attempt)
        assert [event["kind"] for event in log] == prefix + suffix
    listing, first_read, first_patch, second_read, second_patch = [
        item["payload"]["source_tool"] for item in log if item["payload"].get("stage") == "source_tool"
    ]
    assert [item["tool"] for item in (listing, first_read, first_patch, second_read, second_patch)] == [
        "list_source", "read_source", "patch_source", "read_source", "patch_source",
    ]
    assert listing["source_commit_id"] == base["source_commit_id"]
    for read in [first_read, second_read]:
        assert read["path"] == "model.py" and read["first_line"] == 1 and read["last_line"] == 32

    candidate = get("/v1/previews/" + get(root)["current_preview_id"])
    assert candidate["id"] == log[-2]["preview_id"]
    assert candidate["attempt_id"] == attempt["id"] and candidate["base_preview_id"] == base["id"]
    if compact:
        manifest = json.loads(client.request("GET", path(candidate) + "/artifacts/manifest.json", raw=True))
        assert manifest["meshing"] == COMPACT_MESH
    binding = get(path(candidate) + "/source-version")["source"]
    assert binding["parent_commit_id"] == base["source_commit_id"]
    original, patched = source(base), source(candidate)
    expected_first = original.replace(b'"fan_opening_radius": 13.0,', b'"fan_opening_radius": 12.0,', 1)
    expected_final = expected_first.replace(b'"hole_radius": 1.7,', b'"hole_radius": 1.9,', 1)
    assert expected_final == patched and original != expected_first != patched
    assert first_read["sha256"] == hashlib.sha256(original).hexdigest()
    assert first_patch["sha256"] == second_read["sha256"] == hashlib.sha256(expected_first).hexdigest()
    assert second_patch["sha256"] == hashlib.sha256(patched).hexdigest()

    def section(y):
        result = client.request("POST", path(candidate) + "/cad-review", {
            "operation": "section", "section_id": f"source-dialogue-y{y}", "revision": 0,
            "origin_mm": [0, y, 0], "normal": [0, -1, 0],
        })
        assert result["cad_identity"] == candidate["cad_identity"]
        assert result["result"]["status"] == "intersected"
        return result["result"]["edges"]

    def vertical_wall(edges, expected_x):
        wall, = (edge for edge in edges if edge["geometry_type"] == "LINE"
                 and all(math.isclose(x, expected_x, abs_tol=1e-7)
                         for x, _, _ in (edge["start_mm"], edge["end_mm"])))
        return wall["start_mm"][0]

    opening = vertical_wall(section(0), 12.0)
    bore = vertical_wall(section(18), 19.9) - 18.0
    assert math.isclose(bore, 1.9, abs_tol=1e-7)
    digests = {}
    for name, media in [("model.glb", "model/gltf-binary"), ("model.stl", "model/stl")]:
        data = client.request("GET", path(candidate) + "/" + name, raw=True, media_type=media)
        record, = [entry for entry in candidate["snapshot"]["artifacts"] if entry["name"] == name]
        assert len(data) == record["byte_length"] and hashlib.sha256(data).hexdigest() == record["sha256"]
        assert data[:4] == b"glTF" if name.endswith(".glb") else int.from_bytes(data[80:84], "little") * 50 + 84 == len(data)
        digests[name] = record["sha256"]

    partial = begin("开口半径改为")
    awaiting = state(partial, "awaiting_input")
    question = awaiting["source_dialogue"]["clarification"]
    assert question["need"] == "source_opening_value"
    replies = events(partial)
    assert [item["kind"] for item in replies] == ["attempt_started", "progress", "attempt_finished"]
    assert replies[1]["payload"]["message"] == question["message"]
    assert replies[-1]["payload"]["outcome"] == "awaiting_input"
    assert get(root)["current_preview_id"] == candidate["id"]
    assert get(root + "/previews") == [a, base, other, candidate] and source(base) == original
    client.reject("POST", f"/v1/attempts/{partial['id']}/events", {
        "input_revision": partial["input_revision"], "stage": "scripted_reply",
        "message": question["message"], "clarification": question["need"],
    }, "stale_attempt")
    assert get("/v1/releases")["items"] == get("/v1/print-queue")["items"] == []
    result = {"status": "passed", "request": request_text, "receipt_event": log[0]["id"],
            "observations": [listing, first_read, first_patch, second_read, second_patch],
            "base_preview": base["id"], "previous_current_preview": other["id"],
            "candidate_preview": candidate["id"], "source_commit": binding["source_commit_id"],
            "parent_commit": binding["parent_commit_id"], "assets": digests,
            "exact_section_mm": {"opening_radius": round(opening, 7), "bore_radius": round(bore, 7)},
            "clarification": {"request": "开口半径改为", **question,
                              "question_event": replies[1]["id"], "preserved_preview": candidate["id"]}}
    if recovery_result:
        result["recovery"] = recovery_result
    if compact:
        result["meshing"] = COMPACT_MESH
    return result



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--source-agent-image")
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--recover-after-patch", action="store_true",
                        help="Require the source-recovery-acceptance coordinator image")
    parser.add_argument("--runtime-note")
    parser.add_argument("--compact-mesh", action="store_true")
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    client = ManagedContract(methodName="runTest")
    client.api_args = ("--docker-socket", args.socket, "--agent-image", args.image,
                       "--scripted-replay", "--cad-python", sys.executable)
    if args.source_agent_image:
        client.api_args += ("--source-agent-image", args.source_agent_image)
    owned = set()
    try:
        client.setUp()
        def docker(*command, check=True):
            return subprocess.run(["docker", "--host", f"unix://{args.socket}", *command],
                                  capture_output=True, text=True, timeout=30, check=check)
        report = verify(client, owned, docker if args.recover_after_patch else None, args.compact_mesh)
        if args.runtime_note:
            report["runtime_note"] = args.runtime_note
        output = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.evidence:
            args.evidence.write_text(output)
        else:
            print(output, end="")
    except Exception:
        print(client.api_log.read_text(errors="replace"), file=sys.stderr)
        raise
    finally:
        client.doCleanups()
        if owned:
            subprocess.run(["docker", "--host", f"unix://{args.socket}", "rm", "-f", *sorted(owned)],
                           capture_output=True, check=False, timeout=25)


if __name__ == "__main__":
    main()

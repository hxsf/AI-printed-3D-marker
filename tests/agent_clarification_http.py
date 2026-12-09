#!/usr/bin/env python3
"""Verify clarification and correction through an isolated API and real managed CAD Agent."""
import argparse
from hashlib import sha256
import json
import math
from pathlib import Path
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import http_contract
from cad_snapshot_contract import bundle
from managed_agent_http import ManagedContract, wait_for


def verify(client, owned):
    get = lambda path: client.request("GET", path)
    session = client.session()
    root = f"/v1/sessions/{session['id']}"
    def seed(revision, variant, parent=None):
        attempt = client.start(session, revision, parent)
        preview = client.fake(attempt, variant=variant)
        client.request("POST", f"/v1/attempts/{attempt['id']}/finish", {
            "input_revision": attempt["input_revision"], "outcome": "completed",
        })
        return preview

    a = seed(0, "v1")
    base = seed(1, "v2", a["id"])
    assert base["cad_identity"]["version"] == "b-counterbore"
    base_path = f"/v1/previews/{base['id']}"
    base_glb = client.request("GET", base_path + "/model.glb", raw=True)
    annotation = client.annotate(base)

    def send(text):
        return client.request("POST", root + "/messages", {
            "submission_id": str(uuid4()), "text": text, "attachments": [{
                "id": annotation["id"], "preview_id": base["id"],
                "source": {"kind": "annotation", "annotation_id": annotation["id"]},
            }],
        }, expected=201)

    def source(message):
        return {"message_id": message["id"], "attachment_id": annotation["id"]}

    def events(attempt):
        return [item for item in get(root + "/events") if item["attempt_id"] == attempt["id"]]

    def registered(attempt, kind, previous=None):
        owned.add("marker-agent-" + attempt["id"])
        event = attempt["acceptance_event"]
        assert event == events(attempt)[0] and event["kind"] == kind
        assert attempt["sample_recess_edit"]["depth_mm"] is None
        assert attempt["base_preview_id"] == base["id"]
        assert attempt["sample_recess_edit"].get("clarification_of") == previous
        return attempt

    def start(message, previous=None):
        endpoint = root + "/sample-recess-edits"
        revision = get(root)["input_revision"]
        payload = {"expected_input_revision": revision, **source(message)}

        def accepted():
            request = Request(client.url + endpoint, json.dumps(payload).encode(),
                              {"Content-Type": "application/json"}, method="POST")
            try:
                with urlopen(request, timeout=client.request_timeout) as response:
                    assert response.status == 201
                    return json.load(response)
            except HTTPError as error:
                with error:
                    body = json.load(error)
                assert error.code == 409 and body["error"]["code"] == "agent_busy", body
                assert get(root)["input_revision"] == revision
                return None

        attempt = wait_for("new decision to be accepted after Agent cleanup", accepted, seconds=35)
        assert attempt["input_revision"] == revision + 1
        return registered(attempt, "attempt_started", previous)

    def fetch(attempt):
        return get(f"/v1/attempts/{attempt['id']}")

    def state(attempt, expected):
        current = fetch(attempt)
        assert current["state"] in ("running", expected), (current, events(attempt))
        return current if current["state"] == expected else None

    def question(attempt, need):
        saved = wait_for(need + " clarification", lambda: state(attempt, "awaiting_input"))
        assert saved["sample_recess_edit"]["depth_mm"] is None
        assert "archived_preview_id" not in saved["sample_recess_edit"]
        assert saved["checkpoint"] == {"schema": "scripted-cad-clarification/v1", "need": need}
        assert get(root)["current_preview_id"] == base["id"] and get(root)["state"] == "idle"
        assert get(root + "/previews") == [a, base]
        receipt, reply, finish = events(attempt)
        assert receipt == attempt["acceptance_event"]
        typed = saved["sample_recess_edit"]["clarification"]
        assert reply["kind"] == "progress" and reply["preview_id"] is None
        assert reply["payload"] == {
            "stage": "scripted_reply", "clarification": {"need": need},
            "message": typed["message"], "input_revision": attempt["input_revision"],
        }
        assert typed["need"] == need and typed["message"].count("？") == 1
        assert finish["kind"] == "attempt_finished" and finish["payload"]["outcome"] == "awaiting_input"
        return {"attempt_id": attempt["id"], "input_revision": attempt["input_revision"],
                "receipt_event": receipt["id"], "question_event": reply["id"], **typed}

    no_target = send("")
    target = start(no_target)
    target_evidence = question(target, "target")
    endpoint = root + "/sample-recess-edits"
    client.reject("POST", endpoint, {
        "expected_input_revision": target["input_revision"], **source(no_target),
    }, "bad_input", status=422)

    depth = start(send("孔深改为"), target["id"])
    depth_evidence = question(depth, "depth")
    invalid = start(send("6 mm"), depth["id"])
    invalid_evidence = question(invalid, "valid_depth")

    def gate(attempt, value):
        directory = Path(attempt["workspace_path"])
        assert directory.is_relative_to(client.data_dir)
        record = directory / "cad-gate.json"
        wait_for("actual STEP export", record.is_file)
        assert json.loads(record.read_text())["phase"] == "step_exported"
        saved = fetch(attempt)["checkpoint"]
        assert fetch(attempt)["state"] == "running"
        assert saved["depth_mm"] == value and saved["completed"]["step"] == "resolved"
        assert saved["completed"]["manifest_sha256"] == base["snapshot"]["manifest_sha256"]
        assert not (directory / "release-cad").exists()
        return directory

    old = start(send("2.30 mm"), invalid["id"])
    late_write(client, invalid, invalid_evidence)
    old_dir = gate(old, 2.3)
    correction = send("孔深改为 2.60 mm")
    winner = registered(client.request("POST", f"/v1/attempts/{old['id']}/correct-sample-recess", {
        "input_revision": old["input_revision"], "source": source(correction),
    }, expected=201), "attempt_corrected")
    assert winner["input_revision"] == old["input_revision"] + 1
    assert winner["acceptance_event"]["payload"]["previous_attempt_id"] == old["id"]
    gated = gate(winner, 2.6)
    assert get(root)["current_preview_id"] == base["id"] and not (old_dir / "release-cad").exists()
    late_write(client, old, depth_evidence)
    client.reject("POST", f"/v1/attempts/{old['id']}/previews", {
        "input_revision": old["input_revision"], "snapshot": bundle("v2"),
    }, "stale_attempt")
    (gated / "release-cad").touch()

    archived = wait_for("new CAD and exact section", lambda: state(winner, "completed"))
    final_id = archived["sample_recess_edit"]["archived_preview_id"]
    preview = get(f"/v1/previews/{final_id}")
    assert get(root)["current_preview_id"] == final_id
    assert get(root + "/previews") == [a, base, preview] and get(base_path) == base
    assert client.request("GET", base_path + "/model.glb", raw=True) == base_glb
    assert get(base_path + "/annotations") == [annotation]
    assert fetch(old)["state"] == "superseded" and preview["source_commit_id"]
    assert preview["attempt_id"] == winner["id"] and preview["input_revision"] == winner["input_revision"]
    assert preview["parameters"]["edited_recess_depth_mm"] == 2.6

    glb = client.request("GET", f"/v1/previews/{final_id}/model.glb", raw=True, media_type="model/gltf-binary")
    glb_info, = [item for item in preview["snapshot"]["artifacts"] if item["name"] == "model.glb"]
    assert glb.startswith(b"glTF") and sha256(glb).hexdigest() == glb_info["sha256"] and glb != base_glb
    supplement, = [item for item in events(winner) if item["kind"] == "supplement"]
    info = supplement["payload"]["material"]["asset"]
    section = client.request("GET", info["url"], raw=True, media_type="application/json")
    assert sha256(section).hexdigest() == info["sha256"] and supplement["preview_id"] == final_id
    geometry = json.loads(section)["result"]
    assert geometry["identity"] == preview["cad_identity"] and geometry["status"] == "intersected"
    assert geometry["plane"]["origin"] == [0, 18, 0] and geometry["plane"]["normal"] == [0, -1, 0]
    wall, = (edge for edge in geometry["edges"] if edge["geometry_type"] == "LINE"
             and all(math.isclose(x, 21.5, abs_tol=1e-7) and math.isclose(y, 18, abs_tol=1e-7)
                     for x, y, _ in (edge["start_mm"], edge["end_mm"])))
    assert math.isclose(wall["length_mm"], 2.6, abs_tol=1e-7)
    assert get("/v1/releases")["items"] == get("/v1/print-queue")["items"] == []
    return {
        "status": "passed", "entry": "real loopback API and managed CAD Agent",
        "base_cad_version": "b-counterbore", "original_preview_unchanged": True,
        "clarifications": [target_evidence, depth_evidence, invalid_evidence],
        "same_message": "422 bad_input", "late_clarification": "409 stale_attempt",
        "superseded": {"attempt_id": old["id"], "depth_mm": 2.3, "actual_step_export": True,
                       "late_preview": "409 stale_attempt"},
        "winner": {"attempt_id": winner["id"], "input_revision": winner["input_revision"],
                   "receipt_event": winner["acceptance_event"]["id"], "preview_id": final_id,
                   "source_commit_id": preview["source_commit_id"], "glb_sha256": glb_info["sha256"],
                   "section_sha256": info["sha256"], "exact_depth_mm": wall["length_mm"]},
        "releases_and_print_queue_empty": True,
    }


def late_write(client, old, clarification):
    client.reject("POST", f"/v1/attempts/{old['id']}/events", {
        "input_revision": old["input_revision"], "stage": "scripted_reply",
        "message": clarification["message"], "clarification": clarification["need"],
    }, "stale_attempt")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    client = ManagedContract(methodName="runTest")
    client.api_args = ("--docker-socket", args.socket, "--agent-image", args.image,
                       "--scripted-replay", "--cad-python", sys.executable)
    owned = set()
    try:
        client.setUp()
        report = json.dumps(verify(client, owned), ensure_ascii=False, indent=2) + "\n"
        if args.evidence:
            args.evidence.write_text(report)
        else:
            print(report, end="")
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

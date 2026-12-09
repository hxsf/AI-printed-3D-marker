#!/usr/bin/env python3
"""Read a manually rebuilt fan-seat via CAD review while its old print job stays frozen."""
import argparse
import json
import math
from pathlib import Path
import sys

import http_contract
from m4_queue_http import QUEUE, sha
from manual_parameters_http import (
    ParametersHTTP, attempt_path, parameter, preview_path, wait_for, wall_depth,
)


def rim_reference(client, preview):
    index = client.request("GET", preview_path(preview) + "/geometry-index.json")
    assert index["identity"] == preview["cad_identity"]
    rim, = (
        edge for edge in index["edges"]
        if edge["description"]["geometry_type"] == "CIRCLE"
        and math.dist(edge["description"]["centre_mm"], [18, 18, 6]) < 1e-7
    )
    part = rim["reference"]["part_id"]
    return {"preview_id": preview["id"], "kind": "edge",
            "entity_id": f"{part}/{rim['element_id']}"}


def circle(client, preview, reference):
    response = client.request("POST", preview_path(preview) + "/cad-review",
                              {"operation": "measure_circle", "edge": reference})
    assert response["preview_id"] == preview["id"]
    assert response["cad_identity"] == preview["cad_identity"]
    result = response["result"]
    assert (result["status"], result["closed"], result["diameter_mm"]) == ("measured", True, 7)
    assert result["reference"]["geometry_sha256"] == preview["cad_identity"]["geometry_sha256"]
    assert result["reference"]["element_id"] == reference["entity_id"].split("/")[-1]
    return result["diameter_mm"]


def check(client):
    session = client.session()
    session_path = f"/v1/sessions/{session['id']}"
    a = client.fake(client.start(session, 0), "v1")
    b_attempt = client.start(session, 1, a["id"])
    base = client.fake(b_attempt, "v2")
    client.request("POST", attempt_path(b_attempt) + "/finish", {
        "input_revision": b_attempt["input_revision"], "outcome": "completed",
    })
    declaration = client.request("GET", preview_path(base) + "/editable-parameters")
    parameter_entry, = declaration["parameters"]
    assert (parameter_entry["id"], parameter_entry["value"]) == ("recess_depth_mm", 1.8)
    assert declaration["manual_rebuild_available"]

    approved = client.approve(base)
    slice_path = client.submit(approved)
    ready = client.settle(slice_path)
    assert len(ready["result"]["slicer_observations"]["plates"]) == 2
    selection = client.current_selection(slice_path, ready)
    queued = client.request("POST", QUEUE, selection, expected=201)
    client.check_binding(queued, base, approved, ready, selection)
    frozen_slice = client.request("GET", slice_path)
    archived_files = {
        name: client.raw_artifact(slice_path, name)
        for name in (*ready["result"]["artifacts"], "receipt.json")
    }

    attempt = client.request("POST", session_path + "/parameter-edits", {
        "expected_input_revision": client.request("GET", session_path)["input_revision"],
        "base_preview_id": base["id"], "parameter": parameter(2.4),
    }, expected=201)
    assert attempt["parameter_edit"]["result_preview_id"] is None

    def published():
        record = client.request("GET", attempt_path(attempt))
        assert record["state"] in ("running", "completed"), record
        return record if record["state"] == "completed" else None

    complete = wait_for("manual edit publishes", published)
    result_id = complete["parameter_edit"]["result_preview_id"]
    assert result_id and result_id != base["id"]
    assert complete["parameter_edit"] == {**parameter(2.4), "result_preview_id": result_id}
    revised = client.request("GET", f"/v1/previews/{result_id}")
    assert revised["attempt_id"] == attempt["id"] and revised["base_preview_id"] == base["id"]
    assert revised["input_revision"] == complete["input_revision"]
    assert client.request("GET", session_path)["current_preview_id"] == result_id

    # Use the same deliberate cut and the same view revision on the two immutable versions.
    new_wall = wall_depth(client, revised, "parameter-measurement", 1, 2.4)
    old_wall = wall_depth(client, base, "parameter-measurement", 1, 1.8)
    assert new_wall["section_brep_sha256"] != old_wall["section_brep_sha256"]
    old_edge, new_edge = rim_reference(client, base), rim_reference(client, revised)
    old_diameter, new_diameter = circle(client, base, old_edge), circle(client, revised, new_edge)
    client.reject("POST", preview_path(revised) + "/cad-review",
                  {"operation": "measure_circle", "edge": old_edge}, "invalid_reference", 422)

    drev = client.request("GET", preview_path(revised) + "/editable-parameters")
    revised_entry, = drev["parameters"]
    assert drev["preview_id"] == result_id and revised_entry["value"] == 2.4
    assert client.request("GET", preview_path(base) + "/editable-parameters") == declaration
    assert client.request("GET", slice_path) == frozen_slice
    assert client.request("GET", QUEUE)["items"] == [queued]
    assert client.request("GET", client.queue_path(queued)) == queued
    client.checked_downloads(queued, archived_files)

    return {
        "status": "passed",
        "manually_rebuilt": {"attempt_id": attempt["id"], "input_revision": complete["input_revision"],
                             "parameter_edit": complete["parameter_edit"]},
        "old_preview": {"id": base["id"], "cad_identity": base["cad_identity"],
                        "wall": old_wall, "rim_diameter_mm": old_diameter, "reference": old_edge},
        "result_preview": {"id": result_id, "cad_identity": revised["cad_identity"],
                           "wall": new_wall, "rim_diameter_mm": new_diameter, "reference": new_edge},
        "old_reference_on_result": {"status": 422, "code": "invalid_reference"},
        "unchanged_print_archive": {**selection, "queue_id": queued["id"], "frozen_preview_id": base["id"],
                                    "slicer": ready["result"]["slicer_observations"]["slicer"],
                                    "sliced_3mf_sha256": sha(archived_files["sliced.3mf"]),
                                    "archive_files_byte_equal": len(archived_files)},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    parser.add_argument("--image", required=True, help="Build Dockerfile.agent target release first")
    parser.add_argument("--socket", default="/var/run/docker.sock")
    parser.add_argument("--bambu-studio", type=Path, required=True)
    parser.add_argument("--bambu-profiles", type=Path, required=True)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    client = ParametersHTTP(methodName="runTest")
    client.api_args = ("--docker-socket", args.socket, "--agent-image", args.image,
                       "--cad-python", sys.executable, "--bambu-studio", str(args.bambu_studio.resolve()),
                       "--bambu-profiles", str(args.bambu_profiles.resolve()))
    try:
        client.setUp()
        report = json.dumps(check(client), indent=2) + "\n"
        if args.evidence:
            args.evidence.write_text(report)
        print(report, end="")
    except Exception:
        if client.api_log.exists():
            print(client.api_log.read_text(errors="replace"), file=sys.stderr)
        raise
    finally:
        client.doCleanups()


if __name__ == "__main__":
    main()

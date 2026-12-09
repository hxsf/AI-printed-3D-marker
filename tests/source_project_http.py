#!/usr/bin/env python3
"""Start from an empty session, then apply one patch to the generated CAD source."""
import argparse
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import http_contract
from cad_managed_mesh_tolerance import download, git_source
from cad_preview_indexed_benchmark import positions, verify_stl
from cad_samples.mesh import read_glb
from managed_agent_http import ManagedContract, wait_for


PROMPT = "创建方形垫片 边长 40 mm 孔径 8 mm 厚度 4 mm"
PATCH = {"kind": "replace", "path": "model.py", "before": '"hole_diameter_mm": 8,',
         "after": '"hole_diameter_mm": 10,'}


def verify(client):
    session = client.session()
    path = f"/v1/sessions/{session['id']}"
    before = client.request("GET", path)
    assert session["current_preview_id"] is None
    assert client.request("GET", path + "/previews") == []
    body = {"expected_input_revision": 0, "text": PROMPT}
    project_path = path + "/source-projects"
    client.reject("POST", project_path, {**body, "text": "做个垫片"}, "source_project_intent", status=422)
    client.reject("POST", project_path, {**body, "text": PROMPT.replace("孔径 8", "孔径 40")},
                  "source_project_dimensions", status=422)
    assert client.request("GET", path) == before and client.request("GET", path + "/events") == []

    def post(endpoint, payload, expected=201, code=None):
        def send():
            request = Request(client.url + endpoint, json.dumps(payload).encode(),
                              {"Content-Type": "application/json"}, method="POST")
            try:
                response = urlopen(request, timeout=60)
            except HTTPError as error:
                response = error
            with response:
                value = json.load(response)
                if response.status == 409 and value["error"]["code"] == "agent_busy":
                    return None
                assert response.status == expected, value
                if code is not None:
                    assert value["error"]["code"] == code, value
                return value
        return wait_for("managed request receipt", send, seconds=45)

    def finish(accepted):
        def completed():
            attempt = client.request("GET", f"/v1/attempts/{accepted['id']}")
            assert attempt["state"] in ("running", "completed"), attempt
            return attempt["state"] == "completed"
        wait_for("managed candidate", completed)
        preview_id = client.request("GET", path)["current_preview_id"]
        preview = client.request("GET", f"/v1/previews/{preview_id}")
        assert preview["attempt_id"] == accepted["id"]
        return preview

    def inspect(preview, diameter):
        prefix = f"/v1/previews/{preview['id']}"
        assets, contents = download(client, preview)
        with TemporaryDirectory(prefix="source-project-mesh-") as directory:
            folder = Path(directory)
            for asset in ("model.glb", "model.stl"):
                (folder / asset).write_bytes(client.request("GET", prefix + f"/{asset}", raw=True))
            glb = read_glb(folder / "model.glb")
            triangles = positions(json.loads(contents["geometry-index.json"]), glb)
            verify_stl(folder, triangles)
        result = client.request("POST", prefix + "/cad-review", {
            "operation": "section", "section_id": "washer-through-centre", "revision": 0,
            "origin_mm": [0, 0, 0], "normal": [0, -1, 0],
        })
        section = result["result"]
        assert result["cad_identity"] == preview["cad_identity"] and section["status"] == "intersected"
        walls = []
        for wanted in (-diameter / 2, diameter / 2):
            wall, = [edge for edge in section["edges"] if edge["geometry_type"] == "LINE"
                     and math.isclose(edge["length_mm"], 4.0, abs_tol=1e-7)
                     and all(math.isclose(edge[point][0], wanted, abs_tol=1e-7)
                             for point in ("start_mm", "end_mm"))]
            walls.append(wall["start_mm"][0])
        section_measurement = {"hole_diameter_mm": walls[1] - walls[0], "wall_x_mm": walls,
                               "section_brep_sha256": section["brep"]["sha256"]}
        return {"preview_id": preview["id"], "assets": assets, "triangles": len(triangles),
                "section": section_measurement}, contents

    first_attempt = post(project_path, body)
    assert first_attempt["input_revision"] == 1 and first_attempt["base_preview_id"] is None
    first = finish(first_attempt)
    assert first["base_preview_id"] is None and first["cad_identity"]["model_uid"] == session["model_uid"]
    root, contents = inspect(first, 8)
    assert json.loads(contents["manifest.json"])["base_preview_id"] is None
    source = contents["source/model.py"]
    root["git"] = git_source(client, session, first, source)
    events = client.request("GET", path + "/events")
    assert [event["kind"] for event in events] == ["attempt_started", "progress", "progress", "preview", "attempt_finished"]
    assert events[0] == first_attempt["acceptance_event"]
    tool = events[1]["payload"]["source_tool"]
    assert tool == {"tool": "create_source_file", "path": "model.py", "sha256": root["git"]["model_py"]["sha256"],
                    "byte_length": len(source)}
    root["create_tool"] = tool

    post(project_path, {**body, "expected_input_revision": 1}, expected=409, code="source_project_not_empty")
    assert client.request("GET", path)["input_revision"] == 1

    second_attempt = post(path + "/source-edits", {
        "expected_input_revision": 1, "base_preview_id": first["id"], "edits": [PATCH],
    })
    second = finish(second_attempt)
    assert second["base_preview_id"] == first["id"]
    child, child_contents = inspect(second, 10)
    patched = source.replace(PATCH["before"].encode(), PATCH["after"].encode(), 1)
    assert patched != source and child_contents["source/model.py"] == patched
    child["git"] = git_source(client, session, second, patched, parent=root["git"]["commit"])
    assert json.loads(child_contents["manifest.json"])["base_preview_id"] == first["cad_identity"]["preview_id"]
    assert root["assets"]["model.stl"] != child["assets"]["model.stl"]
    assert root["section"]["hole_diameter_mm"] == 8.0 and child["section"]["hole_diameter_mm"] == 10.0
    assert download(client, first)[0] == root["assets"]
    client.reject("POST", f"/v1/attempts/{first_attempt['id']}/events", {
        "input_revision": 1, "message": "late source tool event",
    }, "stale_attempt")
    assert client.request("GET", path + "/previews") == [first, second]
    assert client.request("GET", "/v1/releases")["items"] == client.request("GET", "/v1/print-queue")["items"] == []
    return {"input": PROMPT, "patch": PATCH, "root": root, "child": child,
            "rejections": ["source_project_intent", "source_project_dimensions", "source_project_not_empty",
                           "stale_attempt"], "history_root_unchanged": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    parser.add_argument("--image", required=True)
    parser.add_argument("--source-agent-image")
    parser.add_argument("--socket", default="/var/run/docker.sock")
    parser.add_argument("--runtime-note", default="Local release image on rootless Docker")
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    disabled = ManagedContract(methodName="runTest")
    try:
        disabled.setUp()
        session = disabled.session()
        disabled.reject("POST", f"/v1/sessions/{session['id']}/source-projects",
                        {"expected_input_revision": 0, "text": PROMPT}, "source_edit_disabled", status=503)
    finally:
        disabled.doCleanups()
    client = ManagedContract(methodName="runTest")
    client.api_args = ("--docker-socket", args.socket, "--agent-image", args.image,
                       "--scripted-replay", "--cad-python", sys.executable)
    if args.source_agent_image:
        client.api_args += ("--source-agent-image", args.source_agent_image)
    try:
        client.setUp()
        evidence = verify(client)
        evidence["non_managed_request"] = "503 source_edit_disabled"
        evidence["runtime_note"] = args.runtime_note
        args.evidence.write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + "\n")
        print("Empty session, two Git commits, two exact sections verified")
    except Exception:
        if hasattr(client, "api_log"):
            print(client.api_log.read_text(errors="replace"), file=sys.stderr)
        raise
    finally:
        client.doCleanups()


if __name__ == "__main__":
    main()

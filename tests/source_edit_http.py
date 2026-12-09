#!/usr/bin/env python3
"""Exercise versioned source tools, real kernel exports and two Git-linked edits."""
import argparse
from difflib import unified_diff
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from managed_agent_http import ManagedContract, wait_for


# Check isolation inside the very module that contributes the first real geometry change.
FEATURES = """import os
from pathlib import Path
import socket

assert os.geteuid() == 65532
assert {name for _, name in socket.if_nameindex()} == {"lo"}
assert not Path("/run/marker-agent.sock").exists()
assert not Path("/var/run/docker.sock").exists()
assert not Path("/work").exists()
assert os.statvfs("/app").f_flag & os.ST_RDONLY

RECESS_DEPTH_MM = 2.35
"""


def verify(client, owned):
    def get(path):
        return client.request("GET", path)

    session = client.session()
    root = f"/v1/sessions/{session['id']}"

    def seed(variant, base=None):
        attempt = client.start(session, get(root)["input_revision"], base)
        preview = client.fake(attempt, variant=variant)
        client.request("POST", f"/v1/attempts/{attempt['id']}/finish", {
            "input_revision": attempt["input_revision"], "outcome": "completed",
        })
        return preview

    a = seed("v1")
    base = seed("v2", a["id"])

    def version(preview):
        return get(f"/v1/previews/{preview['id']}/source-version")["source"]

    def file(preview, path):
        return client.request("GET", f"/v1/previews/{preview['id']}/artifacts/source/{path}", raw=True)

    def start(base, edits):
        revision = get(root)["input_revision"]
        request = Request(client.url + root + "/source-edits",
                          json.dumps({"base_preview_id": base["id"], "expected_input_revision": revision,
                                      "edits": edits}).encode(), {"Content-Type": "application/json"}, method="POST")

        def accepted():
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

        attempt = wait_for("Agent slot to become ready for a source edit", accepted, seconds=40)
        owned.add(f"marker-agent-{attempt['id']}")
        assert attempt["input_revision"] == revision + 1 and attempt["base_preview_id"] == base["id"]
        assert json.loads(attempt["goal"])["source_commit_id"] == version(base)["source_commit_id"]
        first, *_ = [event for event in get(root + "/events") if event["attempt_id"] == attempt["id"]]
        assert first == attempt["acceptance_event"] and first["kind"] == "attempt_started"
        return attempt

    def finish(attempt, expected="completed"):
        def observe():
            row = get(f"/v1/attempts/{attempt['id']}")
            assert row["state"] in (expected, "running"), row
            return row if row["state"] == expected else None

        wait_for(f"source edit to reach {expected}", observe)
        if expected != "completed":
            return
        preview = get(f"/v1/previews/{get(root)['current_preview_id']}")
        assert preview["attempt_id"] == attempt["id"] and preview["input_revision"] == attempt["input_revision"]
        assert preview["base_preview_id"] == attempt["base_preview_id"]
        return preview

    def replace(before, after):
        return {"kind": "replace", "path": "model.py", "before": before, "after": after}

    def dimensions(preview):
        def section(y):
            result = client.request("POST", f"/v1/previews/{preview['id']}/cad-review", {
                "operation": "section", "section_id": f"source-y{y}", "revision": 0,
                "origin_mm": [0, y, 0], "normal": [0, -1, 0],
            })
            assert result["cad_identity"] == preview["cad_identity"]
            assert result["result"]["status"] == "intersected"
            assert result["result"]["plane"]["coordinate_system"] == "right-handed CAD XYZ"
            return result["result"]["edges"]

        def wall(edges, x, y):
            edge, = (edge for edge in edges if edge["geometry_type"] == "LINE"
                     and all(math.isclose(ax, x, abs_tol=1e-7) and math.isclose(ay, y, abs_tol=1e-7)
                             for ax, ay, _ in (edge["start_mm"], edge["end_mm"])))
            return edge["length_mm"]

        depth = wall(section(18), 21.5, 18)
        opening = section(0)
        radii = [x for x in (12, 13) if any(
            edge["geometry_type"] == "LINE" and all(math.isclose(ax, x, abs_tol=1e-7)
                                                   for ax, _, _ in (edge["start_mm"], edge["end_mm"]))
            for edge in opening)]
        radius, = radii
        assert math.isclose(wall(opening, radius, 0), 6, abs_tol=1e-7)
        return round(depth, 6), radius

    def evidence(old, new, attempt, changed):
        origin, result = version(old), version(new)
        assert result["parent_commit_id"] == origin["source_commit_id"]
        assert result["source_commit_id"] == new["source_commit_id"]
        sources = lambda record: {item["name"]: item["sha256"] for item in record["files"]
                                  if item["name"].startswith("source/") and item["name"].endswith(".py")}
        previous, current = sources(origin), sources(result)
        assert changed == {name for name in previous.keys() | current.keys()
                           if previous.get(name) != current.get(name)}
        patches = {}
        for path in sorted(changed):
            content = file(new, path.removeprefix("source/"))
            old_content = file(old, path.removeprefix("source/")) if path in previous else b""
            assert hashlib.sha256(content).hexdigest() == current[path]
            patches[path] = "".join(unified_diff(old_content.decode().splitlines(keepends=True),
                                                 content.decode().splitlines(keepends=True),
                                                 path if path in previous else "/dev/null", path))
        assets = {}
        for name, content_type in (("model.glb", "model/gltf-binary"), ("model.stl", "model/stl")):
            body = client.request("GET", f"/v1/previews/{new['id']}/{name}", raw=True, media_type=content_type)
            entry, = (item for item in new["snapshot"]["artifacts"] if item["name"] == name)
            assert len(body) == entry["byte_length"] and hashlib.sha256(body).hexdigest() == entry["sha256"]
            if name.endswith(".glb"):
                assert body.startswith(b"glTF")
            else:
                assert int.from_bytes(body[80:84], "little") * 50 + 84 == len(body)
            assets[name] = entry["sha256"]
        depth, radius = dimensions(new)
        return {"receipt_event": attempt["acceptance_event"]["id"], "patches": patches,
                "chosen_base_preview": old["id"], "parent_source_commit": origin["source_commit_id"],
                "candidate_preview": new["id"], "source_commit": result["source_commit_id"],
                "cad_identity": new["cad_identity"], "assets": assets,
                "section_depth_mm": depth, "section_opening_radius_mm": radius}

    branch = '        if [x, y] == p["edited_hole"] and recess == "flat":\n'
    cylinder = '            pocket = cq.Solid.makeCylinder(p["recess_radius"], p["recess_depth"], origin)'
    first = start(base, [
        {"kind": "create", "path": "features.py", "text": FEATURES},
        replace(branch + cylinder, branch
                + '            from .features import RECESS_DEPTH_MM\n'
                + '            origin = (x, y, p["thickness"] - RECESS_DEPTH_MM)\n'
                + cylinder.replace('p["recess_depth"]', 'RECESS_DEPTH_MM')),
    ])
    p1 = finish(first)
    e1 = evidence(base, p1, first, {"source/features.py", "source/model.py"})
    assert (e1["section_depth_mm"], e1["section_opening_radius_mm"]) == (2.35, 13)

    # A newer, unrelated preview is current. Round two selects p1 explicitly.
    alternate = seed("v1")
    assert get(root)["current_preview_id"] == alternate["id"]
    second = start(p1, [replace('"fan_opening_radius": 13.0,', '"fan_opening_radius": 12.0,')])
    p2 = finish(second)
    e2 = evidence(p1, p2, second, {"source/model.py"})
    assert (e2["section_depth_mm"], e2["section_opening_radius_mm"]) == (2.35, 12)
    assert file(p1, "features.py") == file(p2, "features.py") == FEATURES.encode()
    assert get(f"/v1/previews/{p1['id']}") == p1 and get(f"/v1/previews/{base['id']}") == base

    current = get(root)
    invalid = client.request("POST", root + "/source-edits", {
        "base_preview_id": p2["id"], "expected_input_revision": current["input_revision"],
        "edits": [{"kind": "create", "path": "../bad.py", "text": "pass"}],
    }, expected=422)
    assert get(root) == current
    conflict = start(p2, [replace("import", "from")])  # More than one match in model.py.
    finish(conflict, "failed")
    failure = start(p2, [replace("from .features import RECESS_DEPTH_MM",
                                 'raise ValueError("acceptance: source does not build")')])
    finish(failure, "failed")
    assert get(root)["current_preview_id"] == p2["id"]
    assert get(root + "/previews") == [a, base, p1, alternate, p2]
    assert get("/v1/releases")["items"] == get("/v1/print-queue")["items"] == []
    return {"status": "passed", "entry": "managed Agent and separate rootless CAD runner",
            "historical_base_selected_over_current": alternate["id"], "rounds": [e1, e2],
            "negative_cases": {"invalid_path": invalid["error"]["code"], "ambiguous_patch": "failed",
                               "invalid_cad_source": "failed", "preserved_preview": p2["id"]},
            "releases_and_print_queue_empty": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--source-agent-image")
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--runtime-note", help="Record a test environment adaptation in the evidence")
    args = parser.parse_args()
    client = ManagedContract(methodName="runTest")
    client.api_args = ("--docker-socket", args.socket, "--agent-image", args.image,
                       "--scripted-replay", "--cad-python", sys.executable)
    if args.source_agent_image:
        client.api_args += ("--source-agent-image", args.source_agent_image)
    owned = set()
    try:
        client.setUp()
        result = verify(client, owned)
        if args.runtime_note:
            result["runtime_note"] = args.runtime_note
        report = json.dumps(result, indent=2, ensure_ascii=False) + "\n"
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

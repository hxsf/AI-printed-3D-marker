#!/usr/bin/env python3
"""Two public parts, two source commits, archived pose/shape and shared region sections."""
import argparse
import base64
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys

os.environ.pop("OPENAI_API_KEY", None)
sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import cadquery as cq
import http_contract
from cad_samples.multipart_pose_fixture.__main__ import build
from cad_samples.snapshot import load_snapshot

spec = importlib.util.spec_from_file_location("archive_multipart", ROOT / "web/scripts/seed-multipart.py")
seed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seed)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


class Client(http_contract.HttpContract):
    request_timeout = 75

    def start_api(self):
        self.api_log = Path(self.temp.name) / "api.stderr"
        with self.api_log.open("a") as output:
            self.api_stderr = output
            super().start_api()

    def request(self, method, path, body=None, **kwargs):
        result = super().request(method, path, body, **kwargs)
        record = {"method": method, "path": path, "status": kwargs.get("expected", 200)}
        if body is not None:
            record["request"] = body
        if isinstance(result, bytes):
            record["response"] = {"byte_length": len(result), "sha256": sha(result)}
        else:
            record["response"] = result
        self.transcript.append(record)
        return result


def download(client, preview, output):
    files = {}
    for artifact in preview["snapshot"]["artifacts"]:
        data = client.request("GET", artifact["download_url"], raw=True)
        assert sha(data) == artifact["sha256"] and len(data) == artifact["byte_length"]
        files[artifact["name"]] = data
        path = output / artifact["name"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return files


def verify(client, output):
    fixture = Path(client.temp.name) / "public-fixture"
    pair = build(fixture)
    sid, old = seed.archive(client.url, seed.prepare(fixture / "v1/snapshot", fixture / "v1/source"))
    _, new = seed.archive(client.url, seed.prepare(fixture / "v2/snapshot", fixture / "v2/source"), sid, old["id"])
    old_files = download(client, old, output / "archives/before")
    new_files = download(client, new, output / "archives/after")
    report_bytes = new_files["comparison/parts.json"]
    report = json.loads(report_bytes)
    assert report["comparison_id"] == pair["comparison_id"]
    assert report["before"] == old["cad_identity"] and report["after"] == new["cad_identity"]
    assert json.loads(old_files["geometry-index.json"])["parts"] == ["pose-block", "bored-plate"]
    assert json.loads(new_files["geometry-index.json"])["parts"] == ["bored-plate", "pose-block"]
    parts = {part["part_id"]: part for part in report["parts"]}
    moved, changed = parts["pose-block"], parts["bored-plate"]
    assert moved["pairing_status"] == changed["pairing_status"] == "paired"
    assert moved["classification"] == "placement_changed"
    assert moved["shape_changed"] is False and moved["placement_changed"] is True
    assert moved["regions"] == {"removed": None, "added": None}
    assert changed["classification"] == "shape_changed"
    assert changed["shape_changed"] is True and changed["placement_changed"] is False
    region = changed["regions"]["removed"]
    assert changed["regions"]["added"] is None
    expected_volume = math.pi * (4.5**2 - 4**2) * 5
    assert math.isclose(region["volume_mm3"], expected_volume, abs_tol=1e-7)
    _, _, old_shape = load_snapshot(fixture / "v1/snapshot")
    _, _, new_shape = load_snapshot(fixture / "v2/snapshot")
    # This would fail if world-space subtraction were mistaken for a shape edit.
    old_block, new_block = old_shape.Solids()[0], new_shape.Solids()[1]
    world_removed = sum(s.Volume() for s in old_block.cut(new_block).Solids())
    assert world_removed > 600
    assert sum(s.Volume() for s in old_block.located(cq.Location()).cut(
        new_block.located(cq.Location())).Solids()) < 1e-7

    glb = new_files["comparison/" + region["glb"]]
    assert glb[:4] == b"glTF" and struct.unpack_from("<I", glb, 8)[0] == len(glb)
    length = struct.unpack_from("<I", glb, 12)[0]
    glb_doc = json.loads(glb[20:20 + length])
    glb_identity = glb_doc["asset"]["extras"]["identity"]
    assert glb_identity == {"kind": "part-comparison-region", "comparison_id": report["comparison_id"],
                            "part_id": "bored-plate", "side": "removed",
                            "before_preview_id": old["cad_identity"]["preview_id"],
                            "after_preview_id": new["cad_identity"]["preview_id"]}
    assert glb_doc["nodes"] and glb_doc["meshes"]
    region_brep = output / "archives/after/comparison" / region["brep"]
    solid = cq.Shape.importBrep(str(region_brep))
    assert solid.isValid() and math.isclose(solid.Volume(), expected_volume, abs_tol=1e-7)

    versions = [client.request("GET", f"/v1/previews/{p['id']}/source-version")["source"] for p in (old, new)]
    assert versions[0]["parent_commit_id"] is None
    assert versions[1]["parent_commit_id"] == versions[0]["source_commit_id"]
    assert versions[0]["source_commit_id"] != versions[1]["source_commit_id"]
    git_dir = client.data_dir / "model-sources" / (versions[0]["model_uid"] + ".git")
    for version, files in zip(versions, (old_files, new_files)):
        frozen_source = subprocess.check_output(["git", "--git-dir", str(git_dir), "show",
                                                version["source_commit_id"] + ":source/model.py"])
        assert frozen_source == files["source/model.py"]
    assert old_files["source/model.py"] != new_files["source/model.py"]

    # Delete the producer's mutable files before kernel/API queries.
    shutil.rmtree(fixture)
    body = {"operation": "comparison_section", "comparison_id": report["comparison_id"],
            "part_id": "bored-plate", "side": "removed", "section_id": "same-region-as-3d",
            "revision": 7, "origin_mm": [20, 0, 2.5], "normal": [0, 0, 1]}
    route = f"/v1/previews/{new['id']}/cad-review"
    cut = client.request("POST", route, body)["result"]
    assert cut["identity"] == new["cad_identity"] and cut["status"] == "intersected"
    assert cut["comparison"] == {"comparison_id": report["comparison_id"], "part_id": "bored-plate", "side": "removed",
                                  "report_sha256": sha(report_bytes), "region_sha256": sha(region_brep.read_bytes()),
                                  "before": report["before"], "after": report["after"]}
    assert sorted(round(edge["radius_mm"], 8) for edge in cut["edges"]) == [4.0, 4.5]
    exact = base64.b64decode(cut["brep"]["data_base64"], validate=True)
    assert sha(exact) == cut["brep"]["sha256"] and len(exact) == cut["brep"]["byte_length"]
    (output / "region-section.brep").write_bytes(exact)
    section = cq.Shape.importBrep(str(output / "region-section.brep"))
    assert len(section.Edges()) == 2 and all(edge.geomType() == "CIRCLE" for edge in section.Edges())
    write(output / "region-section.json", cut)
    # The existing full-model section still reads the same two archived assemblies.
    ordinary = {key: body[key] for key in ("section_id", "revision", "origin_mm", "normal")}
    ordinary["operation"] = "section"
    radii = []
    for preview in (old, new):
        result = client.request("POST", f"/v1/previews/{preview['id']}/cad-review", ordinary)["result"]
        circles = [edge["radius_mm"] for edge in result["edges"] if edge["geometry_type"] == "CIRCLE"]
        assert len(circles) == 1
        radii.extend(circles)
    assert radii == [4.0, 4.5]

    failures = []
    for mutation in ({"comparison_id": "different-pair"}, {"part_id": "unknown"},
                     {"part_id": "pose-block"}, {"side": "added"}, {"side": "../removed"}):
        response = client.request("POST", route, {**body, **mutation}, expected=422)
        assert response["section_id"] == body["section_id"] and response["revision"] == body["revision"]
        failures.append(response["error"])
    client.request("POST", f"/v1/previews/{old['id']}/cad-review", body, expected=422)

    client.stop(client.api)
    client.start_api()
    assert client.request("GET", f"/v1/previews/{new['id']}/artifacts/comparison/parts.json", raw=True) == report_bytes
    assert client.request("POST", route, body)["result"] == cut
    for preview, version, files in zip((old, new), versions, (old_files, new_files)):
        assert client.request("GET", f"/v1/previews/{preview['id']}/source-version")["source"] == version
        for artifact in preview["snapshot"]["artifacts"]:
            assert client.request("GET", artifact["download_url"], raw=True) == files[artifact["name"]]
    assert len(client.request("GET", f"/v1/sessions/{sid}/previews")) == 2
    return {"status": "passed", "session_id": sid, "before_preview_id": old["id"], "after_preview_id": new["id"],
            "source_versions": versions, "comparison_id": report["comparison_id"],
            "classifications": {p: row["classification"] for p, row in parts.items()},
            "changed_hole_removed_mm3": region["volume_mm3"], "moved_part_world_removed_mm3": world_removed,
            "full_model_hole_radii_mm": radii, "shared_region_section_binding": cut["comparison"],
            "rejected_requests": failures, "restart_and_all_archive_bytes_unchanged": True,
            "producer_files_removed_before_queries": True, "part_order_reversed": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    http_contract.BIN_DIR = args.bin_dir.resolve()
    client = Client(methodName="runTest")
    client.transcript = []
    client.api_args = ("--cad-python", sys.executable)
    result = {"status": "running"}
    try:
        client.setUp()
        result = verify(client, args.output)
    except BaseException as error:
        result = {"status": "failed", "error": repr(error)}
        raise
    finally:
        if hasattr(client, "api_log") and client.api_log.exists():
            (args.output / "api.stderr.log").write_bytes(client.api_log.read_bytes())
        client.doCleanups()
        result["all_test_processes_stopped"] = all(p.poll() is not None for p in client.processes)
        write(args.output / "http.json", client.transcript)
        write(args.output / "result.json", result)
    print("Two archived parts: placement versus hole shape, two commits, shared GLB/BREP section and restart passed")


if __name__ == "__main__":
    main()

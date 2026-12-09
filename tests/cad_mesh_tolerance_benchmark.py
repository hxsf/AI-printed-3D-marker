#!/usr/bin/env python3
"""Try existing-format preview mesh tolerances on the frozen #90 192-hole BREP."""
import argparse
from contextlib import closing
import hashlib
from http.client import HTTPConnection
from importlib.metadata import version
import json
from pathlib import Path
import sqlite3
import struct
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import urlsplit

import cadquery as cq

import http_contract
from cad_samples.generate import export_step
from cad_samples.mesh import export_meshes, read_glb
from cad_samples.model import bbox, describe
from cad_scale_http_limits import encoded, post_raw
from cad_mesh_tolerance_errors import measure_errors
from cad_preview_indexed_benchmark import FIXTURE, positions, verify_stl
from managed_agent_http import ManagedContract


ROOT = Path(__file__).resolve().parents[1]
FROZEN_EVIDENCE = ROOT / "docs/evidence/cad-preview-indexed-benchmark.json"
HTTP_LIMIT = 12 * 1024**2
PROFILES = (
    ("baseline", .05, .12),
    ("linear_only", .10, .12),
    ("angle_024", .05, .24),
    ("angle_028", .05, .28),
    ("angle_032", .05, .32),
    ("combined", .10, .32),
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()


def info(data):
    return {"bytes": len(data), "sha256": sha(data)}


def freeze(directory):
    record, = [tray for tray in json.loads(FROZEN_EVIDENCE.read_text())["trays"]
               if tray["holes"] == 192]
    source = FIXTURE.read_text().replace("DENSE_HOLES = 84", "DENSE_HOLES = 192", 1)
    project = {"__name__": "public_tray"}
    exec(compile(source, str(FIXTURE), "exec"), project)
    shape = project["make_model"]("dense")
    assert shape.isValid() and len(shape.Solids()) == 1
    brep = directory / "model.brep"
    assert shape.exportBrep(str(brep))
    shape = cq.Shape.importBrep(str(brep))
    step = directory / "model.step"
    # #90 exported 66 holes first; OCCT numbers the STEP PRODUCT name per export.
    export_step(shape, step)
    export_step(shape, step)
    fixed = {name: (directory / name).read_bytes() for name in ("model.brep", "model.step")}
    for name, data in fixed.items():
        assert info(data) == record["frozen_files"][name], f"Does not match #90 frozen {name}"
    sources = {"model.py": source.encode()}
    inventory = {name: info(data) for name, data in sources.items()}
    source_hash = sha(json.dumps(inventory, sort_keys=True).encode())
    sources["inventory.json"] = json_bytes(inventory)
    base = {
        "schema": "cad-sample-snapshot/v1", "base_preview_id": None,
        "units": {"CAD": "mm", "STL": "mm", "GLB": "m"},
        "parameters": {**project["PARAMETERS"], "units": "mm"},
        "kernel": {"cadquery": cq.__version__, "cadquery-ocp": version("cadquery-ocp")},
        "volume_mm3": shape.Volume(), "bbox_mm": bbox(shape),
        "source": {"path": "../source", "sha256": source_hash},
    }
    return brep, fixed, sources, base, record


def build_candidate(root, frozen, profile, linear, angle):
    brep, fixed, sources, base, record = frozen
    settings = {"linear_deflection_mm": linear, "angular_deflection_radians": angle}
    identity = dict(record["cad_identity"])
    identity["preview_id"] = "preview-" + sha(json_bytes([
        "mesh-tolerance-trial/v1", identity, settings, sha(fixed["model.step"]),
    ]))
    shape = cq.Shape.importBrep(str(brep))
    with TemporaryDirectory(dir=root) as path:
        directory = Path(path)
        start = perf_counter()
        mapping = export_meshes(shape, directory, identity, linear, angle)
        mesh_seconds = perf_counter() - start
        shape = cq.Shape.importBrep(str(brep))
        start = perf_counter()
        index = {"schema": "cad-geometry-index/v1", "identity": identity, "units": "mm",
                 "coordinate_system": "right-handed CAD XYZ"}
        for kind, elements in (("face", shape.Faces()), ("edge", shape.Edges())):
            key = kind + "s"
            index[key] = []
            for ordinal, element in enumerate(elements, 1):
                element_id = f"{kind}-{ordinal:04d}"
                index[key].append({
                    "element_id": element_id, "ordinal": ordinal,
                    "reference": {**identity, "kind": kind, "element_id": element_id},
                    "description": describe(element, kind), **mapping[key][element_id],
                })
        geometry_index = json_bytes(index)
        index_seconds = perf_counter() - start
        assets = {**fixed, "geometry-index.json": geometry_index,
                  **{name: (directory / name).read_bytes() for name in ("model.stl", "model.glb")}}

        glb = read_glb(directory / "model.glb")
        verify_stl(directory, positions(index, glb))
        errors = measure_errors(shape, index, assets["model.stl"], glb)

    if profile == "baseline":
        assert info(assets["model.stl"]) == record["frozen_files"]["model.stl"]
        for name in ("geometry-index.json", "model.glb"):
            assert len(assets[name]) == record["frozen_files"][name]["bytes"], name
    manifest = {**base, "identity": identity, "meshing": settings,
                "artifacts": {name: info(data) for name, data in assets.items()}}
    manifest_data = json_bytes(manifest)
    records = {**manifest["artifacts"], "manifest.json": info(manifest_data),
               **{f"source/{name}": info(data) for name, data in sources.items()}}
    bundle = {"manifest_base64": encoded(manifest_data),
              "artifacts": {name: encoded(data) for name, data in assets.items()},
              "source_files": {name: encoded(data) for name, data in sources.items()}}
    report = {"profile": profile, **settings, "cad_identity": identity,
              "triangles": struct.unpack_from("<I", assets["model.stl"], 80)[0],
              "faces": len(index["faces"]), "edges": len(index["edges"]),
              "files": records, "decoded_bytes": sum(row["bytes"] for row in records.values()),
              "export_s": {"stl_glb": mesh_seconds, "geometry_index": index_seconds},
              "stl_triangle_ranges_match_glb": True, "errors": errors}
    return report, bundle


def submit(client, endpoint, body):
    if len(body) <= HTTP_LIMIT:
        status, result = post_raw(client, endpoint, body)
        return status, result, len(body)
    # Feed the actual body through the extractor's first rejected byte, then read
    # the response. Sending the remaining bytes races the server closing the socket.
    transmitted = HTTP_LIMIT + 1
    connection = HTTPConnection(urlsplit(client.url).netloc, timeout=60)
    try:
        connection.putrequest("POST", endpoint)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(len(body)))
        connection.endheaders()
        connection.send(memoryview(body)[:transmitted])
        with connection.getresponse() as response:
            assert response.status == 413
            return response.status, json.load(response), transmitted
    finally:
        connection.close()


def try_archive(row, bundle):
    client = ManagedContract(methodName="runTest")
    client.api_args = ("--cad-python", sys.executable)
    try:
        client.setUp()
        session = client.session()
        root = f"/v1/sessions/{session['id']}"
        attempt = client.start(session, 0)
        post = json.dumps({"input_revision": attempt["input_revision"],
                           "snapshot": bundle, "complete": True}).encode()
        start = perf_counter()
        status, result, transmitted = submit(client, f"/v1/attempts/{attempt['id']}/previews", post)
        report = {"request_body_bytes": len(post), "transmitted_body_bytes": transmitted,
                  "status": status, "round_trip_s": perf_counter() - start}
        pressure = []
        for name, item in row["files"].items():
            cap = {"model.stl": 2, "model.glb": 4, "geometry-index.json": 1}.get(name)
            if cap and item["bytes"] > cap * 1024**2:
                pressure.append(f"{name} > {cap} MiB")
        if row["decoded_bytes"] > 8 * 1024**2:
            pressure.append("decoded total > 8 MiB")
        if len(post) > HTTP_LIMIT:
            pressure.append("HTTP body > 12 MiB")
        report["measured_limits_exceeded"] = pressure
        if status != 201:
            assert status in (413, 422), result
            assert client.request("GET", root)["current_preview_id"] is None
            assert client.request("GET", root + "/previews") == []
            report["error"] = result["error"]
            return report
        assert not pressure
        candidate = f"/v1/previews/{result['id']}"
        assets = {asset["name"]: asset for asset in result["snapshot"]["artifacts"]}
        assert assets.keys() == row["files"].keys()
        for name, asset in assets.items():
            returned = client.request("GET", asset["download_url"], raw=True)
            assert info(returned) == row["files"][name]
        assert client.request("GET", root)["current_preview_id"] == result["id"]
        assert result["cad_identity"] == row["cad_identity"]
        assert result["source_commit_id"]
        # Leave room on the local test volume for CAD Review's extracted copy.
        # Checkpoint only this isolated store, after measuring and verifying archive.
        with closing(sqlite3.connect(client.data_dir / "state.sqlite3")) as db:
            assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        section = client.request("POST", candidate + "/cad-review", {
            "operation": "section", "section_id": "tolerance-trial", "revision": 0,
            "origin_mm": [0, -70, 0], "normal": [0, -1, 0],
        })["result"]
        assert section["status"] == "intersected"
        report.update({"archived_preview_id": result["id"], "source_commit_id": result["source_commit_id"],
                       "frozen_exact_section_brep": section["brep"]["sha256"]})
        return report
    except Exception:
        if client.api_log.is_file():
            print(client.api_log.read_text(errors="replace"), file=sys.stderr)
        raise
    finally:
        client.doCleanups()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    with TemporaryDirectory(prefix="cad-mesh-tolerance-") as path:
        root = Path(path)
        frozen = freeze(root)
        report = {"benchmark": "local v1 preview candidates, no formal publication or slicing",
                  "reference": "#90 frozen 192-hole tray", "kernel": frozen[3]["kernel"],
                  "reference_identity": frozen[-1]["cad_identity"],
                  "reference_brep": frozen[-1]["frozen_files"]["model.brep"],
                  "reference_step": frozen[-1]["frozen_files"]["model.step"], "profiles": []}
        exact = set()
        for profile, linear, angle in PROFILES:
            row, bundle = build_candidate(root, frozen, profile, linear, angle)
            row["http"] = try_archive(row, bundle)
            del bundle
            if row["http"]["status"] == 201:
                exact.add(row["http"]["frozen_exact_section_brep"])
            report["profiles"].append(row)
            print(profile, row["triangles"], row["decoded_bytes"], row["http"]["status"], flush=True)
        original_section = frozen[-1]["exact_section"]["files"]["section.brep"]["sha256"]
        assert exact == {original_section}
        report["reference_section_brep_sha256"] = original_section
        report["successful_sections_match_original"] = bool(exact)
        assert all(info((root / name).read_bytes()) == info(data) for name, data in frozen[1].items())
        args.evidence.write_bytes(json_bytes(report))


if __name__ == "__main__":
    main()

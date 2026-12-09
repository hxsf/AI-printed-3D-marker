#!/usr/bin/env python3
"""Benchmark the #87 managed source path on a public single solid."""
import argparse
import base64
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError

import http_contract
from cad_scale_http_limits import file_sizes, verify as verify_limits
from managed_agent_http import ManagedContract, wait_for

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/cad_scale_tray.py"


def docker_proxy():
    """Forward Docker calls, saving stderr only for the benchmark CAD worker."""
    args = sys.argv[1:]
    real = os.environ["CAD_SCALE_DOCKER"]
    if args[2:5] == ["start", "--attach", "--interactive"] and args[5].startswith("marker-cad-source-"):
        with open(os.environ["CAD_SCALE_RUNNER_LOG"], "a") as log:
            raise SystemExit(subprocess.run([real, *args], stderr=log).returncode)
    os.execv(real, [real, *args])


@contextmanager
def instrumented_docker(directory, real):
    wrapper = directory / "docker"
    wrapper.symlink_to(Path(__file__).resolve())
    values = {"PATH": f"{directory}:{os.environ['PATH']}", "CAD_SCALE_DOCKER": real,
              "CAD_SCALE_RUNNER_LOG": str(directory / "runner.log")}
    original = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield Path(values["CAD_SCALE_RUNNER_LOG"])
    finally:
        for key, value in original.items():
            if value is None:
                del os.environ[key]
            else:
                os.environ[key] = value


def build_seed(variant, source):
    # The production runner supplies the CAD, mesh and index. An import starts a fresh API lineage.
    from cad_scale_runner_probe import measure
    import uuid

    job = {"base_identity": {"model_uid": "public-scale-tray", "part_id": "tray", "version": variant,
                             "preview_id": str(uuid.uuid4()), "geometry_sha256": "0" * 64},
           "files": {"model.py": source}}
    with TemporaryDirectory(prefix="cad-scale-seed-") as directory:
        previous_path = sys.path.copy()
        try:
            snapshot, seconds = measure(Path(directory), job)
        finally:
            sys.path[:] = previous_path
            for name in list(sys.modules):
                if name == "cad_project" or name.startswith("cad_project."):
                    del sys.modules[name]
    manifest = json.loads(base64.b64decode(snapshot["manifest_base64"]))
    manifest["base_preview_id"] = None
    snapshot["manifest_base64"] = base64.b64encode(json.dumps(manifest, sort_keys=True).encode()).decode()
    return snapshot, seconds


def run_case(client, profile_log, variant, rounds):
    source = FIXTURE.read_text()
    payload, seed_cost = build_seed(variant, source)
    session = client.session()
    root = f"/v1/sessions/{session['id']}"
    seed = client.start(session, 0)
    original = client.request("POST", f"/v1/attempts/{seed['id']}/previews", {
        "input_revision": seed["input_revision"], "snapshot": payload, "complete": True,
    }, expected=201)
    preview = original
    seed_index = json.loads(base64.b64decode(payload["artifacts"]["geometry-index.json"]))
    seed_facts = {"preview": original["id"], "source_commit": original["source_commit_id"],
                  "asset_bytes": file_sizes(payload), "faces": len(seed_index["faces"]),
                  "edges": len(seed_index["edges"]), "seconds": seed_cost}
    del payload

    def get(path):
        return client.request("GET", path)

    def runner_lines():
        return profile_log.read_text().splitlines() if profile_log.exists() else []

    def start_edit(before, after):
        start = time.perf_counter()
        revision = get(root)["input_revision"]
        body = {"expected_input_revision": revision, "base_preview_id": preview["id"],
                "edits": [{"kind": "replace", "path": "model.py", "before": before, "after": after}]}
        end = time.monotonic() + 45
        while True:
            try:
                return client.request("POST", root + "/source-edits", body, expected=201), start
            except AssertionError as error:
                if "agent_busy" not in str(error) or time.monotonic() >= end:
                    raise
                time.sleep(0.1)

    def archive_timings(aid):
        for row in client.api_log.read_text().splitlines():
            fields = row.split()
            if fields[:2] == ["CAD_SCALE_API", aid]:
                return {"validation": float(fields[2]), "archive": float(fields[3])}
        return None

    def exact_dimensions(candidate, diameter, rib):
        path = f"/v1/previews/{candidate['id']}/cad-review"

        def edges(origin, normal):
            result = client.request("POST", path, {
                "operation": "section", "section_id": "scale-section", "revision": 0,
                "origin_mm": origin, "normal": normal,
            })
            assert result["cad_identity"] == candidate["cad_identity"]
            assert result["result"]["status"] == "intersected", result
            return result["result"]["edges"]

        def two_walls(lines, axis, centre, expected_width, min_length):
            found = []
            for sign in (-1, 1):
                wanted = centre + sign * expected_width / 2
                coordinates = [row["start_mm"][axis] for row in lines if row["geometry_type"] == "LINE"
                               and row["length_mm"] >= min_length
                               and all(math.isclose(row[key][axis], wanted, abs_tol=1e-6)
                                       for key in ("start_mm", "end_mm"))]
                assert coordinates, (axis, wanted)
                found.append(coordinates[0])
            return round(found[1] - found[0], 7)

        hole = two_walls(edges([0, -67, 0], [0, -1, 0]), 0, -90, diameter, 4.9)
        rib_width = two_walls(edges([0, 0, 0], [1, 0, 0]), 1, 0, rib, 2)
        return {"hole_diameter": hole, "rib_width": rib_width}

    reports = []
    for before, after, terminal, dimensions in rounds:
        first_log = len(runner_lines())
        attempt, started = start_edit(before, after)
        api_path = f"/v1/attempts/{attempt['id']}"
        while True:
            current = get(api_path)
            if current["state"] != "running":
                break
            if time.perf_counter() - started > 150:
                raise RuntimeError(f"Timed out waiting for {variant} scale edit")
            time.sleep(0.05)
        wall = time.perf_counter() - started
        assert current["state"] == terminal, (variant, current, client.api_log.read_text())
        trace = runner_lines()[first_log:]
        runner, = [json.loads(line.removeprefix("CAD_SCALE_RUNNER ")) for line in trace
                   if line.startswith("CAD_SCALE_RUNNER ")]
        wire = [float(line.split()[1]) for line in trace if line.startswith("CAD_SCALE_WIRE ")]
        if wire:
            runner["seconds"]["stdout_json"] = wire[0]
        report = {"patch": {"before": before, "after": after},
                  "receipt_event": attempt["acceptance_event"]["id"], "attempt": attempt["id"],
                  "state": terminal, "seconds_submit_to_terminal_poll": wall, "runner": runner}
        current_preview = get(root)["current_preview_id"]
        source_after = source.replace(before, after, 1)
        if terminal == "completed":
            candidate = get(f"/v1/previews/{current_preview}")
            assert candidate["base_preview_id"] == preview["id"] and candidate["attempt_id"] == attempt["id"]
            version = get(f"/v1/previews/{current_preview}/source-version")["source"]
            assert version["parent_commit_id"] == preview["source_commit_id"]
            assert client.request("GET", f"/v1/previews/{current_preview}/artifacts/source/model.py",
                                  raw=True) == source_after.encode()
            actual = {}
            for asset in candidate["snapshot"]["artifacts"]:
                payload = client.request("GET", asset["download_url"], raw=True)
                assert len(payload) == asset["byte_length"]
                assert hashlib.sha256(payload).hexdigest() == asset["sha256"]
                actual[asset["name"]] = len(payload)
            for name, length in runner["artifacts_bytes"].items():
                assert actual[name] == length
            phases = wait_for("archive timers from the instrumented API",
                              lambda: archive_timings(attempt["id"]), seconds=5)
            report.update({"assets_bytes": actual, "decoded_bytes": sum(actual.values()),
                           "api_seconds": phases, "preview": current_preview,
                           "source_commit": candidate["source_commit_id"],
                           "parent_commit": version["parent_commit_id"],
                           "exact_dimensions_mm": exact_dimensions(candidate, *dimensions)})
            source, preview = source_after, candidate
        else:
            assert current_preview == preview["id"] and archive_timings(attempt["id"]) is None
            def failed_log():
                return next((line for line in client.api_log.read_text().splitlines()
                             if f"marker-agent-{attempt['id']} exited" in line), None)

            diagnostic = wait_for("failed Agent exit", failed_log, seconds=12)
            assert runner["runner_stdout_bytes"] > 12 * 1024 * 1024 and not wire
            assert '"code":"source_build_failed"' in diagnostic
            report.update({"preserved_preview": current_preview,
                           "api_diagnostic": diagnostic, "api_seconds": None})
        reports.append(report)
    return {"seed": seed_facts, "rounds": reports}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--image", required=True, help="Release with benchmark runner probe as __main__.py")
    parser.add_argument("--source-agent-image", required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--runtime-note", default="Rootless Docker, release CAD runtime")
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    real = shutil.which("docker")
    assert real
    with TemporaryDirectory(prefix="cad-scale-docker-") as hooks, instrumented_docker(Path(hooks), real) as log:
        def isolated_case(variant, rounds):
            client = ManagedContract(methodName="runTest")
            client.api_args = ("--docker-socket", args.socket, "--agent-image", args.image,
                               "--source-agent-image", args.source_agent_image, "--scripted-replay",
                               "--cad-python", sys.executable)
            try:
                client.setUp()
                return run_case(client, log, variant, rounds)
            except Exception:
                print(client.api_log.read_text(errors="replace"), file=sys.stderr)
                if log.exists():
                    print(log.read_text(errors="replace"), file=sys.stderr)
                raise
            finally:
                client.doCleanups()

        ordinary = isolated_case("ordinary", [
            ('"hole_diameter": 5.2', '"hole_diameter": 5.6', "completed", (5.6, 4.0)),
            ('"rib_width": 4.0', '"rib_width": 4.5', "completed", (5.6, 4.5)),
        ])
        dense = isolated_case("dense", [
            ("DENSE_HOLES = 84", "DENSE_HOLES = 192", "failed", None),
        ])
    report = {"fixture": "public synthetic rounded perforated tray", "ordinary": ordinary, "dense": dense,
              "runtime_note": args.runtime_note}
    progress = args.evidence.with_suffix(".partial.json")
    progress.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    report["http_limits"] = verify_limits(build_seed)
    args.evidence.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    progress.unlink()


if __name__ == "__main__":
    if Path(sys.argv[0]).name == "docker":
        docker_proxy()
    else:
        main()

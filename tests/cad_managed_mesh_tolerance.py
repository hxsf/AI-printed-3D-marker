#!/usr/bin/env python3
"""Exercise both 192-hole mesh profiles through the real managed source edit."""
import argparse
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

import http_contract
from cad_mesh_tolerance_benchmark import info
from cad_source_scale_benchmark import FIXTURE, build_seed, instrumented_docker
from managed_agent_http import ManagedContract, wait_for
from source_dialogue_http import COMPACT_MESH, verify as verify_dialogue


ROOT = Path(__file__).resolve().parents[1]
PATCH = {"kind": "replace", "path": "model.py",
         "before": "DENSE_HOLES = 84", "after": "DENSE_HOLES = 192"}
STDOUT_CAP = 12 * 1024**2
INDEX_CAP = 1024**2


def build_images(docker, directory, base, coordinator, agent_binary, tags):
    runner = (ROOT / "cad_samples/source_runner/__main__.py").read_bytes()
    context = directory / "image-context"
    context.mkdir()
    shutil.copyfile(ROOT / "tests/cad_scale_runner_probe.py", context / "probe.py")
    (context / "Dockerfile").write_text(
        "ARG BASE=scratch\nFROM ${BASE}\n"
        "COPY --chmod=0644 original.py /app/cad_samples/source_runner/original.py\n"
        "COPY --chmod=0644 probe.py /app/cad_samples/source_runner/__main__.py\n"
    )
    (context / "original.py").write_bytes(runner)
    docker("build", "--build-arg", f"BASE={base}", "-t", tags["runner"], str(context))

    # The separate coordinator image runs the same Agent entrypoint in both trials.
    agent_context = directory / "agent-context"
    agent_context.mkdir()
    binary = ""
    if agent_binary:
        shutil.copyfile(agent_binary, agent_context / "cad-agent")
        binary = "COPY --chmod=0755 cad-agent /usr/local/bin/cad-agent\n"
    shutil.copyfile(ROOT / "tests/source_recovery_gate.sh", agent_context / "gate.sh")
    dockerfile = agent_context / "Dockerfile"
    dockerfile.write_text(f"ARG BASE=scratch\nFROM ${{BASE}} AS coordinator\n{binary}"
                          'ENTRYPOINT ["/usr/local/bin/cad-agent"]\n'
                          "FROM coordinator AS recovery\n"
                          "COPY --chmod=0755 gate.sh /usr/local/bin/source-recovery-gate\n"
                          'ENTRYPOINT ["/usr/local/bin/source-recovery-gate"]\n')
    for target in ("coordinator", "recovery"):
        docker("build", "--target", target, "--build-arg", f"BASE={coordinator}",
               "-t", tags[target], str(agent_context))
    return info(runner)


def download(client, preview):
    assets = {}
    contents = {}
    for item in preview["snapshot"]["artifacts"]:
        name = item["name"]
        data = client.request("GET", item["download_url"], raw=True)
        assets[name] = info(data)
        assert assets[name] == {"bytes": item["byte_length"], "sha256": item["sha256"]}, name
        if name in {"manifest.json", "source/model.py", "geometry-index.json"}:
            contents[name] = data
    assert assets.keys() == {"manifest.json", "source/model.py", "source/inventory.json",
                             "model.brep", "model.step", "model.stl", "model.glb", "geometry-index.json"}
    return assets, contents


def count_holes(index):
    def through_hole(face):
        detail = face["description"]
        bounds = detail["bbox_mm"]
        return detail["geometry_type"] == "CYLINDER" and math.isclose(bounds["min"][2], 0, abs_tol=1e-6) and all(
            math.isclose(high - low, size, abs_tol=1e-6)
            for low, high, size in zip(bounds["min"], bounds["max"], [5.2, 5.2, 5.0], strict=True)
        )
    return sum(through_hole(face) for face in index["faces"])


def exact_section(client, candidate):
    result = client.request("POST", f"/v1/previews/{candidate['id']}/cad-review", {
        "operation": "section", "section_id": "managed-mesh-trial", "revision": 0,
        "origin_mm": [0, -70, 0], "normal": [0, -1, 0],
    })
    assert result["cad_identity"] == candidate["cad_identity"]
    section = result["result"]
    assert section["status"] == "intersected"
    walls = []
    for expected_x in (-92.6, -87.4):
        wall = next(edge for edge in section["edges"] if edge["geometry_type"] == "LINE"
                    and math.isclose(edge["length_mm"], 5.0, abs_tol=1e-6)
                    and all(math.isclose(edge[key][0], expected_x, abs_tol=1e-6)
                            for key in ("start_mm", "end_mm")))
        walls.append(wall["start_mm"][0])
    return {"section_brep_sha256": section["brep"]["sha256"], "y_mm": -70.0,
            "wall_x_mm": walls, "hole_diameter_mm": round(walls[1] - walls[0], 7)}


def git_source(client, session, preview, source, parent=None):
    version = client.request("GET", f"/v1/previews/{preview['id']}/source-version")["source"]
    commit = preview["source_commit_id"]
    assert version["parent_commit_id"] == parent
    repo = client.data_dir / "model-sources" / f"{session['model_uid']}.git"

    def git(*args):
        return subprocess.check_output(["git", "--git-dir", str(repo), *args])

    assert git("rev-list", "--parents", "-n", "1", commit).decode().split() == [commit] + ([parent] if parent else [])
    assert git("show", f"{commit}:source/model.py") == source
    if parent:
        names = git("diff", "--name-only", parent, commit, "--", "source/*.py").decode().splitlines()
        assert names == ["source/model.py"]
    return {"commit": commit, "parent_commit": parent, "model_py": info(source)}


def recover_direct(client, docker, owned, path, edit, original, patched):
    def attempt_path(attempt):
        return f"/v1/attempts/{attempt['id']}"

    def at_gate(attempt):
        name = "marker-agent-" + attempt["id"]
        owned.add(name)
        wait_for("direct source edit paused after replaying the patch", lambda: "READY source-patch"
                 in docker("logs", name, capture=True, check=False).stdout.splitlines())
        assert client.request("GET", attempt_path(attempt))["state"] == "running"
        file = Path(attempt["workspace_path"]) / "source-edits/model.py"
        assert file.read_bytes() == patched
        return file

    checkpoint = {"schema": "cad-source-edit-checkpoint/v1", "base_preview_id": original["id"],
                  "source_commit_id": original["source_commit_id"], "meshing": COMPACT_MESH}
    assert edit["checkpoint"] == checkpoint
    old_file = at_gate(edit)
    assert client.request("GET", path)["current_preview_id"] == original["id"]
    tamper = {"input_revision": edit["input_revision"], "checkpoint": {}}
    endpoint = attempt_path(edit) + "/checkpoint"
    client.reject("POST", endpoint, tamper, "bad_input", status=422)
    old_file.write_text("# discard this worktree before recovery\n")
    docker("kill", "--signal", "KILL", "marker-agent-" + edit["id"], capture=True)

    def replacement():
        active = client.request("GET", path)["current_attempt_id"]
        return client.request("GET", f"/v1/attempts/{active}") if active != edit["id"] else None

    new = wait_for("compact source edit replacement", replacement)
    assert new["input_revision"] == edit["input_revision"] + 1
    assert new["goal"] == edit["goal"] and new["checkpoint"] == checkpoint
    assert client.request("GET", attempt_path(edit))["state"] == "superseded"
    client.reject("POST", endpoint, tamper, "stale_attempt")
    new_file = at_gate(new)
    assert new_file != old_file
    assert client.request("GET", path)["current_preview_id"] == original["id"]
    resumed, = [event for event in client.request("GET", path + "/events")
                if event["attempt_id"] == new["id"] and event["kind"] == "attempt_resumed"]
    assert resumed["payload"]["previous_attempt_id"] == edit["id"]
    assert resumed["payload"]["meshing"] == COMPACT_MESH
    fifo = Path(new["workspace_path"]) / "source-recovery.stdin"
    assert fifo.is_fifo()
    fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd, b"\n")
    finally:
        os.close(fd)
    return new, {"original_attempt_id": edit["id"], "resumed_attempt_id": new["id"],
                 "checkpoint": checkpoint, "resumed_event_id": resumed["id"],
                 "late_checkpoint_write": "409 stale_attempt", "restored_source": info(patched)}


def run_trial(client, log, profile, reference, docker, owned):
    source = FIXTURE.read_bytes()
    base, _ = build_seed("dense", source.decode())
    session = client.session()
    path = f"/v1/sessions/{session['id']}"
    seed = client.start(session, 0)
    original = client.request("POST", f"/v1/attempts/{seed['id']}/previews", {
        "input_revision": seed["input_revision"], "snapshot": base, "complete": True,
    }, expected=201)
    del base
    seed_files, contents = download(client, original)
    assert contents["source/model.py"] == source
    assert count_holes(json.loads(contents["geometry-index.json"])) == 84
    seed_git = git_source(client, session, original, source)

    def approve(preview, assets):
        approval = client.request("POST", f"/v1/previews/{preview['id']}/approve", {
            "manifest_sha256": assets["manifest.json"]["sha256"],
        })
        assert approval["manifest_sha256"] == assets["manifest.json"]["sha256"]
        assert approval["model_stl_sha256"] == assets["model.stl"]["sha256"]
        return approval

    seed_approval = approve(original, seed_files)

    previous_log = log.stat().st_size if log.exists() else 0
    started = perf_counter()
    body = {
        "expected_input_revision": client.request("GET", path)["input_revision"],
        "base_preview_id": original["id"], "edits": [PATCH],
    }
    before = client.request("GET", path)
    for invalid in ({"mesh_profile": "automatic"}, {"mesh_profile": "compact", "angular_deflection_radians": 0.9}):
        client.reject("POST", path + "/source-edits", {**body, **invalid}, "bad_input", status=422)
        assert client.request("GET", path) == before
    if profile == "angle_028":
        body["mesh_profile"] = "compact"
    edit = client.request("POST", path + "/source-edits", body, expected=201)
    accepted = edit["acceptance_event"]["id"]
    meshing = COMPACT_MESH if profile == "angle_028" else None
    assert edit["acceptance_event"]["payload"].get("meshing") == meshing
    assert json.loads(edit["goal"]).get("meshing") == meshing
    patched = source.replace(PATCH["before"].encode(), PATCH["after"].encode(), 1)
    owned.add("marker-agent-" + edit["id"])
    recovery = None
    if meshing:
        edit, recovery = recover_direct(client, docker, owned, path, edit, original, patched)
    else:
        assert edit["checkpoint"] is None

    def terminal():
        attempt = client.request("GET", f"/v1/attempts/{edit['id']}")
        return attempt if attempt["state"] != "running" else None

    attempt = wait_for(f"{profile} managed edit", terminal)
    wall = perf_counter() - started
    assert log.exists(), (profile, "CAD runner did not start", attempt)
    with log.open() as trace:
        trace.seek(previous_log)
        runner_lines = trace.read().splitlines()
    runner, = [json.loads(line.removeprefix("CAD_SCALE_RUNNER ")) for line in runner_lines
               if line.startswith("CAD_SCALE_RUNNER ")]
    wire = [float(line.split()[1]) for line in runner_lines if line.startswith("CAD_SCALE_WIRE ")]
    current = client.request("GET", path)["current_preview_id"]
    preview_ids = {preview["id"] for preview in client.request("GET", path + "/previews")}
    saved_original = client.request("GET", f"/v1/previews/{original['id']}")
    assert saved_original["cad_identity"] == original["cad_identity"]
    assert saved_original["source_commit_id"] == seed_git["commit"]
    assert download(client, saved_original)[0] == seed_files
    assert approve(saved_original, seed_files) == seed_approval
    evidence = {"session_id": session["id"], "seed_preview_id": original["id"], "seed_holes": 84,
                "seed_files": seed_files, "seed_git": seed_git, "seed_download_unchanged": True,
                "attempt_id": edit["id"], "acceptance_event_id": accepted,
                "state": attempt["state"], "current_preview_id": current, "preview_ids": sorted(preview_ids),
                "seconds_to_terminal": wall, "runner": runner, "seed_approval": seed_approval,
                "acceptance_meshing": meshing}
    if profile == "default":
        assert attempt["state"] == "failed" and not wire
        assert runner["runner_stdout_bytes"] > STDOUT_CAP
        assert current == original["id"] and preview_ids == {original["id"]}

        def failure():
            return next((line for line in client.api_log.read_text().splitlines()
                         if f"marker-agent-{edit['id']} exited" in line), None)

        diagnostic = wait_for("Agent failure diagnostic", failure, seconds=12)
        assert '"code":"source_build_failed"' in diagnostic, diagnostic
        return {**evidence, "api_diagnostic": diagnostic}

    assert attempt["state"] == "completed" and len(wire) == 1
    assert runner["runner_stdout_bytes"] <= STDOUT_CAP
    assert current != original["id"] and preview_ids == {original["id"], current}
    candidate = client.request("GET", f"/v1/previews/{current}")
    assert candidate["base_preview_id"] == original["id"] and candidate["attempt_id"] == edit["id"]
    files, contents = download(client, candidate)
    assert all(files[name]["bytes"] == value for name, value in runner["artifacts_bytes"].items())
    manifest = json.loads(contents["manifest.json"])
    index = json.loads(contents["geometry-index.json"])
    assert manifest["identity"] == index["identity"] == candidate["cad_identity"]
    assert manifest["meshing"] == COMPACT_MESH
    assert count_holes(index) == 192
    assert files["model.brep"] == reference["reference_brep"]
    assert contents["source/model.py"] == patched
    git = git_source(client, session, candidate, patched, parent=seed_git["commit"])
    section = exact_section(client, candidate)
    assert section["hole_diameter_mm"] == 5.2
    assert section["section_brep_sha256"] == reference["reference_section_brep_sha256"]
    assert client.request("GET", "/v1/releases")["items"] == []
    return {**evidence, "runner_stdout_seconds": wire[0], "manifest_meshing": manifest["meshing"],
            "candidate_holes": 192, "faces": len(index["faces"]), "edges": len(index["edges"]),
            "triangles": sum(face["triangle_count"] for face in index["faces"]),
            "decoded_bytes": sum(item["bytes"] for item in files.values()), "files": files,
            "index_headroom_bytes": INDEX_CAP - files["geometry-index.json"]["bytes"],
            "git": git, "section": section, "approval": approve(candidate, files), "recovery": recovery}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    parser.add_argument("--runner-base", required=True, help="Local Dockerfile.agent release image")
    parser.add_argument("--coordinator-base", help="Use the runner base by default")
    parser.add_argument("--agent-binary", type=Path, help="Install the freshly built Agent into a lightweight base")
    parser.add_argument("--socket", default="/var/run/docker.sock")
    parser.add_argument("--docker-command", help="Optional Docker CLI wrapper for the runtime")
    parser.add_argument("--runtime-note", default="Local Dockerfile.agent release, rootless Docker")
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    real = shutil.which("docker")
    assert real, "Docker is required"
    env = {key: value for key, value in os.environ.items()
           if key not in {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"}}

    def docker(*arguments, capture=False, check=True):
        return subprocess.run([real, "--host", f"unix://{args.socket}", *arguments],
                              env=env, capture_output=capture, text=True, check=check)

    ref = json.loads((ROOT / "docs/evidence/cad-mesh-tolerance-benchmark.json").read_text())
    token = uuid4().hex[:12]
    tags = {key: f"marker-agent:managed-mesh-{token}-{key}" for key in ("coordinator", "runner", "recovery")}
    try:
        with TemporaryDirectory(prefix="managed-mesh-") as temp:
            root = Path(temp)
            image_source = build_images(docker, root, args.runner_base, args.coordinator_base or args.runner_base,
                                        args.agent_binary, tags)
            images = {key: docker("image", "inspect", "--format", "{{.Id}}", tag, capture=True).stdout.strip()
                      for key, tag in tags.items()}
            with instrumented_docker(root, args.docker_command or real) as log:
                results = {}
                for profile in ("default", "angle_028"):
                    client = ManagedContract(methodName="runTest")
                    owned = set()
                    agent = tags["recovery"] if profile == "angle_028" else tags["coordinator"]
                    client.api_args = ("--docker-socket", args.socket, "--agent-image", tags["runner"],
                                       "--source-agent-image", agent, "--scripted-replay",
                                       "--cad-python", sys.executable)
                    try:
                        client.setUp()
                        results[profile] = run_trial(client, log, profile, ref, docker, owned)
                        print(profile, results[profile]["state"], flush=True)
                    except Exception:
                        if hasattr(client, "api_log"):
                            print(client.api_log.read_text(errors="replace"), file=sys.stderr)
                        if log.exists():
                            print(log.read_text(errors="replace"), file=sys.stderr)
                        raise
                    finally:
                        client.doCleanups()
                        if owned:
                            docker("rm", "-f", *sorted(owned), capture=True, check=False)
                client = ManagedContract(methodName="runTest")
                client.api_args = ("--docker-socket", args.socket, "--agent-image", tags["runner"],
                                   "--source-agent-image", tags["recovery"], "--scripted-replay",
                                   "--cad-python", sys.executable)
                owned = set()
                try:
                    client.setUp()
                    recovery = verify_dialogue(client, owned, lambda *args, **kwargs: docker(
                        *args, capture=True, **kwargs), compact=True)
                    print("compact dialogue recovery passed", flush=True)
                except Exception:
                    if hasattr(client, "api_log"):
                        print(client.api_log.read_text(errors="replace"), file=sys.stderr)
                    raise
                finally:
                    client.doCleanups()
                    if owned:
                        docker("rm", "-f", *sorted(owned), capture=True, check=False)
        for asset in ("source/model.py", "model.brep", "model.stl"):
            assert results["default"]["seed_files"][asset] == results["angle_028"]["seed_files"][asset]
        evidence = {"runtime_note": args.runtime_note, "source_edit": PATCH, "image_ids": images,
                    "runner_source": image_source, "stdout_limit_bytes": STDOUT_CAP, "runs": results,
                    "compact_dialogue_recovery": recovery}
        args.evidence.write_text(json.dumps(evidence, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    finally:
        for tag in tags.values():
            docker("image", "rm", tag, capture=True, check=False)


if __name__ == "__main__":
    main()

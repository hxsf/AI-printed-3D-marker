#!/usr/bin/env python3
"""Dedicated cloud acceptance for rootless Docker and real in-flight CAD recovery."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import http_contract

PROXY_CHECK = r"""
import json, os, shutil, socket, sys
from pathlib import Path

def status(path):
    with socket.socket(socket.AF_UNIX) as client:
        client.connect('/run/marker-agent.sock')
        client.sendall(('GET ' + path + ' HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n').encode())
        return int(client.makefile('rb').readline().split()[1])

try:
    Path('/app/test-write').touch()
except OSError:
    readonly = True
else:
    readonly = False
print(json.dumps({
    'pid_namespace': os.readlink('/proc/self/ns/pid'),
    'readonly_root': readonly,
    'other_workspace_visible': Path(sys.argv[3]).exists() or (Path('/work') / sys.argv[5]).exists(),
    'own_workspace_visible': (Path('/work') / sys.argv[6]).is_file(),
    'docker_visible': shutil.which('docker') is not None or any(
        Path(p).exists() for p in ('/var/run/docker.sock', '/run/codex-docker/docker.sock')),
    'database_visible': Path(sys.argv[4]).exists(),
    'own_http': status('/v1/attempts/' + sys.argv[1]),
    'foreign_http': status('/v1/previews/' + sys.argv[2]),
    'sessions_http': status('/v1/sessions'),
}))
"""


def wait_for(description, probe, *, seconds=150):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = probe()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError(f"Timed out waiting for {description}")


def process_stat(pid):
    try:
        fields = (Path("/proc") / str(pid) / "stat").read_text().rpartition(")")[2].split()
        return int(fields[1]), int(fields[19])
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None


def process_tree(pid):
    processes = {int(entry.name): state for entry in Path("/proc").iterdir()
                 if entry.name.isdigit() and (state := process_stat(entry.name))}
    assert pid in processes, f"Docker host PID {pid} is not visible in this executor"
    tree = {pid}
    while True:
        children = {child for child, (parent, _) in processes.items() if parent in tree}
        if children <= tree:
            return {child: processes[child][1] for child in sorted(tree)}
        tree.update(children)


class ManagedContract(http_contract.HttpContract):
    request_timeout = 75

    def start_api(self):
        self.api_log = Path(self.temp.name) / "api.stderr"
        with self.api_log.open("a") as output:
            self.api_stderr = output
            super().start_api()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    parser.add_argument("--image", required=True, help="Build Dockerfile.agent target acceptance first")
    parser.add_argument("--socket", default="/var/run/docker.sock")
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    client = ManagedContract(methodName="runTest")
    client.api_args = ("--docker-socket", args.socket, "--agent-image", args.image)
    env = {key: value for key, value in os.environ.items() if key not in (
        "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")}
    owned = set()

    def docker(*words, check=True):
        return subprocess.run(["docker", "--host", f"unix://{args.socket}", *words], env=env,
                              text=True, capture_output=True, check=check, timeout=25)

    try:
        client.setUp()
        report = verify(client, docker, owned)
        print(json.dumps(report))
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


def verify(client, docker, owned):
    daemon = json.loads(docker("info", "--format",
        '{"security":{{json .SecurityOptions}},"cgroup_driver":{{json .CgroupDriver}},"version":{{json .ServerVersion}}}').stdout)
    assert "name=rootless" in daemon["security"], daemon

    def seed():
        session = client.session()
        a = client.fake(client.start(session, 0))
        b = client.fake(client.start(session, 1, a["id"]), variant="v2")
        native = json.loads(client.request("GET", f"/v1/previews/{b['id']}/artifacts/references/face.json", raw=True))
        annotation = client.annotate(b, {"preview_id": b["id"], "kind": "face",
                                        "entity_id": f"{native['part_id']}/{native['element_id']}"})
        return session["id"], b, annotation

    def begin(sid, base, annotation, depth, *, expected=201):
        goal = {"command": "set_recess_depth", "annotation_id": annotation["id"], "depth_mm": depth}
        return client.request("POST", f"/v1/sessions/{sid}/managed-attempts", {
            "expected_input_revision": base["input_revision"], "base_preview_id": base["id"],
            "goal": json.dumps(goal),
        }, expected=expected)

    def root(attempt):
        return Path(attempt["workspace_path"])

    def name(attempt):
        value = f"marker-agent-{attempt['id']}"
        owned.add(value)
        return value

    def session(sid):
        return client.request("GET", f"/v1/sessions/{sid}")

    def attempt_path(attempt):
        return f"/v1/attempts/{attempt['id']}"

    def gated(attempt):
        name(attempt)
        marker = root(attempt) / "cad-gate.json"
        def reached():
            assert client.request("GET", attempt_path(attempt))["state"] == "running", attempt
            return marker.is_file()
        wait_for("CAD child after STEP export", reached)
        gate = json.loads(marker.read_bytes())
        assert gate["phase"] == "step_exported"
        candidate = root(attempt) / "candidate/b-counterbore"
        assert (candidate / "model.brep").stat().st_size > 0
        assert (candidate / "model.step").stat().st_size > 0
        assert not (candidate / "manifest.json").exists()
        inspected = json.loads(docker("inspect", name(attempt)).stdout)[0]
        assert inspected["State"]["Running"]
        assert inspected["HostConfig"]["NetworkMode"] == "none"
        assert inspected["HostConfig"]["ReadonlyRootfs"]
        assert inspected["HostConfig"]["Memory"] == 0 and inspected["HostConfig"]["NanoCpus"] == 0
        assert {mount["Destination"]: mount["RW"] for mount in inspected["Mounts"]} == {
            "/work": True, "/run/marker-agent.sock": False,
        }
        tree = process_tree(inspected["State"]["Pid"])
        assert len(tree) >= 4, tree
        commands = {pid: (Path("/proc") / str(pid) / "cmdline").read_bytes() for pid in tree}
        assert any(b"build-candidate\0" in command for command in commands.values()), commands
        return tree

    def gone(attempt, procs):
        wait_for("container removed", lambda: docker("inspect", name(attempt), check=False).returncode != 0)
        wait_for("every recorded host process to disappear",
                 lambda: all((stat := process_stat(pid)) is None or stat[1] != start
                             for pid, start in procs.items()))

    def succeed(sid, attempt):
        wait_for("Agent publishes and completes", lambda:
                 client.request("GET", attempt_path(attempt))["state"] == "completed")
        current = session(sid)
        result = client.request("GET", f"/v1/previews/{current['current_preview_id']}")
        assert result["attempt_id"] == attempt["id"]
        assert current["state"] == "idle"
        return result

    sid_a, base_a, ann_a = seed()
    sid_b, base_b, ann_b = seed()
    a = begin(sid_a, base_a, ann_a, 2.4)
    tree_a = gated(a)
    b = begin(sid_b, base_b, ann_b, 2.2)
    tree_b = gated(b)
    assert not (tree_a.keys() & tree_b.keys())
    assert begin(sid_a, base_a, ann_a, 2.5, expected=409)["error"]["code"] == "agent_busy"

    def isolation(own, other, foreign_base):
        info = docker("exec", name(own), "python", "-S", "-c", PROXY_CHECK, own["id"],
                      foreign_base["id"], other["workspace_path"], str(client.data_dir / "state.sqlite3"),
                      f"probe-{other['id']}", f"probe-{own['id']}")
        evidence = json.loads(info.stdout)
        assert evidence["readonly_root"] and evidence["own_workspace_visible"] and evidence["own_http"] == 200
        assert evidence["foreign_http"] == evidence["sessions_http"] == 403
        assert not any(evidence[key] for key in ("other_workspace_visible", "docker_visible", "database_visible"))
        return evidence

    for entry in (a, b):
        (root(entry) / f"probe-{entry['id']}").write_text(entry["id"])
    iso_a, iso_b = isolation(a, b, base_b), isolation(b, a, base_a)
    assert iso_a["pid_namespace"] != iso_b["pid_namespace"]
    saved = client.request("GET", attempt_path(a))["checkpoint"]
    assert saved["annotation_id"] == ann_a["id"]
    next_a = client.request("POST", attempt_path(a) + "/replace-agent",
                            {"input_revision": a["input_revision"]}, expected=201)
    gone(a, tree_a)
    assert next_a["id"] != a["id"] and next_a["workspace_path"] != a["workspace_path"]
    assert next_a["checkpoint"] == saved and next_a["goal"] == a["goal"]
    assert next_a["input_revision"] == a["input_revision"] + 1
    assert session(sid_a)["current_preview_id"] == base_a["id"]

    # The other session's original container and real CAD child survive the
    # replacement, then finish without starting another attempt.
    assert all(process_stat(pid)[1] == start for pid, start in tree_b.items())
    (root(b) / "release-cad").touch()
    result_b = succeed(sid_b, b)
    assert result_b["parameters"]["edited_recess_depth_mm"] == 2.2
    gone(b, tree_b)

    # Also kill a running container out of band. No resume call follows; the
    # wait observer uses the durable checkpoint to launch the next attempt.
    tree_next = gated(next_a)
    docker("kill", name(next_a))
    gone(next_a, tree_next)
    automatic_id = wait_for("automatic attempt rotation", lambda: (
        current if (current := session(sid_a)["current_attempt_id"]) != next_a["id"] else None))
    auto = client.request("GET", f"/v1/attempts/{automatic_id}")
    assert auto["checkpoint"] == saved and auto["input_revision"] == next_a["input_revision"] + 1
    tree_auto = gated(auto)
    (root(auto) / "release-cad").touch()
    result = succeed(sid_a, auto)
    gone(auto, tree_auto)
    assert result["parameters"]["edited_recess_depth_mm"] == 2.4

    # Replay the real replacement bundle, with exactly the old attempt's
    # revision, to prove its valid files cannot pass the write fence.
    state_path = f"/v1/sessions/{sid_a}"
    def saved_state():
        return [client.request("GET", state_path + suffix) for suffix in ("", "/previews", "/events")]

    before = saved_state()
    downloaded = {}
    for artifact in result["snapshot"]["artifacts"]:
        data = client.request("GET", artifact["download_url"], raw=True)
        assert hashlib.sha256(data).hexdigest() == artifact["sha256"]
        downloaded[artifact["name"]] = data
    encode = lambda data: base64.b64encode(data).decode()
    for old in (a, next_a):
        revision = old["input_revision"]
        client.reject("POST", attempt_path(old) + "/checkpoint",
                      {"input_revision": revision, "checkpoint": {"late": True}}, "stale_attempt")
        client.reject("POST", attempt_path(old) + "/previews", {
            "input_revision": revision, "complete": True, "snapshot": {
                "manifest_base64": encode(downloaded["manifest.json"]),
                "artifacts": {key: encode(data) for key, data in downloaded.items()
                              if key != "manifest.json" and not key.startswith("source/")},
                "source_files": {key.removeprefix("source/"): encode(data)
                                 for key, data in downloaded.items() if key.startswith("source/")},
            }}, "stale_attempt")
    assert saved_state() == before

    return {"status": "passed", "engine": daemon, "session_a_isolation": iso_a, "session_b_isolation": iso_b,
            "host_process_counts": [len(tree_a), len(tree_b), len(tree_next), len(tree_auto)],
            "old_host_processes_gone": True, "other_session_completed_with_original_container": True,
            "operator_replace_during_cad": True, "out_of_band_kill_automatically_recovered": True,
            "recovered_from_same_checkpoint": True, "old_checkpoint_and_bundle_rejected": True,
            "candidate_depth_mm": result["parameters"]["edited_recess_depth_mm"],
            "cpu_memory_limits_configured": False}


if __name__ == "__main__":
    main()

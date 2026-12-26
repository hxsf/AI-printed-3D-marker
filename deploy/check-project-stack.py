#!/usr/bin/env python3
"""Check the CI override against the default stack. --live uses only a fresh CI project."""
import argparse
from base64 import b64encode
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from subprocess import check_output
import time
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

COMPOSE = ("compose", "-f", "deploy/compose.yml", "-f", "deploy/compose.projects.yml",
           "-f", "deploy/compose.build.yml", "-f", "deploy/compose.projects.build.yml")
SOURCE = b"""def make_model(doc):
    part = doc.addObject("Part::Box", "Stock")
    part.Length = 21
    part.Width = 13
    part.Height = 5
    return part
"""


def docker(*args, **env):
    return check_output(["docker", *args], env={**os.environ, **env}, text=True).strip()


def require(ok, reason):
    if not ok:
        raise SystemExit(reason)


def configuration(revision):
    require(re.fullmatch(r"[0-9a-f]{40}", revision), "Expected a full source revision")
    api, worker = (f"marker-stack-{name}:{revision}" for name in ("api", "worker"))
    local = json.loads(docker(*COMPOSE, "config", "--format", "json"))
    default = json.loads(docker("compose", "-f", "compose.yaml", "config", "--format", "json",
                                API_IMAGE=api, WORKER_IMAGE=worker))
    for name, image in (("api", api), ("worker", worker), ("manager", worker)):
        service = local["services"][name]
        require(service["image"] == image and service["pull_policy"] == "never", f"Wrong local {name}")
        service.pop("build", None)
        service["pull_policy"] = "always"
        binds = [(v["source"], v["target"]) for v in service["volumes"] if v["type"] == "bind"]
        allowed = [(os.environ["MARKER_DOCKER_SOCKET"], "/run/docker.sock")] if name == "manager" else []
        require(binds == allowed and not service.get("privileged"), f"Unexpected privilege on {name}")
    require(local["services"]["manager"]["environment"]["MARKER_WORKER_IMAGE"] == worker,
            "Manager would use a different Worker image")
    require(local == default, "Build override differs from compose.yaml beyond local images/build policy")
    return api, worker


def build_file():
    # No provider configuration. Keep this disposable stack's access token out
    # of command lines, environment, workflow output and release artifacts.
    access = docker(*COMPOSE, "exec", "-T", "api", "cat", "/run/marker-auth/access")
    client = build_opener(ProxyHandler({}))

    def request(path, data=None, headers=None, *, method=None, raw=False):
        if isinstance(data, dict):
            data = json.dumps(data).encode()
            headers = {"Content-Type": "application/json", **(headers or {})}
        req = Request("http://127.0.0.1:3000" + path, data=data, headers=headers or {}, method=method)
        with client.open(req, timeout=30) as response:
            return response.read() if raw else json.load(response)

    project = request("/v1/projects", {"submission_id": str(uuid4()), "start": {"kind": "blank"}})
    session = "/v1/sessions/" + project["default_session_id"]
    auth = {"X-Workbench-Access": access}
    receipt = request(f"{session}/message-files/{uuid4()}", SOURCE, {
        **auth, "Content-Type": "text/x-python", "X-Content-SHA256": sha256(SOURCE).hexdigest(),
        "X-File-Name-Base64": b64encode(b"model.py").decode(),
    }, method="PUT")
    dispatch = request(session + "/messages", {
        "submission_id": str(uuid4()), "text": "Build model.py", "file_action": "build_freecad",
        "files": [receipt], "attachments": [],
        "source_context": {"expected_input_revision": 0, "base_preview_id": None, "source_commit_id": None},
    }, auth)["source_dispatch"]
    require(dispatch["decision"] == "freecad_file", "Expected an explicit, model-free file build")
    attempt = dispatch["attempt_id"]
    deadline = time.monotonic() + 240
    while (state := request("/v1/attempts/" + attempt)["state"]) == "running":
        require(time.monotonic() < deadline, "Project CAD build timed out")
        time.sleep(1)
    require(state == "completed", f"Project CAD build ended with state {state}")
    preview, = request(session + "/previews")
    require(preview["attempt_id"] == attempt and preview["source_commit_id"]
            and preview["cad_identity"]["version"] == "managed-freecad-v1", "Wrong source revision")
    artifacts = {entry["name"]: entry for entry in preview["snapshot"]["artifacts"]}
    for name, magic in (("model.FCStd", b"PK\x03\x04"), ("model.glb", b"glTF"), ("source/model.py", SOURCE)):
        entry = artifacts[name]
        content = request(entry["download_url"], raw=True)
        require(content.startswith(magic) and sha256(content).hexdigest() == entry["sha256"],
                f"Invalid archived {name}")
        if name == "source/model.py":
            require(content == SOURCE, "Source bytes changed")
    return project["project_id"], attempt


def live(revision, api, worker):
    stack = os.environ["COMPOSE_PROJECT_NAME"]
    require(os.environ.get("GITHUB_ACTIONS") == "true" and stack == "worker-stack-ci-projects",
            "Use --live only with the disposable Actions project")
    ids = {}
    for name, image in (("api", api), ("worker", worker), ("manager", worker)):
        tag = json.loads(docker("image", "inspect", image))[0]
        cid = docker(*COMPOSE, "ps", "-q", name)
        actual = json.loads(docker("container", "inspect", cid))[0]
        require(actual["Image"] == tag["Id"] and tag["Os"] == "linux" and tag["Architecture"] == "amd64"
                and tag["Config"]["Labels"]["org.opencontainers.image.revision"] == revision,
                f"{name} is not the built linux/amd64 image")
        ids[name] = tag["Id"]
    since = str(int(time.time()) - 1)
    project, attempt = build_file()
    labels = ["--filter", "label=io.marker.manager=project-v1." + stack,
              "--filter", "label=io.marker.project=" + project]
    cid = docker("ps", "-q", *labels)
    require(docker("inspect", "--format", "{{.Image}}", cid) == ids["worker"],
            "Active project Worker differs from the tested image")
    # The manager removes the disconnected runner before returning its result.
    # Bind its creation event to this exact attempt, not to any recent container.
    events = docker("events", "--since", since, "--until", str(int(time.time()) + 1),
                    "--filter", "type=container", "--filter", "event=create", *labels,
                    "--filter", "label=io.marker.attempt=" + attempt, "--format", "{{json .}}")
    created = [event["Actor"]["Attributes"] for event in map(json.loads, events.splitlines())]
    runner, = [attrs for attrs in created if attrs.get("io.marker.attempt") == attempt]
    image = runner["image"]
    require(docker("image", "inspect", "--format", "{{.Id}}", image) == ids["worker"],
            "FreeCAD runner differs from the tested image")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for name in ("api", "worker"):
            print(f"{name}_id={ids[name]}", file=output)
    print(f"Verified native FreeCAD build on project Worker and runner {ids['worker']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    revision = os.environ["IMAGE_TAG"]
    images = configuration(revision)
    if args.live:
        live(revision, *images)

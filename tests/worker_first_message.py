"""One ordinary message through the production single-worker API and real CAD."""
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

import http_contract as http
from fixtures.initial_project_decision import COMPLETE


def check(c, enabled, *, external_worker=False):
    req = c.request
    project = req("POST", "/v1/projects", dict(submission_id=str(uuid4()), start={"kind": "blank"}), 201)
    root = "/v1/sessions/" + project["default_session_id"]
    body = dict(submission_id=str(uuid4()), text=COMPLETE, attachments=[],
                source_context=dict(base_preview_id=None, source_commit_id=None, expected_input_revision=0))
    msg = req("POST", root + "/messages", body, 201)
    assert req("POST", root + "/messages", body) == msg
    assert req("GET", root + "/messages") == [msg]
    if not enabled:
        assert msg["source_dispatch"]["status"] == "disabled"
        assert not req("GET", root + "/previews") and req("GET", root)["input_revision"] == 0
        print("PASS default conversation saves only")
        return
    aid = msg["source_dispatch"]["attempt_id"]
    worker = None
    if not external_worker:
        worker = subprocess.Popen([sys.executable, "deploy/worker-entrypoint.py", "--api", c.url,
                                   "--work-dir", str(Path(c.temp.name) / "worker"), "--producer-dir", str(http.ROOT),
                                   "--cad-agent", str(http.BIN_DIR / "cad-agent"), "--python", sys.executable,
                                   "--poll-seconds", "0.1"], cwd=http.ROOT)
        c.processes.append(worker)
    deadline = time.monotonic() + 60
    while req("GET", "/v1/attempts/" + aid)["state"] == "running":
        if worker is not None and worker.poll() is not None:
            raise AssertionError(f"Local Worker exited with {worker.returncode} during {aid}")
        if time.monotonic() >= deadline:
            raise AssertionError(f"Worker did not complete attempt {aid} within 60 s")
        time.sleep(.2)
    assert req("GET", "/v1/attempts/" + aid)["state"] == "completed"
    preview, = req("GET", root + "/previews")
    assert preview["attempt_id"] == aid and preview["base_preview_id"] is None
    assert preview["parameters"]["hole_diameter_mm"] == 8
    source = req("GET", "/v1/previews/" + preview["id"] + "/source-version")["source"]
    assert source["parent_commit_id"] is None and source["source_commit_id"] == preview["source_commit_id"]
    assert len(source["source_commit_id"]) == 40
    assets = {item["name"]: item for item in preview["snapshot"]["artifacts"]}
    assert {"source/model.py", "source/dimensions.py", "source/editable_parameters.py",
            "model.glb", "model.step"} <= assets.keys(), assets.keys()
    for item in assets.values():
        data = req("GET", item["download_url"], raw=True)
        assert data and sha256(data).hexdigest() == item["sha256"]
    assert req("POST", root + "/messages", body) == msg
    print("PASS", len(assets), "verified assets", aid, preview["id"], source["source_commit_id"], preview["parameters"])

    return preview


def compose_slice():
    """Only for the isolated two-image CI stack, with its own real Worker."""
    from m4_queue_http import QueueHTTP, QUEUE, PLAN
    c = QueueHTTP("runTest")
    c.url = "http://127.0.0.1:3000"
    c.assertEqual(c.request("GET", QUEUE)["items"], [])
    preview = check(c, True, external_worker=True)
    approval = c.approve(preview)
    c.assertEqual(approval["preview_id"], preview["id"])
    c.assertEqual(approval["manifest_sha256"], preview["snapshot"]["manifest_sha256"])
    path = c.submit(approval, {**PLAN, "plates": PLAN["plates"][:1]})
    ready = c.settle(path)
    c.check_archive(path, ready, preview, approval)
    obs = ready["result"]["slicer_observations"]
    c.assertEqual(obs["slicer"]["version"], "02.09.02.62")
    plate, = obs["plates"]
    seconds, grams = (plate[k]["value"] for k in ("estimated_seconds", "total_filament_g"))
    c.assertGreater(seconds, 0)
    c.assertGreater(grams, 0)
    selection = c.current_selection(path, ready)
    item = c.request("POST", QUEUE, selection, expected=201)
    c.check_binding(item, preview, approval, ready, selection, plates=1)
    c.assertEqual(c.request("GET", QUEUE)["items"], [item])
    print("PASS H2C 0.20 PETG Basic", approval, selection, seconds, "s", grams, "g", "pending", item["id"])


if __name__ == "__main__":
    if sys.argv[1:] == ["--compose-slice"]:
        sys.exit(compose_slice())
    http.BIN_DIR = Path(sys.argv[1]).resolve()
    for enabled in (False, True):
        c = http.HttpContract("runTest")
        c.api_args = ("--single-worker", "--web-dir", str(Path(sys.argv[2]).resolve()), "--cad-python", sys.executable)
        if enabled:
            c.api_args += ("--worker-initial-project-decision", str(http.ROOT / "tests/fixtures/initial_project_decision.py"))
        try:
            c.setUp()
            check(c, enabled)
        finally:
            c.doCleanups()

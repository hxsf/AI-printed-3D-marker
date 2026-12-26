"""Replay a public, already built 40 x 40 x 4 washer with an 8 mm bore."""
import json
import math
from hashlib import sha256
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from uuid import uuid4

from cad_snapshot_contract import encode
import http_contract as http


def seed(c, archive):
    req = c.request
    manifest = (archive / "manifest.json").read_bytes()
    meta = json.loads(manifest)
    sid = req("POST", "/v1/projects", dict(submission_id=str(uuid4()), start={"kind": "blank"}), 201)["default_session_id"]
    # Seed only the disposable empty session's original model UUID. Import the
    # archived snapshot verbatim via HTTP, without rebuilding or editing its CAD.
    with sqlite3.connect(c.data_dir / "state.sqlite3") as db:
        db.execute("UPDATE sessions SET model_uid=? WHERE id=?", (meta["identity"]["model_uid"], sid))
    root = "/v1/sessions/" + sid
    attempt = c.start(req("GET", root), 0)
    snapshot = dict(manifest_base64=encode(manifest),
                    artifacts={k: encode((archive / k).read_bytes()) for k in meta["artifacts"]},
                    source_files={p.name: encode(p.read_bytes()) for p in (archive / "source").iterdir()})
    base = req("POST", f"/v1/attempts/{attempt['id']}/previews",
               dict(input_revision=1, complete=True, snapshot=snapshot), 201)
    return root, base


def check(c, archive):
    req = c.request
    root, base = seed(c, archive)
    pid = base["id"]
    index = json.loads((archive / "geometry-index.json").read_bytes())
    wall, = [f for f in index["faces"] if f["description"]["geometry_type"] == "CYLINDER"]

    def annotate(face):
        return req("POST", f"/v1/previews/{pid}/annotations", dict(text="安装孔", reference=dict(
            preview_id=pid, kind="face", entity_id="square-washer/" + face["element_id"])), 201)["id"]

    selected, other = annotate(wall), annotate(index["faces"][0])
    context = dict(expected_input_revision=1, base_preview_id=pid, source_commit_id=base["source_commit_id"])
    tag = dict(id=str(uuid4()), preview_id=pid, source=dict(kind="annotation", annotation_id=selected))
    payload = dict(submission_id=str(uuid4()), text="只改这个孔，直径改为 8.8 mm", attachments=[tag], source_context=context)
    path = root + "/messages"
    c.reject("POST", path, dict(payload, source_context=dict(context, source_commit_id="0"*40)), "source_target_mismatch", 422)
    assert not req("GET", path)
    msg = req("POST", path, payload, 201)
    assert [a["source"]["annotation"]["id"] for a in msg["attachments"]] == [selected] and selected != other
    aid = msg["source_dispatch"]["attempt_id"]
    worker = subprocess.Popen([sys.executable, "deploy/worker-entrypoint.py", "--api", c.url,
                               "--work-dir", str(Path(c.temp.name) / "worker"), "--producer-dir", str(http.ROOT),
                               "--cad-agent", str(http.BIN_DIR / "cad-agent"), "--python", sys.executable,
                               "--poll-seconds", "0.1"], cwd=http.ROOT)
    c.processes.append(worker)
    deadline = time.monotonic() + 60
    while req("GET", "/v1/attempts/" + aid)["state"] == "running":
        assert worker.poll() is None and time.monotonic() < deadline
        time.sleep(.2)
    assert req("GET", "/v1/attempts/" + aid)["state"] == "completed"
    assert req("POST", path, payload) == msg
    original, child = req("GET", root + "/previews")
    assert original["id"] == pid and child["base_preview_id"] == pid and child["attempt_id"] == aid
    source = req("GET", f"/v1/previews/{child['id']}/source-version")["source"]
    assert source["parent_commit_id"] == base["source_commit_id"]
    bodies = {}
    for item in child["snapshot"]["artifacts"]:
        data = req("GET", item["download_url"], raw=True)
        assert sha256(data).hexdigest() == item["sha256"]
        bodies[item["name"]] = data
    for name in ("source/dimensions.py", "source/model.py", "source/editable_parameters.py"):
        assert bodies[name] == (archive/name).read_bytes().replace(b"HOLE_DIAMETER_MM = 8\n", b"HOLE_DIAMETER_MM = 8.8\n")
    report = json.loads(bodies["diff/diff.json"])
    assert report["before"] == base["cad_identity"] and report["after"] == child["cad_identity"]
    change, = report["changes"]
    removed = change["regions"]["removed"]
    assert change["regions"]["added"] is None and bodies["diff/" + removed["glb"]][:4] == b"glTF"
    assert math.isclose(removed["volume_mm3"], math.pi * (4.4**2 - 4**2) * 4, abs_tol=1e-7)
    import cadquery as cq
    for name in ("model.brep", "diff/removed/model.brep"):
        local = Path(c.temp.name)/"readback.brep"
        local.write_bytes(bodies[name])
        shape = cq.Shape.importBrep(str(local))
        assert shape.isValid() and len(shape.Solids()) == 1
        expected = 6400 - math.pi * 4.4**2 * 4 if name == "model.brep" else removed["volume_mm3"]
        assert math.isclose(shape.Volume(), expected, abs_tol=1e-7)
    print("PASS", aid, source["parent_commit_id"], child["source_commit_id"], removed["volume_mm3"], removed["glb"])


if __name__ == "__main__":
    http.BIN_DIR = Path(sys.argv[1]).resolve()
    c = http.HttpContract("runTest")
    c.api_args = ("--single-worker", "--web-dir", str(Path(sys.argv[2]).resolve()), "--cad-python", sys.executable,
                  "--worker-initial-project-decision", str(http.ROOT / "tests/fixtures/initial_project_decision.py"))
    try:
        c.setUp()
        check(c, Path(sys.argv[3]))
        if len(sys.argv) == 5:
            # Opt-in synthetic API state for downstream approval and slicing.
            c.stop_all()
            c.processes.clear()
            shutil.copytree(c.data_dir, Path(sys.argv[4]))
    finally:
        c.doCleanups()

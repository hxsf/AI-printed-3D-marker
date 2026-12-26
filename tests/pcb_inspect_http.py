"""Opt-in public FreeCAD root through marker-api's real archive, messages and CAD review."""

import argparse
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import http_contract

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cad_samples.freecad_pcb import PcbTools

spec = importlib.util.spec_from_file_location("seed", ROOT / "web/scripts/seed-multipart.py")
seed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seed)


def frozen(client):
    with sqlite3.connect(f"file:{client.data_dir}/state.sqlite3?mode=ro", uri=True) as db:
        assert db.execute("SELECT count(*) FROM remote_worker_jobs").fetchone() == (0,)
        return sha256("\n".join(db.iterdump()).encode()).hexdigest()


def saved_face(client, sid, preview, site):
    pid = preview["id"]
    route = f"/v1/sessions/{sid}/pcb-inspect"
    reference = {"preview_id": pid, "kind": "face",
                 "entity_id": "Board/" + site["reference"]["element_id"]}
    annotation = client.annotate(preview, reference)
    source = {"base_preview_id": pid, "source_commit_id": preview["source_commit_id"],
              "expected_input_revision": preview["input_revision"]}
    click = [19, 11, 12.61]  # Off centre and 0.01 mm above the true BREP face.

    def save(point, context=source):
        receipt = client.request("POST", f"/v1/sessions/{sid}/messages", {
            "submission_id": str(uuid4()), "text": "检查这处的驱动和还缺的测量",
            "source_context": context, "attachments": [{
                "id": annotation["id"], "preview_id": pid,
                "source": {"kind": "annotation", "annotation_id": annotation["id"],
                           "view": {"point": point}},
            }]}, expected=201)
        assert receipt["source_dispatch"]["status"] == "disabled"
        return {"message_id": receipt["id"], "attachment_id": annotation["id"],
                "reference": reference, "manifest_sha256": preview["snapshot"]["manifest_sha256"]}

    return route, reference, source, click, save


def rearchive(client, sid, preview, prepared):
    attempt = client.start({"id": sid}, preview["input_revision"])
    newer = client.request("POST", f"/v1/attempts/{attempt['id']}/previews",
                           {"input_revision": attempt["input_revision"],
                            "snapshot": prepared[2], "complete": True}, expected=201)
    assert newer["id"] != preview["id"] and newer["cad_identity"] == preview["cad_identity"]
    return newer


def verify(client):
    # Setup imports exactly one generated snapshot. Neither this producer nor
    # its work directory exists during inspection.
    with TemporaryDirectory() as directory:
        root = Path(directory)
        site = PcbTools(root).inspect()["selections"]["Board"]
        prepared = seed.prepare(root / "base/snapshot", root / "base/source")
        sid, preview = seed.archive(client.url, prepared)
    base = f"/v1/previews/{preview['id']}"
    route, reference, source, click, save = saved_face(client, sid, preview, site)
    body = save(click)
    bad_commit = save(click, {**source, "source_commit_id": "0" * 40})
    off_face = save([19, 11, 16])
    other = client.session()["id"]
    client.stop(client.api)
    client.start_api()
    before = frozen(client)
    resolved = client.request("POST", base + "/resolve", reference)
    assert client.request("GET", base + "/editable-parameters")["parameters"] == []
    exact = client.request("POST", base + "/cad-review", {
        "operation": "pick_direction", "reference": reference, "point_mm": click,
        "max_distance_mm": 0.05})["result"]
    result = client.request("POST", route, body)
    assert result["intent"] == "inspect"
    assert result["anchor_mm"] == exact["point_mm"] == [19, 11, 12.6]
    assert result["normal"] == exact["direction"] == [0, 0, 1]
    assert result["cad_reference"] == resolved["cad_reference"] == site["reference"]
    assert result["cad_identity"] == preview["cad_identity"]
    assert result["manifest_sha256"] == body["manifest_sha256"]
    assert result["source_context"] == source and result["reference"] == reference
    assert result["driver"] == {"name": "Layout.BoardX", "value_mm": 20, "frame": "assembly",
                                "axis": "X", "dependents": ["KnobHole", "Recess", "Stop"]}
    assert result["missing_measurements"] == ["harness_insertion_envelope_mm", "minimum_gap_mm"]
    assert not result["write_supported"] and "source_python" not in result
    client.reject("POST", f"/v1/sessions/{other}/pcb-inspect", body, "not_found", 404)
    client.reject("POST", route, bad_commit, "source_target_mismatch")
    client.reject("POST", route, {**body, "manifest_sha256": "0" * 64}, "source_target_mismatch")
    client.reject("POST", route, {**body, "reference": {**reference, "entity_id": "Board/face-0001"}},
                  "invalid_reference", 422)
    client.reject("POST", route, {**body, "path": "model.py"}, "bad_input", 422)
    client.reject("POST", route, off_face, "pick_unresolved", 422)
    assert before == frozen(client)

    # The same CAD bytes in a new API version invalidate the old selection.
    rearchive(client, sid, preview, prepared)
    after_import = frozen(client)
    client.reject("POST", route, body, "stale_selection")
    assert after_import == frozen(client)
    print(json.dumps({"status": "passed", "inspect": result, "worker_jobs": 0,
                      "database_unchanged_during_inspection": True}, ensure_ascii=False))


def run(check, description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    client = http_contract.HttpContract()
    client.api_args = ("--cad-python", sys.executable)
    client.request_timeout = 35
    try:
        client.setUp()
        check(client)
    finally:
        client.doCleanups()


if __name__ == "__main__":
    run(verify, __doc__)

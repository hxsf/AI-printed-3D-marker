#!/usr/bin/env python3
"""Open a frozen PR7 schema/data fixture through the new API, without rebinding it."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import selectors
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="marker-v1-migration-") as directory:
        data = Path(directory)
        stl = (ROOT / "fixtures/contract/tetrahedron-v1.stl").read_bytes()
        source = (ROOT / "fixtures/contract/tetrahedron.py").read_text()
        digest = hashlib.sha256(stl).hexdigest()
        reference = {"preview_id": "legacy-preview", "kind": "face", "entity_id": "base"}
        annotation = {"id": "legacy-annotation", "preview_id": "legacy-preview",
                      "reference": reference, "text": "Preserve this legacy annotation"}
        # Frozen predecessor schema is a migration input, not a replacement for API verification.
        db = sqlite3.connect(data / "state.sqlite3")
        db.executescript((ROOT / "tests/fixtures/schema-v1.sql").read_text())
        db.execute("INSERT INTO sessions(id,model_uid,input_revision) VALUES ('legacy-session','legacy-model',1)")
        db.execute("INSERT INTO attempts(id,session_id,input_revision,goal,workspace_path,state) VALUES ('legacy-attempt','legacy-session',1,'old input','unused','completed')")
        db.execute("INSERT INTO previews(id,session_id,attempt_id,input_revision,source_python,parameters,geometry_refs,stl,sha256) VALUES ('legacy-preview','legacy-session','legacy-attempt',1,?,?,?,?,?)",
                   (source, '{"fixture_only":true}', '[{"kind":"face","entity_id":"base"}]', stl, digest))
        db.execute("INSERT INTO annotations(id,preview_id,reference,text) VALUES (?,?,?,?)",
                   (annotation["id"], annotation["preview_id"], json.dumps(reference), annotation["text"]))
        db.execute("UPDATE sessions SET current_attempt_id='legacy-attempt',current_preview_id='legacy-preview'")
        db.commit()
        db.close()
        process = subprocess.Popen([str(args.bin_dir / "marker-api"), "--data-dir", directory,
                                    "--bind", "127.0.0.1:0", "--cad-python", sys.executable],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                assert selector.select(15), "API migration startup timed out"
                line = process.stdout.readline().strip()
            assert line.startswith("LISTENING http://"), line
            url = line.removeprefix("LISTENING ")

            def request(method, path, body=None, status=200, raw=False):
                req = urllib.request.Request(url + path, method=method,
                    data=None if body is None else json.dumps(body).encode(),
                    headers={} if body is None else {"Content-Type": "application/json"})
                try:
                    response = urllib.request.urlopen(req, timeout=10)
                except urllib.error.HTTPError as error:
                    response = error
                with response:
                    content = response.read()
                    assert response.status == status, (response.status, content)
                    return content if raw else json.loads(content)

            assert request("GET", "/v1/print-queue") == {"items": [], "next_after": None}
            assert request("GET", "/v1/projects") == {"items": [], "next_before": None}
            [unassigned] = request("GET", "/v1/unassigned-sessions")["items"]
            assert unassigned["session_id"] == "legacy-session" and unassigned["name"]
            assert unassigned["created_at"] is None and unassigned["last_active_at"] is None
            old = request("GET", "/v1/previews/legacy-preview")
            assert old["binding_status"] == "legacy_unverified"
            assert old["snapshot"] is None and old["cad_identity"] is None
            assert old["source_python"] == source and old["parameters"] == {"fixture_only": True}
            assert old["artifact"]["sha256"] == digest
            assert request("GET", "/v1/previews/legacy-preview/editable-parameters") == {
                "preview_id": "legacy-preview", "profile": None, "parameters": [],
                "manual_rebuild_available": False,
            }
            assert request("GET", "/v1/previews/legacy-preview/model.stl", raw=True) == stl
            assert request("GET", "/v1/previews/legacy-preview/annotations") == [annotation]
            assert request("POST", "/v1/previews/legacy-preview/resolve", reference, status=409)["error"]["code"] == "unbound_preview"
            review = request("POST", "/v1/previews/legacy-preview/cad-review", {
                "operation": "section", "section_id": "old", "revision": 0,
                "origin_mm": [0, 0, 1], "normal": [0, 0, 1],
            }, status=409)
            assert review["error"]["code"] == "unbound_preview" and review["section_id"] == "old"
            measurement_pick = {"reference": reference, "point_mm": [0, 0, 0], "max_distance_mm": 0.05}
            measurement_error = request("POST", "/v1/previews/legacy-preview/cad-review", {
                "operation": "measure_distance", "points": [measurement_pick, measurement_pick],
            }, status=409)
            assert measurement_error["error"]["code"] == "unbound_preview"
            request("GET", "/v1/previews/legacy-preview/model.glb", status=404)
            approval_error = request("POST", "/v1/previews/legacy-preview/approve",
                                     {"manifest_sha256": digest}, status=409)
            assert approval_error["error"]["code"] == "preview_mismatch"
            attempt = request("POST", "/v1/sessions/legacy-session/attempts", {
                "expected_input_revision": 1, "base_preview_id": "legacy-preview", "goal": "no fabricated CAD base"}, status=201)
            fixtures = ROOT / "artifacts/cad-sample"
            snapshot = fixtures / "b-counterbore"
            manifest = json.loads((snapshot / "manifest.json").read_bytes())
            payload = {"input_revision": attempt["input_revision"], "snapshot": {
                "manifest_base64": base64.b64encode((snapshot / "manifest.json").read_bytes()).decode(),
                "artifacts": {name: base64.b64encode((snapshot / name).read_bytes()).decode() for name in manifest["artifacts"]},
                "source_files": {str(p.relative_to(fixtures / "source")): base64.b64encode(p.read_bytes()).decode()
                                 for p in (fixtures / "source").rglob("*") if p.is_file() and "__pycache__" not in p.parts},
            }}
            before = request("GET", "/v1/sessions/legacy-session")
            events = request("GET", "/v1/sessions/legacy-session/events")
            error = request("POST", f"/v1/attempts/{attempt['id']}/previews", payload, status=422)
            assert error["error"]["code"] == "snapshot_mismatch"
            assert request("GET", "/v1/sessions/legacy-session") == before
            assert request("GET", "/v1/sessions/legacy-session/events") == events
            assert request("GET", "/v1/previews/legacy-preview") == old
            assert request("GET", "/v1/previews/legacy-preview/annotations") == [annotation]
            assert request("GET", "/v1/sessions/legacy-session/previews") == [old]
        finally:
            process.terminate()
            process.wait(timeout=10)
            process.stdout.close()
            process.stderr.close()
        db = sqlite3.connect(data / "state.sqlite3")
        assert db.execute("PRAGMA user_version").fetchone()[0] == 20
        assert db.execute("SELECT count(*) FROM preview_snapshots").fetchone()[0] == 0
        assert db.execute("SELECT stl,sha256 FROM previews WHERE id='legacy-preview'").fetchone() == (stl,digest)
        db.close()
    print("PASS: v1 migration preserves legacy bytes/annotations and cannot invent a CAD binding")


if __name__ == "__main__":
    main()

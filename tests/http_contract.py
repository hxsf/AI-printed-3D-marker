#!/usr/bin/env python3
"""Black-box HTTP contract checks using the real API and separate fake Agent.

Run after `cargo build --bins`: python3 tests/http_contract.py
Only the Python standard library is required; archived CAD bundles are included.
These tests check identity and structure, not CAD geometric semantics.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import pathlib
import selectors
import sqlite3
import struct
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from uuid import uuid4

from cad_snapshot_contract import SAMPLE_ROOT, bundle, decode, encode, fixture_dir, modify_glb, replace_artifact


ROOT = pathlib.Path(__file__).resolve().parents[1]
BIN_DIR = ROOT / "target" / "debug"


def read_line(process, timeout=15):
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        if not selector.select(timeout):
            raise AssertionError("process did not report readiness within timeout")
        line = process.stdout.readline()
        if not line:
            raise AssertionError(f"process exited before readiness (exit={process.poll()})")
        return line.strip()


class HttpContract(unittest.TestCase):
    api_args = ()
    api_stderr = subprocess.PIPE
    request_timeout = 10

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="marker-http-contract-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = pathlib.Path(self.temp.name) / "data"
        self.processes = []
        self.addCleanup(self.stop_all)
        self.start_api()

    def stop_all(self):
        for process in reversed(self.processes):
            self.stop(process)

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe:
                pipe.close()

    def start_api(self):
        self.api = subprocess.Popen(
            [str(BIN_DIR / "marker-api"), "--data-dir", str(self.data_dir),
             "--bind", "127.0.0.1:0", *self.api_args],
            cwd=ROOT,
            stdout=subprocess.PIPE, stderr=self.api_stderr, text=True,
        )
        self.processes.append(self.api)
        line = read_line(self.api)
        self.assertTrue(line.startswith("LISTENING http://"), line)
        self.url = line.removeprefix("LISTENING ")

    def request(self, method, path, body=None, expected=200, raw=False, media_type=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            self.url + path, data=data, method=method,
            headers={"Content-Type": "application/json"} if data is not None else {},
        )
        try:
            response = urllib.request.urlopen(request, timeout=self.request_timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            content = response.read()
            if media_type is not None:
                self.assertEqual(response.headers.get_content_type(), media_type)
            self.assertEqual(response.status, expected, content.decode(errors="replace"))
            return content if raw else json.loads(content)

    def reject(self, method, path, body, code, status=409):
        response = self.request(method, path, body, expected=status)
        self.assertEqual(response["error"]["code"], code)
        return response

    def session(self):
        return self.request("POST", "/v1/sessions", {}, expected=201)

    def start(self, session, revision, base=None):
        return self.request("POST", f"/v1/sessions/{session['id']}/attempts", {
            "expected_input_revision": revision,
            "base_preview_id": base,
            "goal": "archived CAD bundle contract check; no kernel execution",
        }, expected=201)

    def fake(self, attempt, variant="v1", gated=False):
        command = [str(BIN_DIR / "fake-agent"), "--api", self.url,
                   "--attempt", attempt["id"], "--variant", variant]
        if gated:
            command.append("--wait-stdin")
        process = subprocess.Popen(command, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.processes.append(process)
        if gated:
            self.assertEqual(read_line(process), "READY")
            return process
        return self.fake_result(process)["body"]

    def fake_result(self, process, expected=201, release=False):
        output, error = process.communicate(input="\n" if release else None, timeout=20)
        self.assertEqual(process.returncode, 0 if expected < 400 else 2, error)
        result = json.loads(output)
        self.assertEqual(result["status"], expected, result)
        return result

    def preview_body(self, attempt, model=None, variant="v1"):
        snapshot = bundle(variant)
        if model is not None:
            replace_artifact(snapshot, "model.stl", model)
        return {"input_revision": attempt["input_revision"], "snapshot": snapshot}

    def download(self, preview):
        content = self.request("GET", preview["artifact"]["download_url"], raw=True)
        self.assertEqual(hashlib.sha256(content).hexdigest(), preview["artifact"]["sha256"])
        self.assertEqual(len(content), preview["artifact"]["byte_length"])
        return content

    def annotate(self, preview, reference=None):
        return self.request("POST", f"/v1/previews/{preview['id']}/annotations", {
            "reference": reference or {"preview_id": preview["id"], "kind": "face", "entity_id": "fan-seat/face-0011"},
            "text": "Keep this comment on this exact archived CAD version.",
        }, expected=201)

    def assert_snapshot_assets(self, preview, variant, *, sample_root=SAMPLE_ROOT):
        directory = fixture_dir(variant, sample_root=sample_root)
        snapshot = bundle(variant, sample_root=sample_root)
        manifest = json.loads(decode(snapshot["manifest_base64"]))
        self.assertEqual(preview["binding_status"], "bound")
        self.assertEqual(preview["cad_identity"], manifest["identity"])
        self.assertEqual(preview["parameters"], manifest["parameters"])
        self.assertEqual(preview["snapshot"]["manifest_sha256"],
                         hashlib.sha256((directory / "manifest.json").read_bytes()).hexdigest())
        originals = {name: decode(content) for name, content in snapshot["artifacts"].items()}
        originals["manifest.json"] = decode(snapshot["manifest_base64"])
        originals.update({f"source/{name}": decode(content) for name, content in snapshot["source_files"].items()})
        descriptors = {item["name"]: item for item in preview["snapshot"]["artifacts"]}
        self.assertEqual(set(descriptors), set(originals))
        for name, original in originals.items():
            with self.subTest(variant=variant, artifact=name):
                descriptor = descriptors[name]
                self.assertEqual(descriptor["sha256"], hashlib.sha256(original).hexdigest())
                self.assertEqual(descriptor["byte_length"], len(original))
                self.assertEqual(self.request("GET", descriptor["download_url"], raw=True), original)
                self.assertEqual(self.request("GET", f"/v1/previews/{preview['id']}/artifacts/{name}", raw=True), original)
        for name, content_type in (("model.stl", "model/stl"), ("model.glb", "model/gltf-binary"),
                                   ("geometry-index.json", "application/json")):
            self.assertEqual(self.request("GET", f"/v1/previews/{preview['id']}/{name}",
                                          raw=True, media_type=content_type), originals[name])
        index = json.loads(originals["geometry-index.json"])
        expected_refs = {("part", manifest["identity"]["part_id"])}
        expected_refs.update((kind, f"{entry['reference']['part_id']}/{entry['element_id']}")
                             for kind, entries in (("face", index["faces"]), ("edge", index["edges"]))
                             for entry in entries)
        self.assertEqual({(entry["kind"], entry["entity_id"]) for entry in preview["geometry_refs"]}, expected_refs)

    def assert_native_resolve(self, preview, variant, kind):
        directory = fixture_dir(variant)
        cad_reference = json.loads((directory / "references" / f"{kind}.json").read_bytes())
        index = json.loads((directory / "geometry-index.json").read_bytes())
        expected_entry = next(entry for entry in index["faces" if kind == "face" else "edges"]
                              if entry["reference"] == cad_reference)
        api_reference = {"preview_id": preview["id"], "kind": kind,
                         "entity_id": f"{cad_reference['part_id']}/{cad_reference['element_id']}"}
        resolved = self.request("POST", f"/v1/previews/{preview['id']}/resolve", api_reference)
        self.assertEqual(resolved, {"api_reference": api_reference, "cad_reference": cad_reference,
                                    "locator": expected_entry})
        return api_reference

    def test_conversation_receipts_are_atomic_idempotent_and_independent_of_attempt_state(self):
        session = self.session()
        sid = session["id"]
        a = self.fake(self.start(session, 0))
        path = f"/v1/sessions/{sid}"
        messages = path + "/messages"
        state = self.request("GET", path)
        events = self.request("GET", path + "/events")
        annotation = self.annotate(a)
        source = {"kind": "annotation", "annotation_id": annotation["id"]}
        attachment = {"id": annotation["id"], "preview_id": a["id"], "source": source}
        payload = {"submission_id": str(uuid4()), "text": "Check this CAD detail.",
                   "attachments": [attachment]}
        bad = {**payload, "attachments": [attachment, {
            **attachment, "id": "unknown", "source": {**source, "annotation_id": "unknown"},
        }]}
        self.reject("POST", messages, bad, "invalid_reference", status=422)
        self.assertEqual(self.request("GET", messages), [])

        with ThreadPoolExecutor(max_workers=2) as pool:
            def submit():
                try:
                    reply = urllib.request.urlopen(urllib.request.Request(
                        self.url + messages, json.dumps(payload).encode(),
                        headers={"Content-Type": "application/json"}, method="POST",
                    ), timeout=10)
                    with reply:
                        return reply.status, json.load(reply)
                except urllib.error.HTTPError as error:
                    raise AssertionError(error.read().decode()) from error

            responses = list(pool.map(lambda _: submit(), range(2)))
        self.assertEqual(sorted(status for status, _ in responses), [200, 201])
        receipt = responses[0][1]
        self.assertEqual(responses[1][1], receipt)
        self.assertEqual(receipt["role"], "user")
        self.assertEqual(receipt["attachments"][0]["source"]["annotation"]["reference"], annotation["reference"])
        self.reject("POST", messages, {**payload, "text": "different"}, "submission_conflict")
        follow_up = self.request("POST", messages, {
            "submission_id": str(uuid4()), "text": "Follow-up text only.", "attachments": [],
        }, expected=201)
        self.assertEqual(self.request("GET", messages + f"?after={receipt['id']}"), [follow_up])
        self.assertEqual(self.request("GET", path), state)
        self.assertEqual(self.request("GET", path + "/events"), events)
        self.stop(self.api)
        self.start_api()
        self.assertEqual(self.request("GET", messages), [receipt, follow_up])
        self.assertEqual(self.request("POST", messages, payload), receipt)

    def test_cad_review_reports_missing_worker(self):
        request = {"operation": "section", "section_id": "cut", "revision": 7,
                   "origin_mm": [0, 0, 5.1], "normal": [0, 0, 1]}
        response = self.request("POST", "/v1/previews/selected/cad-review", request, expected=503)
        self.assertEqual(response["error"]["code"], "cad_unavailable")
        self.assertEqual(response["status"], "error")
        self.assertEqual((response["preview_id"], response["section_id"], response["revision"]),
                         ("selected", "cut", 7))

    def reject_snapshot_without_effects(self, attempt, payload, codes):
        session_path = f"/v1/sessions/{attempt['session_id']}"
        before = {suffix: self.request("GET", session_path + suffix)
                  for suffix in ("", "/previews", "/events?after=0")}
        error = self.request("POST", f"/v1/attempts/{attempt['id']}/previews", payload, expected=422)
        self.assertIn(error["error"]["code"], [codes] if isinstance(codes, str) else codes)
        for suffix, expected in before.items():
            self.assertEqual(self.request("GET", session_path + suffix), expected)

    def test_late_agent_cannot_replace_preview_or_checkpoint_and_restart_preserves_data(self):
        session = self.session()
        other_session = self.session()
        other_attempt = self.start(other_session, 0)
        first_attempt = self.start(session, 0)
        first = self.fake(first_attempt)
        annotation = self.annotate(first)
        old = self.start(session, 1, first["id"])
        waiting = self.fake(old, variant="v2", gated=True)
        winner = self.start(session, 2, first["id"])
        preview = self.fake(winner, variant="v2")
        checkpoint = {"step": "winner-only", "fixture_only": True}
        self.request("POST", f"/v1/attempts/{winner['id']}/checkpoint", {
            "input_revision": winner["input_revision"], "checkpoint": checkpoint,
        })
        events_before = self.request("GET", f"/v1/sessions/{session['id']}/events?after=0")
        repo = self.data_dir / "model-sources" / f"{session['model_uid']}.git"
        pins_before = subprocess.check_output(["git", "--git-dir", repo, "for-each-ref"])
        late = self.fake_result(waiting, expected=409, release=True)
        self.assertEqual(late["body"]["error"]["code"], "stale_attempt")
        self.assertEqual(subprocess.check_output(["git", "--git-dir", repo, "for-each-ref"]), pins_before)
        for suffix, extra in [
            ("checkpoint", {"checkpoint": {"step": "obsolete"}}),
            ("finish", {"outcome": "completed"}),
            ("events", {"preview_id": first["id"], "message": "obsolete"}),
        ]:
            self.reject("POST", f"/v1/attempts/{old['id']}/{suffix}",
                        {"input_revision": old["input_revision"], **extra}, "stale_attempt")
        current = self.request("GET", f"/v1/sessions/{session['id']}")
        self.assertEqual(current["current_preview_id"], preview["id"])
        self.assertEqual(current["current_attempt_id"], winner["id"])
        self.assertEqual(current["checkpoint"], checkpoint)
        self.assertEqual(self.request("GET", f"/v1/sessions/{session['id']}/events?after=0"), events_before)
        self.assertEqual(self.request("GET", f"/v1/attempts/{old['id']}")["state"], "superseded")
        initial_bytes, winner_bytes = self.download(first), self.download(preview)
        self.assertNotEqual(initial_bytes, winner_bytes)
        for attempt in (first_attempt, old, winner):
            for scratch_file in pathlib.Path(attempt["workspace_path"]).rglob("*"):
                if scratch_file.is_file():
                    scratch_file.write_bytes(b"agent changed scratch after archive")
        self.assertEqual(self.download(first), initial_bytes)
        self.assertEqual(self.download(preview), winner_bytes)
        self.assert_snapshot_assets(first, "v1")
        self.assert_snapshot_assets(preview, "v2")
        # Session B's already-running attempt survives session A's replacement.
        other_preview = self.fake(other_attempt)
        self.assertEqual(self.request("GET", f"/v1/sessions/{other_session['id']}")["current_preview_id"], other_preview["id"])
        self.stop(self.api)
        self.start_api()
        self.assertEqual(self.request("GET", f"/v1/sessions/{session['id']}"), current)
        self.assertEqual(self.request("GET", f"/v1/previews/{first['id']}/annotations"), [annotation])
        self.assertEqual(self.request("GET", f"/v1/sessions/{session['id']}/events?after=0"), events_before)
        self.assertEqual(self.download(first), initial_bytes)
        self.assertEqual(self.download(preview), winner_bytes)
        self.assert_snapshot_assets(first, "v1")
        self.assert_snapshot_assets(preview, "v2")
        for candidate, variant in ((first, "v1"), (preview, "v2")):
            for kind in ("face", "edge"):
                self.assert_native_resolve(candidate, variant, kind)
        versions = self.request("GET", f"/v1/sessions/{session['id']}/previews")
        self.assertEqual([item["id"] for item in versions], [first["id"], preview["id"]])
        self.assertEqual(preview["base_preview_id"], first["id"])

    def test_annotations_are_bound_to_explicit_version_and_base_cannot_cross_session(self):
        session = self.session()
        first = self.fake(self.start(session, 0))
        first_annotation = self.annotate(first)
        second = self.fake(self.start(session, 1, first["id"]), variant="v2")
        second_annotation = self.annotate(second)
        # Identical entity names are intentionally valid in both versions.
        self.assertEqual(first_annotation["reference"]["entity_id"], second_annotation["reference"]["entity_id"])
        for reference in [
            {"preview_id": first["id"], "kind": "face", "entity_id": "fan-seat/face-0011"},
            {"preview_id": second["id"], "kind": "face", "entity_id": "fan-seat/unknown"},
            {"preview_id": second["id"], "kind": "edge", "entity_id": "fan-seat/face-0011"},
        ]:
            self.reject("POST", f"/v1/previews/{second['id']}/annotations",
                        {"reference": reference, "text": "must not be rebound"}, "invalid_reference", 422)
        self.assertEqual(self.request("GET", f"/v1/previews/{first['id']}/annotations"), [first_annotation])
        self.assertEqual(self.request("GET", f"/v1/previews/{second['id']}/annotations"), [second_annotation])
        other = self.session()
        for base in (first["id"], "nonexistent-preview"):
            self.reject("POST", f"/v1/sessions/{other['id']}/attempts", {
                "expected_input_revision": 0, "base_preview_id": base, "goal": "invalid base",
            }, "invalid_reference", 422)
        self.assertEqual(self.request("GET", f"/v1/sessions/{other['id']}"), other)

    def test_snapshot_identity_artifacts_and_native_face_edge_resolution(self):
        session = self.session()
        first = self.fake(self.start(session, 0))
        second = self.fake(self.start(session, 1, first["id"]), variant="v2")
        stored_annotations = {}
        for preview, variant in ((first, "v1"), (second, "v2")):
            self.assert_snapshot_assets(preview, variant)
            annotations = []
            for kind in ("face", "edge"):
                reference = self.assert_native_resolve(preview, variant, kind)
                annotations.append(self.annotate(preview, reference))
            stored_annotations[preview["id"]] = annotations
        self.assertEqual(second["base_preview_id"], first["id"])
        for kind in ("face", "edge"):
            wrong_reference = self.assert_native_resolve(first, "v1", kind)
            self.reject("POST", f"/v1/previews/{second['id']}/resolve", wrong_reference,
                        "invalid_reference", 422)
        raw_cad_ref = json.loads((fixture_dir("v1") / "references" / "face.json").read_bytes())
        self.reject("POST", f"/v1/previews/{first['id']}/resolve", raw_cad_ref, "bad_input", 422)
        self.stop(self.api)
        self.start_api()
        for preview, variant in ((first, "v1"), (second, "v2")):
            restored = self.request("GET", f"/v1/previews/{preview['id']}")
            self.assertEqual(restored, preview)
            self.assert_snapshot_assets(restored, variant)
            self.assertEqual(self.request("GET", f"/v1/previews/{preview['id']}/annotations"),
                             stored_annotations[preview["id"]])
            for kind in ("face", "edge"):
                self.assert_native_resolve(restored, variant, kind)

    def test_source_git_and_sqlite_failures_cannot_publish_or_complete(self):
        session = self.session()
        root = f"/v1/sessions/{session['id']}"
        first = self.start(session, 0)
        first_path = f"/v1/attempts/{first['id']}/previews"
        first_payload = {**self.preview_body(first), "complete": True}
        git_store = self.data_dir / "model-sources"
        git_store.write_bytes(b"git destination cannot be a file")
        state, events = self.request("GET", root), self.request("GET", root + "/events")
        self.reject("POST", first_path, first_payload, "source_git_unavailable", 503)
        self.assertEqual(self.request("GET", root + "/previews"), [])
        self.assertEqual(self.request("GET", root), state)
        self.assertEqual(self.request("GET", root + "/events"), events)
        self.assertEqual(self.request("GET", f"/v1/attempts/{first['id']}")["state"], "running")
        git_store.unlink()
        a = self.request("POST", first_path, first_payload, expected=201)
        self.assertEqual(a["model_uid"], session["model_uid"])
        source_path = f"/v1/previews/{a['id']}/source-version"
        source = self.request("GET", source_path)["source"]
        self.assertEqual(source["source_commit_id"], a["source_commit_id"])
        self.assertIsNone(source["parent_commit_id"])
        repo = git_store / f"{a['model_uid']}.git"
        self.assertEqual(subprocess.check_output(["git", "--git-dir", repo, "show",
                                                  f"{a['source_commit_id']}:source/model.py"]),
                         a["source_python"].encode())

        second = self.start(session, 1, a["id"])
        path = f"/v1/attempts/{second['id']}/previews"
        payload = {**self.preview_body(second, variant="v2"), "complete": True}
        with sqlite3.connect(self.data_dir / "state.sqlite3") as db:
            db.execute("CREATE TRIGGER reject_source_commit BEFORE INSERT ON preview_source_commits "
                       "BEGIN SELECT RAISE(ABORT,'isolate a post-Git rollback'); END")
        state, events = self.request("GET", root), self.request("GET", root + "/events")
        self.reject("POST", path, payload, "internal_error", 500)
        pins = subprocess.check_output(["git", "--git-dir", repo, "for-each-ref",
                                        "--format=%(refname)", "refs/marker/previews"]).decode().splitlines()
        hidden, = [pin.rsplit("/", 1)[1] for pin in pins if not pin.endswith(a["id"])]
        self.stop(self.api)
        self.start_api()
        self.assertEqual(self.request("GET", root), state)
        self.assertEqual(self.request("GET", root + "/events"), events)
        self.assertEqual(self.request("GET", root + "/previews"), [a])
        self.reject("GET", f"/v1/previews/{hidden}/source-version", None, "not_found", 404)
        self.assertEqual(self.request("GET", source_path)["source"], source)
        with sqlite3.connect(self.data_dir / "state.sqlite3") as db:
            db.execute("DROP TRIGGER reject_source_commit")
        b = self.request("POST", path, payload, expected=201)
        lineage = self.request("GET", f"/v1/previews/{b['id']}/source-version")["source"]
        self.assertEqual(lineage["parent_commit_id"], a["source_commit_id"])
        self.assertEqual(lineage["source_commit_id"], b["source_commit_id"])

    def test_fork_preserves_old_history_and_recovers_the_committed_git_head(self):
        parent = self.session()
        sid = parent["id"]
        path = f"/v1/sessions/{sid}"
        first = self.start(parent, 0)
        a = self.request("POST", f"/v1/attempts/{first['id']}/previews",
                         {**self.preview_body(first), "complete": True}, expected=201)
        annotation = self.annotate(a)
        running = self.start(parent, 1, a["id"])
        active = f"/v1/attempts/{running['id']}/previews"
        b = self.request("POST", active, self.preview_body(running, variant="v2"), expected=201)
        old_status = self.request("GET", path)
        repo = self.data_dir / "model-sources" / f"{parent['model_uid']}.git"

        def git(*args):
            return subprocess.check_output(["git", "--git-dir", repo, *args], text=True).strip()

        request = {"request_id": str(uuid4()), "preview_id": a["id"]}
        with sqlite3.connect(self.data_dir / "state.sqlite3") as db:
            db.execute("CREATE TRIGGER refuse_child BEFORE INSERT ON source_branches WHEN NEW.request_id IS NOT NULL "
                       "BEGIN SELECT RAISE(ABORT,'do not materialize an uncommitted fork'); END")
        self.reject("POST", path + "/forks", request, "internal_error", 500)
        self.assertEqual(git("for-each-ref", "--format=%(refname)", "refs/heads/marker"), "")
        self.assertEqual(self.request("GET", path + "/source-branch"), {"branch": None})
        with sqlite3.connect(self.data_dir / "state.sqlite3") as db:
            db.execute("DROP TRIGGER refuse_child")

        forked = self.request("POST", path + "/forks", request, expected=201)
        child, fork = forked["session"], forked["branch"]
        child_path = f"/v1/sessions/{child['id']}"
        main = self.request("GET", path + "/source-branch")["branch"]
        self.assertEqual(self.request("GET", path), old_status)
        self.assertEqual(main["head_preview_id"], b["id"])
        self.assertEqual(git("rev-parse", main["git_ref"]), b["source_commit_id"])
        self.assertEqual(git("rev-parse", fork["git_ref"]), a["source_commit_id"])
        self.assertEqual(child["current_preview_id"], a["id"])
        self.assertEqual(child["input_revision"], 0)
        self.assertNotEqual(child["model_uid"], parent["model_uid"])
        self.assertEqual(fork["repository_uid"], parent["model_uid"])
        self.assertEqual(self.request("GET", child_path + "/previews"), [a])
        self.assertEqual(self.request("GET", child_path + "/messages"), [])
        self.assertEqual(self.request("POST", path + "/forks", request), forked)
        self.reject("POST", path + "/forks", {**request, "preview_id": b["id"]}, "fork_request_conflict")
        self.reject("POST", child_path + "/attempts",
                    {"expected_input_revision": 0, "base_preview_id": b["id"], "goal": "foreign base"},
                    "invalid_reference", 422)
        self.reject("POST", path + "/attempts",
                    {"expected_input_revision": 2, "base_preview_id": a["id"], "goal": "old base"},
                    "source_branch_head_conflict")

        # Enrollment preserves an eligible running attempt. Its next snapshot
        # builds from its fixed CAD base A but inherits the actual Git head B.
        parent_next = self.request("POST", active, {**self.preview_body(running, variant="v2"), "complete": True}, expected=201)
        self.assertEqual(git("rev-parse", parent_next["source_commit_id"] + "^"), b["source_commit_id"])
        self.assertEqual(git("rev-parse", main["git_ref"]), parent_next["source_commit_id"])
        self.assertEqual(git("rev-parse", fork["git_ref"]), a["source_commit_id"])

        child_attempt = self.start(child, 0, a["id"])
        child_write = f"/v1/attempts/{child_attempt['id']}/previews"
        payload = {**self.preview_body(child_attempt, variant="v2"), "complete": True}
        # The pin and SQL transaction succeed. Only Git branch ref publication
        # is interrupted, so startup must recover it from the recorded old tip.
        lock = repo / (fork["git_ref"] + ".lock")
        lock.touch(exist_ok=False)
        try:
            child_next = self.request("POST", child_write, payload, expected=201)
            self.assertTrue(child_next.pop("source_branch_ref_pending"))
            self.assertEqual(git("rev-parse", fork["git_ref"]), a["source_commit_id"])
        finally:
            lock.unlink()
        self.stop(self.api)
        self.start_api()
        self.assertEqual(git("rev-parse", fork["git_ref"]), child_next["source_commit_id"])
        self.assertEqual(git("rev-parse", child_next["source_commit_id"] + "^"), a["source_commit_id"])
        self.assertEqual(git("rev-parse", main["git_ref"]), parent_next["source_commit_id"])
        self.assertEqual(self.request("GET", child_path + "/previews"), [a, child_next])
        self.assertEqual(self.request("GET", f"/v1/previews/{a['id']}/annotations"), [annotation])
        self.reject("POST", child_write, payload, "stale_attempt")

        git("update-ref", fork["git_ref"], parent_next["source_commit_id"])
        self.reject("GET", child_path + "/source-branch", None, "source_branch_conflict")
        self.reject("POST", child_path + "/attempts",
                    {"expected_input_revision": 1, "base_preview_id": child_next["id"], "goal": "sync before starting"},
                    "source_branch_conflict")
        self.assertEqual(self.request("GET", child_path)["input_revision"], 1)
        self.assertEqual(git("rev-parse", fork["git_ref"]), parent_next["source_commit_id"])
        self.assertEqual(self.request("GET", child_path + "/previews"), [a, child_next])

    def test_concurrent_fork_retries_create_one_session_even_when_git_is_pending(self):
        parent = self.session()
        sid = parent["id"]
        attempt = self.start(parent, 0)
        preview = self.request("POST", f"/v1/attempts/{attempt['id']}/previews",
                               {**self.preview_body(attempt), "complete": True}, expected=201)
        path = f"/v1/sessions/{sid}/forks"
        payload = {"request_id": str(uuid4()), "preview_id": preview["id"]}

        def race():
            barrier = threading.Barrier(4)

            def submit():
                request = urllib.request.Request(self.url + path, data=json.dumps(payload).encode(),
                                                 headers={"Content-Type": "application/json"})
                barrier.wait(timeout=10)
                try:
                    response = urllib.request.urlopen(request, timeout=10)
                except urllib.error.HTTPError as error:
                    response = error
                with response:
                    return response.status, json.load(response)

            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(submit) for _ in range(4)]
                return [future.result(timeout=15) for future in futures]

        repo = self.data_dir / "model-sources" / f"{parent['model_uid']}.git"
        lock = repo / "refs" / "heads" / "marker" / f"{sid}.lock"
        lock.parent.mkdir(parents=True)
        lock.touch(exist_ok=False)
        try:
            for status, response in race():
                self.assertEqual(status, 503)
                self.assertEqual(response["error"]["code"], "source_branch_pending")
            with sqlite3.connect(self.data_dir / "state.sqlite3") as db:
                child, = db.execute("SELECT session_id FROM source_branches WHERE request_id=?",
                                    (payload["request_id"],)).fetchone()
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone(), (2,))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM source_branches WHERE synced_commit_id IS NULL")
                                 .fetchone(), (2,))
            self.assertEqual(self.request("GET", f"/v1/sessions/{child}")["current_preview_id"], preview["id"])
            self.stop(self.api)
        finally:
            lock.unlink()

        self.start_api()
        recovered = race()
        for status, response in recovered:
            self.assertEqual(status, 200)
            self.assertEqual(response["session"]["id"], child)
            self.assertEqual(response["branch"]["head_commit_id"], preview["source_commit_id"])
        self.assertEqual(subprocess.check_output(
            ["git", "--git-dir", repo, "rev-parse", f"refs/heads/marker/{child}"], text=True).strip(),
            preview["source_commit_id"])

        payload["request_id"] = str(uuid4())
        results = race()
        self.assertEqual(sorted(status for status, _ in results), [200, 200, 200, 201])
        children = {body["session"]["id"] for _, body in results}
        self.assertEqual(len(children), 1)
        self.assertNotIn(child, children)
        with sqlite3.connect(self.data_dir / "state.sqlite3") as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sessions").fetchone(), (3,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM source_branches WHERE synced_commit_id=?",
                                        (preview["source_commit_id"],)).fetchone(), (3,))

    def test_mixed_assets_and_source_hashes_are_rejected_without_publishing(self):
        session = self.session()
        attempt = self.start(session, 0)
        self.fake(attempt)
        for name in ("model.stl", "model.glb", "geometry-index.json"):
            with self.subTest(mixed_artifact=name):
                payload = self.preview_body(attempt)
                payload["snapshot"]["artifacts"][name] = encode((fixture_dir("v2") / name).read_bytes())
                self.reject_snapshot_without_effects(attempt, payload, "snapshot_mismatch")
        payload = self.preview_body(attempt)
        payload["snapshot"]["source_files"]["model.py"] = encode(b"# different source\n")
        self.reject_snapshot_without_effects(attempt, payload, "snapshot_mismatch")
        payload = self.preview_body(attempt)
        manifest = json.loads(decode(payload["snapshot"]["manifest_base64"]))
        manifest["source"]["sha256"] = "0" * 64
        payload["snapshot"]["manifest_base64"] = encode(json.dumps(manifest).encode())
        self.reject_snapshot_without_effects(attempt, payload, "snapshot_mismatch")
        payload = self.preview_body(attempt)
        manifest = json.loads(decode(payload["snapshot"]["manifest_base64"]))
        manifest["artifacts"]["model.glb"]["bytes"] += 1
        payload["snapshot"]["manifest_base64"] = encode(json.dumps(manifest).encode())
        self.reject_snapshot_without_effects(attempt, payload, "snapshot_mismatch")

    def test_required_bundle_members_and_legacy_loose_payload(self):
        session = self.session()
        attempt = self.start(session, 0)
        legacy = {"input_revision": 1, "source_python": "# loose source",
                  "parameters": {}, "geometry_refs": [], "stl_base64": ""}
        self.reject_snapshot_without_effects(attempt, legacy, "bad_input")
        for name in ("manifest_base64", "artifacts", "source_files"):
            payload = self.preview_body(attempt)
            del payload["snapshot"][name]
            self.reject_snapshot_without_effects(attempt, payload, "bad_input")
        for name in ("model.glb", "model.brep", "geometry-index.json", "references/face.json"):
            with self.subTest(missing_artifact=name):
                payload = self.preview_body(attempt)
                del payload["snapshot"]["artifacts"][name]
                self.reject_snapshot_without_effects(attempt, payload, ("invalid_snapshot", "snapshot_mismatch"))
        for name in ("inventory.json", "model.py", "requirements.txt"):
            with self.subTest(missing_source=name):
                payload = self.preview_body(attempt)
                del payload["snapshot"]["source_files"][name]
                self.reject_snapshot_without_effects(attempt, payload, ("invalid_snapshot", "snapshot_mismatch"))
        payload = self.preview_body(attempt)
        payload["snapshot"]["artifacts"]["../escape.stl"] = encode(b"must not become a path")
        self.reject_snapshot_without_effects(attempt, payload, ("invalid_snapshot", "snapshot_mismatch"))
        payload = self.preview_body(attempt)
        payload["snapshot"]["source_files"]["../outside.py"] = encode(b"pass")
        self.reject_snapshot_without_effects(attempt, payload, ("invalid_snapshot", "snapshot_mismatch"))
        preview = self.fake(attempt)
        self.assert_snapshot_assets(preview, "v1")

    def test_glb_external_dependencies_and_structural_mismatch_are_rejected(self):
        session = self.session()
        attempt = self.start(session, 0)
        mutations = {
            "external buffer": lambda doc: doc["buffers"][0].update(uri="https://invalid.example/model.bin"),
            "external image": lambda doc: doc.update(images=[{"uri": "texture.png"}]),
            "buffer view overrun": lambda doc: doc["bufferViews"][0].update(byteOffset=10**9),
            "accessor overrun": lambda doc: doc["accessors"][0].update(count=10**9),
        }
        for name, mutate in mutations.items():
            with self.subTest(glb=name):
                payload = self.preview_body(attempt)
                modify_glb(payload["snapshot"], mutate)
                self.reject_snapshot_without_effects(attempt, payload, "invalid_snapshot")
        for name, mutate in {
            "triangle range": lambda index: index["faces"][0].update(stl_triangle_start=10**9),
            "invalid GLB node": lambda index: index["faces"][0].update(glb_node=10**9),
            "cross-version index identity": lambda index: index["identity"].update(preview_id="other-preview"),
        }.items():
            with self.subTest(index=name):
                payload = self.preview_body(attempt)
                index = json.loads(decode(payload["snapshot"]["artifacts"]["geometry-index.json"]))
                mutate(index)
                replace_artifact(payload["snapshot"], "geometry-index.json", json.dumps(index).encode())
                self.reject_snapshot_without_effects(attempt, payload, ("invalid_snapshot", "snapshot_mismatch"))

    def test_manifest_base_must_match_selected_api_preview(self):
        session = self.session()
        no_base = self.start(session, 0)
        self.reject_snapshot_without_effects(no_base, self.preview_body(no_base, variant="v2"), "snapshot_mismatch")
        first = self.fake(no_base)
        with_base = self.start(session, 1, first["id"])
        self.reject_snapshot_without_effects(with_base, self.preview_body(with_base), "snapshot_mismatch")
        second = self.fake(with_base, variant="v2")
        wrong_base = self.start(session, 2, second["id"])
        self.reject_snapshot_without_effects(wrong_base, self.preview_body(wrong_base, variant="v2"), "snapshot_mismatch")

    def test_binary_stl_preserves_arbitrary_header_and_rejects_invalid_triangles(self):
        session = self.session()
        attempt = self.start(session, 0)
        original = (fixture_dir("v1") / "model.stl").read_bytes()
        # Fresh database: a CAD identity cannot subsequently bind another manifest.
        # Normal binary headers are covered by the unmodified A/B fixture uploads.
        changed = b"solid binary\n".ljust(80, b"\0") + original[80:]
        preview = self.request("POST", f"/v1/attempts/{attempt['id']}/previews",
                               self.preview_body(attempt, changed), expected=201)
        self.assertEqual(self.download(preview), changed)
        # Rehash altered bytes in the manifest to exercise validation past digest binding.
        def edit_floats(offset, values):
            changed = bytearray(original)
            struct.pack_into("<" + "f" * len(values), changed, offset, *values)
            return bytes(changed)
        invalid_models = {
            "degenerate": edit_floats(96, [0.0] * 9),
            "nonfinite vertex": edit_floats(96, [float("nan")]),
            "nonfinite normal": edit_floats(84, [float("inf")]),
            "truncated": original[:-1],
            "absurd triangle count": original[:80] + struct.pack("<I", 0xFFFFFFFF) + original[84:],
            "empty": b"",
        }
        for name, model in invalid_models.items():
            with self.subTest(model=name):
                self.reject_snapshot_without_effects(attempt, self.preview_body(attempt, model),
                                                     ("invalid_snapshot", "invalid_model"))
        self.assertEqual(self.download(preview), changed)

    def test_cad_identity_cannot_silently_bind_different_manifest_in_any_session(self):
        session = self.session()
        attempt = self.start(session, 0)
        first = self.fake(attempt)
        repeat = self.request("POST", f"/v1/attempts/{attempt['id']}/previews",
                              self.preview_body(attempt), expected=201)
        self.assertNotEqual(first["id"], repeat["id"])
        self.assertEqual(first["cad_identity"], repeat["cad_identity"])
        self.assertEqual(first["snapshot"]["manifest_sha256"], repeat["snapshot"]["manifest_sha256"])
        self.assert_snapshot_assets(repeat, "v1")
        original = (fixture_dir("v1") / "model.stl").read_bytes()
        changed = b"different valid binary header".ljust(80, b"\0") + original[80:]
        self.reject_snapshot_without_effects(attempt, self.preview_body(attempt, changed), "snapshot_mismatch")
        other_attempt = self.start(self.session(), 0)
        self.reject_snapshot_without_effects(other_attempt, self.preview_body(other_attempt, changed), "snapshot_mismatch")
        self.assertEqual(self.download(first), original)
        self.assertEqual(self.download(repeat), original)

    def test_concurrent_edits_only_start_one_attempt_at_expected_revision(self):
        session = self.session()
        barrier = threading.Barrier(2)

        def competing_start(goal):
            request = urllib.request.Request(
                self.url + f"/v1/sessions/{session['id']}/attempts",
                data=json.dumps({"expected_input_revision": 0, "base_preview_id": None,
                                 "goal": goal}).encode(),
                method="POST", headers={"Content-Type": "application/json"},
            )
            barrier.wait(timeout=10)
            try:
                response = urllib.request.urlopen(request, timeout=10)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                return response.status, json.loads(response.read())

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(competing_start, goal) for goal in ("concurrent edit A", "concurrent edit B")]
            results = [future.result(timeout=15) for future in futures]
        self.assertEqual(sorted(status for status, _ in results), [201, 409])
        winner = next(body for status, body in results if status == 201)
        rejected = next(body for status, body in results if status == 409)
        self.assertEqual(rejected["error"]["code"], "revision_conflict")
        current = self.request("GET", f"/v1/sessions/{session['id']}")
        self.assertEqual(current["current_attempt_id"], winner["id"])
        self.assertEqual(current["input_revision"], 1)
        self.assertEqual(current["state"], "running")
        self.assertIsNone(current["current_preview_id"])
        self.assertIsNone(current["checkpoint"])
        self.assertEqual(self.request("GET", f"/v1/attempts/{winner['id']}"), winner)
        events = self.request("GET", f"/v1/sessions/{session['id']}/events?after=0")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "attempt_started")
        self.assertEqual(events[0]["attempt_id"], winner["id"])
        # The accepted attempt remains usable after the other request is rejected.
        preview = self.fake(winner)
        current = self.request("GET", f"/v1/sessions/{session['id']}")
        self.assertEqual(current["current_attempt_id"], winner["id"])
        self.assertEqual(current["current_preview_id"], preview["id"])
        self.assertEqual(current["input_revision"], 1)

    def test_revisions_fence_all_agent_writes_and_terminal_attempts_cannot_publish(self):
        session = self.session()
        attempt = self.start(session, 0)
        self.reject("POST", f"/v1/sessions/{session['id']}/attempts", {
            "expected_input_revision": 0, "base_preview_id": None, "goal": "lost edit",
        }, "revision_conflict")
        wrong_revision = attempt["input_revision"] + 1
        inputs = [
            ("previews", {**self.preview_body(attempt), "input_revision": wrong_revision}),
            ("checkpoint", {"input_revision": wrong_revision, "checkpoint": {"x": 1}}),
            ("finish", {"input_revision": wrong_revision, "outcome": "completed"}),
            ("events", {"input_revision": wrong_revision, "preview_id": None, "message": "wrong revision"}),
        ]
        for suffix, payload in inputs:
            self.reject("POST", f"/v1/attempts/{attempt['id']}/{suffix}", payload, "stale_attempt")
        self.assertIsNone(self.request("GET", f"/v1/sessions/{session['id']}")["checkpoint"])
        preview = self.fake(attempt)
        finished = self.request("POST", f"/v1/attempts/{attempt['id']}/finish", {
            "input_revision": attempt["input_revision"], "outcome": "completed",
        })
        self.assertEqual(finished["state"], "completed")
        self.assertEqual(self.request("GET", f"/v1/sessions/{session['id']}")["state"], "idle")
        self.request("POST", f"/v1/attempts/{attempt['id']}/previews", self.preview_body(attempt), expected=409)
        self.request("POST", f"/v1/attempts/{attempt['id']}/checkpoint", {
            "input_revision": attempt["input_revision"], "checkpoint": {"late": True},
        }, expected=409)
        event = self.request("POST", f"/v1/attempts/{attempt['id']}/events", {
            "input_revision": attempt["input_revision"], "preview_id": preview["id"],
            "message": "supplement after completion still belongs to this preview",
        }, expected=201)
        self.assertEqual(event["preview_id"], preview["id"])
        self.start(session, 1, preview["id"])
        self.reject("POST", f"/v1/attempts/{attempt['id']}/events", {
            "input_revision": attempt["input_revision"], "preview_id": preview["id"], "message": "now stale",
        }, "stale_attempt")

    def test_view_ink_keeps_model_binding_and_only_stores_normalized_points(self):
        session = self.session()
        root = f"/v1/sessions/{session['id']}"
        attempt = self.start(session, 0)
        a = self.fake(attempt)
        b = self.fake(self.start(session, attempt["input_revision"], a["id"]), variant="v2")
        frame = {
            "kind": "model",
            "pose": {"target": [0, 0, 0], "position": [0, 0, 1], "zoom": 1},
            "glb_sha256": next(item["sha256"] for item in a["snapshot"]["artifacts"] if item["name"] == "model.glb"),
        }
        source = {"kind": "view_ink", "drawing": "lasso", "frame": frame,
                  "points": [[0.2, 0.2], [0.5, 0.4], [0.2, 0.6]], "aspect": 1.5}
        attachment = {"id": str(uuid4()), "preview_id": a["id"], "source": source}
        payload = {"submission_id": str(uuid4()), "text": "", "attachments": [attachment]}
        path = f"{root}/messages"
        receipt = self.request("POST", path, payload, expected=201)
        self.assertEqual(receipt["attachments"], [attachment])
        self.assertEqual(self.request("POST", path, payload), receipt)
        self.reject("POST", path, {**payload, "submission_id": str(uuid4()),
                                  "attachments": [{**attachment, "preview_id": b["id"]}]},
                    "invalid_reference", status=422)
        malformed = {**source, "points": [[0, 0], [1, 1], [0.25, 1.1]]}
        self.reject("POST", path, {**payload, "submission_id": str(uuid4()),
                                  "attachments": [{**attachment, "source": malformed}]},
                    "bad_input", status=422)
        self.assertEqual(self.request("GET", path), [receipt])
        self.assertEqual(self.request("GET", f"/v1/previews/{a['id']}/annotations"), [])

    def test_text_and_arrow_accept_only_verified_native_anchors(self):
        session = self.session()
        root = f"/v1/sessions/{session['id']}"
        attempt = self.start(session, 0)
        a = self.fake(attempt)
        b = self.fake(self.start(session, attempt["input_revision"], a["id"]), variant="v2")
        asset = next(item for item in a["snapshot"]["artifacts"] if item["name"] == "model.glb")
        frame = {"kind": "model", "pose": {"target": [0, 0, 0], "position": [0, 0, 1], "zoom": 1},
                 "glb_sha256": asset["sha256"]}
        edge = next(ref for ref in a["geometry_refs"] if ref["kind"] == "edge")
        anchor = {"kind": "model", "reference": {**edge, "preview_id": a["id"]}}
        plain = "Literal <b>label</b> https://example.invalid"
        source = {"kind": "view_ink", "drawing": "text", "frame": frame, "aspect": 1.5,
                  "points": [[0.2, 0.2]], "text": plain, "anchors": [anchor]}
        path = f"{root}/messages"

        def request_for(mark):
            return {"submission_id": str(uuid4()), "text": "", "attachments": [
                {"id": str(uuid4()), "preview_id": a["id"], "source": mark}]}

        accepted = self.request("POST", path, request_for(source), expected=201)
        saved = accepted["attachments"][0]["source"]
        self.assertEqual(saved["text"], plain)
        self.assertEqual(saved["anchors"][0]["reference"], anchor["reference"])
        self.assertEqual(saved["anchors"][0]["cad_reference"]["preview_id"], a["cad_identity"]["preview_id"])
        bad_anchor = {**anchor, "reference": {**anchor["reference"], "preview_id": b["id"]}}
        self.reject("POST", path, request_for({**source, "anchors": [bad_anchor]}),
                    "invalid_reference", status=422)
        self.reject("POST", path, request_for({**source, "text": " "}), "bad_input", status=422)
        arrow = {key: value for key, value in source.items() if key != "text"}
        arrow.update(drawing="arrow", points=[[0.3, 0.1], [0.4, 0.4]], anchors=[anchor, None])
        self.reject("POST", path, request_for({**arrow, "anchors": [anchor]}), "bad_input", status=422)
        receipt = self.request("POST", path, request_for(arrow), expected=201)
        self.assertIsNone(receipt["attachments"][0]["source"]["anchors"][1])
        self.assertEqual(self.request("GET", path), [accepted, receipt])

    def test_preview_supplement_retries_and_replay_after_restart(self):
        session = self.session()
        root = f"/v1/sessions/{session['id']}"
        attempt = self.start(session, 0)
        preview = self.fake(attempt)
        path = f"/v1/attempts/{attempt['id']}/previews/{preview['id']}/supplements"
        before = self.request("GET", root)
        payload = {"input_revision": attempt["input_revision"], "submission_id": str(uuid4()),
                   "material": {"kind": "text", "text": "Archived candidate inspection"}}
        barrier = threading.Barrier(2)

        def submit():
            request = urllib.request.Request(self.url + path, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json"})
            barrier.wait(timeout=10)
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.load(response)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [future.result(timeout=15) for future in (pool.submit(submit), pool.submit(submit))]
        self.assertEqual(sorted((first[0], second[0])), [200, 201])
        event = first[1]
        self.assertEqual(event, second[1])
        self.assertEqual(event["preview_id"], preview["id"])
        self.assertEqual(event["kind"], "supplement")
        self.assertEqual(self.request("GET", root), before)
        self.assertEqual(self.request("GET", f"/v1/previews/{preview['id']}"), preview)
        self.reject("POST", path, {**payload, "material": {"kind": "text", "text": "different"}},
                    "supplement_conflict")
        self.stop(self.api)
        self.start_api()
        replay = self.request("GET", f"{root}/events?after={event['id'] - 1}")
        self.assertEqual(replay, [event])
        self.assertEqual(self.request("POST", path, payload), event)
        self.start(session, attempt["input_revision"], preview["id"])
        self.reject("POST", path, payload, "stale_attempt")

    def test_append_only_event_replay_and_explicit_preview_binding(self):
        session = self.session()
        attempt = self.start(session, 0)
        before = self.request("POST", f"/v1/attempts/{attempt['id']}/events", {
            "input_revision": attempt["input_revision"], "preview_id": None, "message": "fixture preparation",
        }, expected=201)
        preview = self.fake(attempt)
        snapshot = self.request("GET", f"/v1/previews/{preview['id']}")
        for message in ("first explanation", "second explanation"):
            self.request("POST", f"/v1/attempts/{attempt['id']}/events", {
                "input_revision": attempt["input_revision"], "preview_id": preview["id"], "message": message,
            }, expected=201)
        events = self.request("GET", f"/v1/sessions/{session['id']}/events?after=0")
        suffix = self.request("GET", f"/v1/sessions/{session['id']}/events?after={before['id']}")
        self.assertEqual(suffix, [event for event in events if event["id"] > before["id"]])
        self.assertEqual(self.request("GET", f"/v1/previews/{preview['id']}"), snapshot)
        other = self.session()
        other_attempt = self.start(other, 0)
        self.reject("POST", f"/v1/attempts/{other_attempt['id']}/events", {
            "input_revision": other_attempt["input_revision"], "preview_id": preview["id"], "message": "wrong session",
        }, "invalid_reference", 422)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=pathlib.Path, default=BIN_DIR)
    options = parser.parse_args()
    BIN_DIR = options.bin_dir.resolve()
    for name in ("marker-api", "fake-agent"):
        if not (BIN_DIR / name).is_file():
            parser.error(f"missing {BIN_DIR / name}; run cargo build --bins first")
    unittest.main(argv=[__file__], verbosity=2)

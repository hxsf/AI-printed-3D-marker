#!/usr/bin/env python3
"""Black-box HTTP contract checks using the real API and separate fake Agent.

Run after `cargo build --bins`: python3 tests/http_contract.py
Only the Python standard library is required. No paid services or CAD sample.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import pathlib
import selectors
import struct
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request


ROOT = pathlib.Path(__file__).resolve().parents[1]
BIN_DIR = ROOT / "target" / "debug"
FIXTURES = ROOT / "fixtures" / "contract"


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
             "--bind", "127.0.0.1:0"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.processes.append(self.api)
        line = read_line(self.api)
        self.assertTrue(line.startswith("LISTENING http://"), line)
        self.url = line.removeprefix("LISTENING ")

    def request(self, method, path, body=None, expected=200, raw=False):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            self.url + path, data=data, method=method,
            headers={"Content-Type": "application/json"} if data is not None else {},
        )
        try:
            response = urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            content = response.read()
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
            "goal": "synthetic API contract check; no CAD validation",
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

    def preview_body(self, attempt, model=None):
        if model is None:
            model = (FIXTURES / "tetrahedron-v1.stl").read_bytes()
        return {
            "input_revision": attempt["input_revision"],
            "source_python": (FIXTURES / "tetrahedron.py").read_text(),
            "parameters": {"fixture_only": True, "edge_mm": 10},
            "geometry_refs": [{"kind": "face", "entity_id": "base"}],
            "stl_base64": base64.b64encode(model).decode(),
        }

    def download(self, preview):
        content = self.request("GET", preview["artifact"]["download_url"], raw=True)
        self.assertEqual(hashlib.sha256(content).hexdigest(), preview["artifact"]["sha256"])
        self.assertEqual(len(content), preview["artifact"]["byte_length"])
        return content

    def annotate(self, preview, reference=None):
        return self.request("POST", f"/v1/previews/{preview['id']}/annotations", {
            "reference": reference or {"preview_id": preview["id"], "kind": "face", "entity_id": "base"},
            "text": "Keep this comment on this exact synthetic version.",
        }, expected=201)

    def test_late_agent_cannot_replace_preview_or_checkpoint_and_restart_preserves_data(self):
        session = self.session()
        other_session = self.session()
        other_attempt = self.start(other_session, 0)
        first_attempt = self.start(session, 0)
        first = self.fake(first_attempt)
        annotation = self.annotate(first)
        old = self.start(session, 1, first["id"])
        waiting = self.fake(old, gated=True)
        winner = self.start(session, 2, first["id"])
        preview = self.fake(winner, variant="v2")
        checkpoint = {"step": "winner-only", "fixture_only": True}
        self.request("POST", f"/v1/attempts/{winner['id']}/checkpoint", {
            "input_revision": winner["input_revision"], "checkpoint": checkpoint,
        })
        events_before = self.request("GET", f"/v1/sessions/{session['id']}/events?after=0")
        late = self.fake_result(waiting, expected=409, release=True)
        self.assertEqual(late["body"]["error"]["code"], "stale_attempt")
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
            pathlib.Path(attempt["workspace_path"], "model.stl").write_bytes(b"agent changed scratch")
        self.assertEqual(self.download(first), initial_bytes)
        self.assertEqual(self.download(preview), winner_bytes)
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
            {"preview_id": first["id"], "kind": "face", "entity_id": "base"},
            {"preview_id": second["id"], "kind": "face", "entity_id": "unknown"},
            {"preview_id": second["id"], "kind": "edge", "entity_id": "base"},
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

    def test_missing_or_invalid_model_never_creates_successful_preview(self):
        session = self.session()
        attempt = self.start(session, 0)
        for invalid in (b"", b"only a description, not a model", b"solid empty\nendsolid empty\n"):
            self.reject("POST", f"/v1/attempts/{attempt['id']}/previews",
                        self.preview_body(attempt, invalid), "invalid_model", 422)
        self.assertEqual(self.request("GET", f"/v1/sessions/{session['id']}/previews"), [])
        self.assertIsNone(self.request("GET", f"/v1/sessions/{session['id']}")["current_preview_id"])
        preview = self.fake(attempt)
        self.assertEqual(self.download(preview), (FIXTURES / "tetrahedron-v1.stl").read_bytes())
        self.assertEqual(preview["source_python"], (FIXTURES / "tetrahedron.py").read_text())
        self.assertEqual(preview["parameters"], {"fixture_only": True, "edge_mm": 10})

    def test_binary_stl_preserves_arbitrary_header_and_rejects_invalid_triangles(self):
        session = self.session()
        attempt = self.start(session, 0)

        def binary_stl(header=b"binary contract fixture", normal=(0.0, 0.0, 1.0),
                       vertices=(0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0)):
            return header.ljust(80, b"\0") + struct.pack("<I12fH", 1, *normal, *vertices, 0)

        originals = []
        for header in (b"binary contract fixture", b"solid binary\n"):
            original = binary_stl(header)
            payload = self.preview_body(attempt, original)
            payload["source_python"] = (
                "# Test-only single triangle, no CAD evidence.\n"
                "import struct\n"
                f"model = {header!r}.ljust(80, b'\\0') + "
                "struct.pack('<I12fH', 1, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0)\n"
            )
            payload["parameters"] = {"fixture_only": True, "format": "binary_stl"}
            preview = self.request("POST", f"/v1/attempts/{attempt['id']}/previews",
                                   payload, expected=201)
            self.assertEqual(self.download(preview), original)
            self.assertEqual(preview["artifact"]["sha256"], hashlib.sha256(original).hexdigest())
            originals.append((preview, original))
        before = self.request("GET", f"/v1/sessions/{session['id']}")
        invalid_models = {
            "degenerate": binary_stl(vertices=(0, 0, 0, 1, 0, 0, 2, 0, 0)),
            "nonfinite vertex": binary_stl(vertices=(0, 0, 0, float("nan"), 0, 0, 0, 1, 0)),
            "nonfinite normal": binary_stl(normal=(0, float("inf"), 1)),
            "truncated": binary_stl()[:-1],
            "absurd triangle count": binary_stl()[:80] + struct.pack("<I", 0xFFFFFFFF) + binary_stl()[84:],
        }
        for name, model in invalid_models.items():
            with self.subTest(model=name):
                self.reject("POST", f"/v1/attempts/{attempt['id']}/previews",
                            self.preview_body(attempt, model), "invalid_model", 422)
        self.assertEqual(self.request("GET", f"/v1/sessions/{session['id']}"), before)
        self.assertEqual(len(self.request("GET", f"/v1/sessions/{session['id']}/previews")), 2)
        for preview, original in originals:
            self.assertEqual(self.download(preview), original)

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

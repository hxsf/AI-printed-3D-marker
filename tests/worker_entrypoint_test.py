#!/usr/bin/env python3
"""Worker lifecycle tests: synthetic API boundary and tiny local children, no CAD."""
import base64
import contextlib
from hashlib import sha256
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("worker_entrypoint", ROOT / "deploy/worker-entrypoint.py")
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)


class FakeAPI:
    """Only the queue/attempt contract. Never serves fake CAD or archive bytes."""
    url = "http://api.invalid:3000"

    def __init__(self):
        self.payload = b"synthetic step bytes"
        self.job = None
        self.owner = None
        self.claimed = False
        self.settled = False
        self.attempt_state = "running"
        self.calls = []
        self.fail_complete = False
        self.on_finish = None

    def setup(self, owner):
        self.owner = owner
        aid = str(uuid4())
        sid = str(uuid4())
        self.job = {"id": aid, "attempt_id": aid, "session_id": sid,
                    "input_revision": 1, "base_preview_id": None, "goal": "Import STEP",
                    "state": "claimed", "worker_id": owner, "attempt_state": "running",
                    "step": dict(attempt_id=aid, session_id=sid, project_id=str(uuid4()),
                                 sha256=sha256(self.payload).hexdigest(), byte_length=len(self.payload))}

    def current(self):
        return {**self.job, "state": "settled" if self.settled else self.job["state"],
                "attempt_state": self.attempt_state}

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == "/v1/worker/jobs/claim":
            if body["worker_id"] != self.owner:
                raise worker.APIError(409, "worker_owner_mismatch")
            if self.settled:
                return {"job": None, "resumed": False}
            if not self.claimed:
                self.job["state"] = "reserved"
            resumed, self.claimed = self.claimed, True
            return {"job": self.current(), "resumed": resumed}
        if path == f"/v1/worker/jobs/{self.job['id']}/confirm":
            assert body["worker_id"] == self.owner and body["input_revision"] == 1
            self.job["state"] = "claimed"
            return {"job": self.current(), "journal_id": body["journal_id"]}
        if path.startswith(f"/v1/worker/jobs/{self.job['id']}?"):
            assert self.owner in path
            return {"job": self.current()}
        if path == f"/v1/attempts/{self.job['id']}":
            return {**self.current(), "state": self.attempt_state}
        if path == f"/v1/worker/jobs/{self.job['id']}/step-input":
            assert body == worker.step_claim(self.job)
            return {"data_base64": base64.b64encode(self.payload).decode()}
        if path == f"/v1/worker/jobs/{self.job['id']}/step-result":
            assert body["claim"] == worker.step_claim(self.job)
            if body["outcome"] == "ready":
                assert body["snapshot"] == {"synthetic": True}
                self.attempt_state = "completed"
                return self.current()
            assert body["outcome"] == "failed"
            if self.on_finish:
                self.on_finish()
            self.attempt_state = "failed"
            return {**self.current(), "state": self.attempt_state}
        if path == f"/v1/worker/jobs/{self.job['id']}/complete":
            if self.fail_complete:
                raise worker.APIError(None, "api_unreachable")
            assert body == {"worker_id": self.owner, "input_revision": 1}
            assert self.attempt_state in worker.TERMINAL
            self.settled = True
            return {"job": self.current(), "released": True}
        raise AssertionError((method, path, body))


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="step-worker-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.api = FakeAPI()
        self.output = io.StringIO()
        self.capture = contextlib.redirect_stdout(self.output)
        self.capture.__enter__()
        self.addCleanup(self.capture.__exit__, None, None, None)

    def new_worker(self, mode="success"):
        executable = self.root / "cad_samples" / "step_origin.py"
        executable.parent.mkdir(exist_ok=True)
        executable.write_text(f'''
import json, os, pathlib, subprocess, sys, time
assert sys.stdin.buffer.read() == {self.api.payload!r}
w = pathlib.Path.cwd().parent
(w/'called').write_text(json.dumps({{'argv':sys.argv[1:],'environment_keys':sorted(os.environ)}}))
print('PRIVATE_SYNTHETIC_RAW_TOOL_ERROR',file=sys.stderr,flush=True)
mode={mode!r}
if mode=='success': print(json.dumps({{'synthetic': True}}))
if mode=='fail': sys.exit(7)
if mode=='wait':
    child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])
    (w/'grandchild').write_text(str(child.pid))
    time.sleep(60)
''')
        instance = worker.Worker(self.api, self.root / "work", sys.executable, self.root,
                                 poll_seconds=.01, task_timeout=3, stop_timeout=1)
        self.addCleanup(instance.close)
        if self.api.job is None:
            self.api.setup(instance.worker_id)
        return instance

    def active(self, instance, phase="running", exited=False, child=None):
        self.api.claimed = True
        self.api.job["state"] = "claimed"
        value = {"schema": worker.JOURNAL_SCHEMA, "worker_id": instance.worker_id,
                 "job": self.api.current(), "phase": phase, "child_group_exited": exited}
        if child:
            value["child"] = child
        instance.save(value)
        return value

    def assert_no_spawn(self):
        self.assertFalse(list((self.root / "work" / "attempts").glob("*/called")))

    def check_group_on_finish(self, instance):
        def before_finish():
            journal = worker.read_json(instance.active)
            self.assertTrue(journal["child_group_exited"])
            self.assertFalse(worker.group_live(journal["child"]["group"]))
        self.api.on_finish = before_finish

    def test_success_runs_once_acknowledges_and_uses_clean_environment(self):
        instance = self.new_worker()
        with patch.dict(os.environ, {"SYNTHETIC_PRIVATE_TOKEN": "do-not-forward"}):
            instance.step()
        instance.step()
        self.assertTrue(self.api.settled)
        files = list(instance.workspaces.glob("*/called"))
        self.assertEqual(len(files), 1)
        invocation = json.loads(files[0].read_text())
        self.assertNotIn("SYNTHETIC_PRIVATE_TOKEN", invocation["environment_keys"])
        self.assertNotIn("PRIVATE_SYNTHETIC", self.output.getvalue())
        saved = worker.read_json(instance.history / f"{self.api.job['id']}.json")
        self.assertEqual(saved["exit_code"], 0)
        self.assertTrue(saved["child_group_exited"])
        self.assertFalse(instance.active.exists())
        self.assertFalse(any(path.endswith("/step-result") and body["outcome"] == "failed"
                             for _, path, body in self.api.calls))

    def test_failed_child_is_confirmed_dead_before_failure_and_ack(self):
        instance = self.new_worker("fail")
        self.check_group_on_finish(instance)
        instance.step()
        saved = worker.read_json(instance.history / f"{self.api.job['id']}.json")
        self.assertEqual(saved["exit_code"], 7)
        self.assertEqual(self.api.attempt_state, "failed")
        self.assertTrue(self.api.settled)

    def test_network_loss_keeps_journal_and_restart_does_not_spawn_again(self):
        instance = self.new_worker()
        self.api.fail_complete = True
        with self.assertRaises(worker.APIError):
            instance.step()
        original = list(instance.workspaces.glob("*/called"))[0].read_bytes()
        self.assertTrue(instance.active.exists())
        owner = instance.worker_id
        instance.close()
        self.api.fail_complete = False
        replacement = self.new_worker()
        self.assertEqual(replacement.worker_id, owner)
        with patch.object(subprocess, "Popen", side_effect=AssertionError("must not spawn")):
            replacement.step()
        self.assertTrue(self.api.settled)
        self.assertEqual(list(replacement.workspaces.glob("*/called"))[0].read_bytes(), original)

    def test_recovered_exited_running_job_fails_without_rerun(self):
        instance = self.new_worker()
        self.active(instance, phase="exited", exited=True)
        with patch.object(subprocess, "Popen", side_effect=AssertionError("must not spawn")):
            instance.step()
        self.assertEqual(self.api.attempt_state, "failed")
        self.assertTrue(self.api.settled)
        self.assert_no_spawn()

    def test_unconfirmed_spawn_or_other_namespace_running_remains_blocked(self):
        instance = self.new_worker()
        for child in (None, {"pid": 999999, "group": 999999, "start_time": "1", "pid_namespace": "other"}):
            self.active(instance, phase="spawn_pending", child=child)
            with self.assertRaisesRegex(worker.Blocked, "child_exit_unconfirmed"):
                instance.step()
            self.assertTrue(instance.active.exists())
            self.assertFalse(self.api.settled)
            self.assert_no_spawn()
        self.assertFalse(any(path.endswith("/step-result") and body["outcome"] == "failed"
                             for _, path, body in self.api.calls))

    def test_terminal_other_namespace_only_acknowledges(self):
        instance = self.new_worker()
        self.api.attempt_state = "completed"
        self.active(instance, child={"pid": 999999, "group": 999999, "start_time": "1", "pid_namespace": "other"})
        instance.step()
        self.assertTrue(self.api.settled)
        self.assert_no_spawn()

    def test_missing_journal_on_resumed_claim_does_not_release(self):
        instance = self.new_worker()
        self.api.claimed = True
        with self.assertRaisesRegex(worker.Blocked, "claimed_job_has_no_local_journal"):
            instance.step()
        self.assertFalse(self.api.settled)
        self.assert_no_spawn()

    def test_directory_sync_failure_cannot_send_confirmation_even_on_restart(self):
        instance = self.new_worker()
        for _ in range(2):
            with patch.object(worker, "sync_directory", side_effect=OSError("sync failed")):
                with self.assertRaises(OSError):
                    instance.step()
            self.assertEqual(worker.read_json(instance.active)["phase"], "reserved")
            self.assertFalse(any(path.endswith("/confirm") for _, path, _ in self.api.calls))
            self.assert_no_spawn()
            instance.close()
            instance = self.new_worker()
        instance.step()
        self.assertTrue(self.api.settled)

    def test_confirmation_for_another_journal_cannot_start_cad(self):
        instance = self.new_worker()
        request = self.api.request

        def mismatched(method, path, body=None):
            reply = request(method, path, body)
            if path.endswith("/confirm"):
                reply["journal_id"] = str(uuid4())
            return reply

        with patch.object(self.api, "request", side_effect=mismatched):
            with self.assertRaisesRegex(worker.Blocked, "invalid_confirmation_receipt"):
                instance.step()
        self.assert_no_spawn()
        saved = worker.read_json(instance.active)
        self.assertEqual(saved["phase"], "reserved")
        instance.step()
        ids = [body["journal_id"] for _, path, body in self.api.calls if path.endswith("/confirm")]
        self.assertEqual(ids, [saved["journal_id"]] * 2)
        self.assertTrue(self.api.settled)

    def test_same_directory_lock_and_identity_missing_fail_closed(self):
        instance = self.new_worker()
        with self.assertRaisesRegex(worker.Blocked, "worker_directory_locked"):
            worker.Worker(self.api, instance.root)
        instance.close()
        (instance.root / "worker-id.json").unlink()
        with self.assertRaisesRegex(worker.Blocked, "worker_identity_missing"):
            worker.Worker(self.api, instance.root)

    def test_missing_step_and_wrong_attempt_binding_never_spawn(self):
        instance = self.new_worker()
        original = self.api.job.pop("step")
        with self.assertRaisesRegex(worker.Blocked, "unsupported_worker_job"):
            instance.step()
        self.assertFalse(self.api.settled)
        self.assert_no_spawn()
        self.api.job["step"] = original
        journal = self.active(instance, phase="claimed")
        with patch.object(instance, "attempt", side_effect=worker.Blocked("attempt_binding_mismatch")):
            with self.assertRaisesRegex(worker.Blocked, "attempt_binding_mismatch"):
                instance.execute(journal)
        self.assert_no_spawn()

    def test_stop_terminates_process_group_before_failure_and_ack(self):
        instance = self.new_worker("wait")
        failure = []
        def run():
            try:
                instance.step()
            except Exception as error:
                failure.append(error)
        thread = threading.Thread(target=run)
        thread.start()
        try:
            deadline = time.monotonic() + 3
            files = []
            while time.monotonic() < deadline:
                files = list(instance.workspaces.glob("*/grandchild"))
                if files:
                    break
                time.sleep(.01)
            self.assertTrue(files, "synthetic child did not start")
            self.check_group_on_finish(instance)
            instance.stop()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(failure, [])
            self.assertTrue(self.api.settled)
            saved = worker.read_json(instance.history / f"{self.api.job['id']}.json")
            self.assertEqual(saved["exit_reason"], "stopped")
        finally:
            instance.stop()
            thread.join(5)

    def test_failed_cleanup_cannot_be_bypassed_by_terminal_api_state(self):
        instance = self.new_worker()
        self.api.attempt_state = "completed"
        self.active(instance, phase="spawn_pending")
        instance.child = object()  # An existing Popen handle survived cleanup failure.
        try:
            with patch.object(instance, "terminate_group", side_effect=worker.Blocked("child_exit_unconfirmed")):
                with self.assertRaisesRegex(worker.Blocked, "child_exit_unconfirmed"):
                    instance.step()
            self.assertTrue(instance.active.exists())
            self.assertFalse(self.api.settled)
            self.assert_no_spawn()
        finally:
            instance.child = None

    def test_terminal_with_observed_live_group_is_not_released(self):
        instance = self.new_worker()
        self.api.attempt_state = "completed"
        self.active(instance, child={"pid": os.getpid(), "group": os.getpgrp(),
                                   "start_time": "unused", "pid_namespace": worker.pid_namespace()})
        with self.assertRaisesRegex(worker.Blocked, "child_exit_unconfirmed"):
            instance.step()
        self.assertFalse(self.api.settled)
        self.assert_no_spawn()


if __name__ == "__main__":
    unittest.main(verbosity=2)

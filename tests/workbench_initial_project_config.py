#!/usr/bin/env python3
"""Check the real launcher's opt-in arguments without starting API/CAD/slicing.

A temporary checkout layout contains the unchanged launcher and an API argv
recorder. These tests cover shell configuration only, not HTTP or deployment.
"""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class InitialProjectConfig(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="marker-launcher-config-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "checkout"
        (self.root / "deploy").mkdir(parents=True)
        (self.root / "target/release").mkdir(parents=True)
        shutil.copy2(ROOT / "deploy/workbench", self.root / "deploy/workbench")
        api = self.root / "target/release/marker-api"
        api.write_text("#!/usr/bin/env python3\nimport json, os, sys\n"
                       "print(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd()}))\n")
        api.chmod(0o700)
        self.commands = Path(self.temp.name) / "commands"
        self.commands.mkdir()
        docker = self.commands / "docker"
        docker.write_text("#!/bin/sh\nexit 94\n")
        docker.chmod(0o700)
        self.socket = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.socket.close)
        self.socket_path = Path(self.temp.name) / "docker.sock"
        self.socket.bind(str(self.socket_path))
        self.decision = self.root / "config/decision with spaces.py"
        self.decision.parent.mkdir()
        self.decision.write_text("#!/usr/bin/env python3\nraise SystemExit(95)\n")
        self.decision.chmod(0o700)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("MARKER_") and key not in (
                        "BAMBU_STUDIO", "BAMBU_PROFILES", "OPENAI_API_KEY")}
        self.env.update(PATH=str(self.commands) + os.pathsep + self.env["PATH"],
                        MARKER_DOCKER_SOCKET=str(self.socket_path),
                        BAMBU_STUDIO="/unused/startup-fixture", BAMBU_PROFILES="/unused/profiles")

    def launch(self, **settings):
        return subprocess.run([self.root / "deploy/workbench", "run"],
                              cwd=self.temp.name, env={**self.env, **settings},
                              text=True, capture_output=True, timeout=10)

    def test_unset_and_empty_keep_legacy_arguments(self):
        unset = self.launch()
        empty = self.launch(MARKER_INITIAL_PROJECT_DECISION="")
        self.assertEqual(unset.returncode, 0, unset.stderr)
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual(unset.stdout, empty.stdout)
        actual = json.loads(unset.stdout)
        self.assertEqual(actual["cwd"], str(self.root))
        self.assertEqual(actual["argv"], [
            "--data-dir", "./data/workbench", "--bind", "127.0.0.1:3000",
            "--web-dir", "./web/dist", "--cad-python", "./.venv/bin/python",
            "--docker-socket", str(self.socket_path), "--agent-image", "marker-agent:local",
            "--bambu-studio", "/unused/startup-fixture", "--bambu-profiles", "/unused/profiles",
        ])
        replay = self.launch(MARKER_SCRIPTED_REPLAY="1")
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout)["argv"], actual["argv"] + ["--scripted-replay"])

    def test_explicit_opt_in_keeps_relative_path_as_one_argument(self):
        relative = str(self.decision.relative_to(self.root))
        result = self.launch(MARKER_SCRIPTED_REPLAY="1", MARKER_INITIAL_PROJECT_DECISION=relative)
        self.assertEqual(result.returncode, 0, result.stderr)
        actual = json.loads(result.stdout)
        self.assertEqual(actual["cwd"], str(self.root))
        self.assertEqual(actual["argv"][-3:], ["--scripted-replay", "--initial-project-decision", relative])

    def test_configured_program_does_not_silently_enable_replay(self):
        result = self.launch(MARKER_INITIAL_PROJECT_DECISION=str(self.decision))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("MARKER_INITIAL_PROJECT_DECISION requires MARKER_SCRIPTED_REPLAY=1", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_unavailable_program_fails_before_api_exec(self):
        plain = self.root / "not-executable.py"
        plain.write_text("pass\n")
        plain.chmod(0o600)
        unreadable = self.root / "not-readable.py"
        unreadable.write_text("#!/bin/sh\nexit 0\n")
        unreadable.chmod(0o100)
        for path in (self.root / "missing.py", plain, self.decision.parent, unreadable):
            if path == unreadable and os.access(path, os.R_OK):
                continue  # Root can read regardless of mode; other cases still apply.
            with self.subTest(path=path.name):
                result = self.launch(MARKER_SCRIPTED_REPLAY="1", MARKER_INITIAL_PROJECT_DECISION=str(path))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("must name a readable executable file", result.stderr)
                self.assertIn(str(path), result.stderr)
                self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main(verbosity=2)

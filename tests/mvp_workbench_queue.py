#!/usr/bin/env python3
"""Slice a review archive, verify its queue and exercise archive damage or queue migration."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import unittest


import http_contract
from m4_queue_http import QUEUE, QueueHTTP


ROOT = http_contract.ROOT


def port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


class MVP(QueueHTTP):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="marker-mvp-26-", dir=self.args.scratch_dir)
        self.addCleanup(self.temp.cleanup)
        self.scratch = Path(self.temp.name)
        self.processes = []
        self.addCleanup(self.stop_all)
        self.api = None
        self.api_port = port()
        self.url = f"http://127.0.0.1:{self.api_port}"
        self.args.output.mkdir(parents=True, exist_ok=True)
        self.slice_args = ("--bambu-studio", str(self.args.bambu_studio),
                           "--bambu-profiles", str(self.args.bambu_profiles))

    def serve(self, data, binaries, arguments, label):
        if self.api is not None:
            self.stop(self.api)
        self.data_dir = data
        http_contract.BIN_DIR = binaries
        with (self.args.output / f"{label}.log").open("w") as log:
            self.api = subprocess.Popen(
                [str(binaries / "marker-api"), "--data-dir", str(data), "--bind",
                 f"127.0.0.1:{self.api_port}", *arguments],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=log, text=True,
            )
        self.processes.append(self.api)
        self.assertEqual(http_contract.read_line(self.api, timeout=30), f"LISTENING {self.url}", label)

    def seed_ab(self):
        session = self.session()
        base = None
        for revision, variant in enumerate(("v1", "v2")):
            attempt = self.start(session, revision, base)
            preview = self.fake(attempt, variant)
            base = preview["id"]
            self.request("POST", f"/v1/attempts/{attempt['id']}/finish",
                         {"input_revision": attempt["input_revision"], "outcome": "completed"})
        return session["id"]

    def schema(self):
        with closing(sqlite3.connect(self.data_dir / "state.sqlite3")) as db:
            version, = db.execute("PRAGMA user_version").fetchone()
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            return version

    def build_queue_item(self, winner):
        approval = self.approve(winner)
        path = self.submit(approval)
        ready = self.settle(path)
        files = self.check_archive(path, ready, winner, approval)
        files["receipt.json"] = self.raw_artifact(path, "receipt.json")
        selection = self.current_selection(path, ready)
        item = self.request("POST", QUEUE, selection, expected=201)
        self.check_binding(item, winner, approval, ready, selection)
        self.checked_downloads(item, files)
        return path, ready, files, selection, item

    def verify_queue_upgrade(self):
        data = self.scratch / "queue-v4"
        self.serve(data, self.args.queue_baseline_bin_dir, self.slice_args, "queue-v4-before")
        before = self.schema()
        self.assertEqual(before, 4)
        sid = self.seed_ab()
        preview_id = self.request("GET", f"/v1/sessions/{sid}")["current_preview_id"]
        preview = self.request("GET", f"/v1/previews/{preview_id}")
        path, _, files, selection, item = self.build_queue_item(preview)
        archived_slice = self.request("GET", path)
        cancelled = self.request("POST", self.queue_path(item) + "/cancel", {})
        self.serve(data, self.args.bin_dir, self.slice_args, "queue-v4-after")
        self.assertEqual(self.schema(), 23)
        self.assertEqual(self.request("GET", f"/v1/sessions/{sid}/messages"), [])
        self.assertEqual(self.request("GET", path), archived_slice)
        self.assertEqual(self.request("GET", self.queue_path(item)), cancelled)
        self.assertEqual(self.request("POST", QUEUE, selection), cancelled)
        self.checked_downloads(cancelled, files)
        self.assertEqual(self.approve(preview), item["binding"]["approval"])
        return {"before_version":before,"after_version":23,"slice_id":selection["slice_id"],
                "receipt_sha256":selection["receipt_sha256"],"confirmation_id":selection["confirmation_id"],
                "queue_id":item["id"],"queue_state":cancelled["state"],"same_cancelled_at":True,
                "messages_initially_empty":True,"slice_assets_byte_equal":len(files)}

    def check_damaged_queue(self, source_dir, item):
        self.stop(self.api)
        damaged = self.scratch / "candidate-damaged-copy"
        damaged.mkdir()
        with closing(sqlite3.connect(source_dir / "state.sqlite3")) as source:
            with closing(sqlite3.connect(damaged / "state.sqlite3")) as copy:
                source.backup(copy)
                with copy:
                    copy.execute("DROP TRIGGER immutable_slice_artifact_update")
                    updated = copy.execute(
                        "UPDATE slice_artifacts SET content=substr(content,1,length(content)-5) "
                        "WHERE slice_id=? AND name='plate_2.gcode'",
                        (item["binding"]["selection"]["slice_id"],),
                    )
                    self.assertEqual(updated.rowcount, 1)
        self.serve(damaged, self.args.bin_dir, (), "damaged-copy")
        blocked = self.request("GET", self.queue_path(item))
        self.assertEqual(blocked["state"], "blocked")
        self.assertFalse(blocked["printable"])
        error = self.reject("GET", item["artifact_base_url"] + "sliced.3mf", None, "queue_archive_unavailable")
        self.assertIn("plate_2.gcode", error["error"]["message"])
        self.reject("POST", QUEUE, item["binding"]["selection"], "queue_archive_unavailable")
        return {"state":blocked["state"],"printable":blocked["printable"],"download_status":409,
                "error":blocked["archive"]["error"]}

    def write_evidence(self, name, evidence):
        (self.args.output / f"{name}.json").write_text(json.dumps(evidence, indent=2))

    def test_queue(self):
        if self.args.queue_baseline_bin_dir:
            result = self.verify_queue_upgrade()
        else:
            data = self.scratch / "queue"
            self.serve(data, self.args.bin_dir, self.slice_args, "queue")
            sid = self.seed_ab()
            preview = self.request("GET", f"/v1/sessions/{sid}/previews")[-1]
            _, _, _, _, item = self.build_queue_item(preview)
            result = self.check_damaged_queue(data, item)
        self.write_evidence("queue", result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("bin-dir", "bambu-studio", "bambu-profiles", "output"):
        parser.add_argument("--" + arg, type=lambda value: Path(value).resolve(), required=True)
    parser.add_argument("--queue-baseline-bin-dir", type=lambda value: Path(value).resolve())
    parser.add_argument("--scratch-dir", type=Path)
    MVP.args = parser.parse_args()
    suite = unittest.TestSuite([MVP("test_queue")])
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())

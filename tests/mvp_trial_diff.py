#!/usr/bin/env python3
"""Verify an archived schema-3 slice and confirmation after migration."""
import argparse
from pathlib import Path
import tempfile
import unittest


from m3_slice_http import sha
from m4_queue_http import QUEUE
from mvp_workbench_queue import MVP, port


class SliceUpgrade(MVP):
    def setUp(self):
        self.args.output.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="marker-trial-22-", dir=self.args.scratch_dir)
        self.addCleanup(self.temp.cleanup)
        self.scratch = Path(self.temp.name)
        self.processes = []
        self.addCleanup(self.stop_all)
        self.api = None
        self.api_port = port()
        self.url = f"http://127.0.0.1:{self.api_port}"

    def test_slice_upgrade(self):
        data = self.scratch / "slice-v3"
        self.serve(data, self.args.baseline_bin_dir, (
            "--bambu-studio", str(self.args.bambu_studio), "--bambu-profiles", str(self.args.bambu_profiles),
        ), "slice-v3-before")
        self.assertEqual(self.schema(), 3)
        sid = self.seed_ab()
        pid = self.request("GET", f"/v1/sessions/{sid}")["current_preview_id"]
        preview = self.request("GET", f"/v1/previews/{pid}")
        approval = self.approve(preview)
        path = self.submit(approval)
        ready = self.settle(path)
        files = self.check_archive(path, ready, preview, approval)
        files["receipt.json"] = self.raw_artifact(path, "receipt.json")
        confirmation = self.request("POST", path + "/confirm", ready["confirm_with"])
        confirmed = self.request("GET", path)
        self.serve(data, self.args.bin_dir, (), "slice-v3-after")
        self.assertEqual(self.schema(), 23)
        self.assertEqual(self.request("GET", path), confirmed)
        self.assertEqual(self.approve(preview), approval)
        self.assertEqual(self.request("POST", path + "/confirm", ready["confirm_with"]), confirmation)
        for name, original in files.items():
            self.assertEqual(self.raw_artifact(path, name), original)
        self.assertEqual(self.request("GET", QUEUE), {"items": [], "next_after": None})
        self.assertEqual(self.request("GET", f"/v1/sessions/{sid}/messages"), [])
        self.write_evidence("slice-22-upgrade", {
            "baseline":"d9c4e57","before_version":3,"after_version":23,"preview_id":pid,
            "slicer":ready["result"]["slicer_observations"]["slicer"],
            "approval_id":approval["id"],"original_confirmation":confirmation,
            "archives_byte_equal_after_upgrade":len(files),"queue_initially_empty":True,
            "artifact_sha256":{name:sha(files[name]) for name in ("receipt.json","sliced.3mf",
                                                                 "plate_1.gcode","plate_2.gcode")},
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline-bin-dir", "bin-dir", "bambu-studio", "bambu-profiles", "output"):
        parser.add_argument("--" + name, type=lambda value: Path(value).resolve(), required=True)
    parser.add_argument("--scratch-dir", type=Path)
    SliceUpgrade.args = parser.parse_args()
    suite = unittest.TestSuite([SliceUpgrade("test_slice_upgrade")])
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())

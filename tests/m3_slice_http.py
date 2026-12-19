#!/usr/bin/env python3
"""Black-box M3 verification with a locally installed Bambu Studio and BBL profiles."""
import argparse
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import struct
import subprocess
import time
import unittest
from uuid import uuid4
import xml.etree.ElementTree as ET
import zipfile

import http_contract


def sha(data):
    return hashlib.sha256(data).hexdigest()


PLAN = {
    "plates": [{"center_mm": [100, 110]}, {"center_mm": [104, 130], "orientation": "flipped_x"}],
    "enable_support": False,
}


def rewrite_zip(data, replacements):
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as original, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as patched:
        for name in original.namelist():
            patched.writestr(name, replacements.get(name, original.read(name)))
    return out.getvalue()


def old_gcode_payload(gcode, plate=1):
    name = f"Metadata/plate_{plate}.gcode"
    return {
        name: gcode,
        name + ".md5": hashlib.md5(gcode, usedforsecurity=False).hexdigest().encode(),
    }


class SlicingHTTP(http_contract.HttpContract):
    request_timeout = 20
    api_stderr = None
    evidence_path = None

    def approve(self, preview):
        return self.request("POST", f"/v1/previews/{preview['id']}/approve",
                            {"manifest_sha256": preview["snapshot"]["manifest_sha256"]})

    def submit(self, approval, plan=PLAN):
        job = self.request("POST", f"/v1/model-approvals/{approval['id']}/slices", plan, expected=202)
        self.assertEqual(job["state"], "running")
        return self.slice_url(job)

    @staticmethod
    def slice_url(job):
        return f"/v1/slices/{job['job']['slice_id']}"

    def settle(self, path, state="ready"):
        deadline = time.monotonic() + 165
        while time.monotonic() < deadline:
            result = self.request("GET", path)
            if result["state"] != "running":
                detail = result.get("failure", {})
                log = detail.get("log_url")
                self.assertEqual(result["state"], state,
                                 self.request("GET", log, raw=True).decode() if log else result)
                return result
            time.sleep(0.08)
        self.fail(f"{path} did not settle within 165 s")

    def raw_artifact(self, path, name):
        return self.request("GET", f"{path}/artifacts/{name}", raw=True)

    def exact_input_mesh(self, stl, prepared, *, plates=2):
        """Compare every ordered triangle of each prepared plate to the frozen STL."""
        count, = struct.unpack_from("<I", stl, 80)
        self.assertGreater(count, 0)
        self.assertEqual(len(stl), 84 + 50 * count)
        triangles = [row[3:12] for row in struct.iter_unpack("<12fH", stl[84:])]
        with zipfile.ZipFile(io.BytesIO(prepared)) as project:
            model = ET.fromstring(project.read("3D/3dmodel.model"))
        ns = {"c": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
        meshes = model.findall("./c:resources/c:object/c:mesh", ns)
        self.assertEqual(model.attrib["unit"], "millimeter")
        self.assertEqual(len(meshes), plates)
        for mesh in meshes:
            vertices = [tuple(float(node.attrib[key]) for key in "xyz")
                        for node in mesh.findall("./c:vertices/c:vertex", ns)]
            imported = [tuple(value for key in ("v1", "v2", "v3") for value in vertices[int(node.attrib[key])])
                        for node in mesh.findall("./c:triangles/c:triangle", ns)]
            self.assertEqual(imported, triangles)
        return count

    def check_archive(self, path, job, preview, approval, enable_support=False):
        result = job["result"]
        self.assertEqual(result["job"], job["job"])
        self.assertEqual(result["job"]["approval"], approval)
        self.assertEqual(approval["model_stl_sha256"], sha(self.download(preview)))
        receipt_bytes = self.raw_artifact(path, "receipt.json")
        self.assertEqual(sha(receipt_bytes), job["receipt"]["sha256"])
        self.assertEqual(json.loads(receipt_bytes), result)
        archive = {}
        for name, metadata in result["artifacts"].items():
            raw = self.raw_artifact(path, name)
            self.assertEqual({"sha256": sha(raw), "byte_length": len(raw)}, metadata)
            archive[name] = raw
        self.assertEqual(json.loads(archive["job.json"]), job["job"])
        material = json.loads(archive["effective-config.json"])
        self.assertEqual(material["printer_settings_id"], "Bambu Lab H2C 0.4 nozzle")
        self.assertEqual(material["filament_settings_id"], ["Bambu PETG Basic @BBL H2C 0.4 nozzle"])
        self.assertEqual(material["print_settings_id"], "0.20mm Standard @BBL H2C")
        self.assertEqual(material["enable_support"], str(int(enable_support)))
        self.assertNotEqual(archive["input.3mf"], archive["sliced.3mf"])
        self.assertTrue(json.loads(archive["preset-sources.json"])["source_file_sha256"])
        report = json.loads(archive["result.json"])
        self.assertEqual(report["return_code"], 0)
        source_name = "3D/3dmodel.model"
        with (zipfile.ZipFile(io.BytesIO(archive["sliced.3mf"])) as sliced,
              zipfile.ZipFile(io.BytesIO(archive["input.3mf"])) as source):
            self.assertIsNone(sliced.testzip())
            self.assertNotIn("Metadata/plate_1.gcode", source.namelist())
            self.assertIn(source_name, source.namelist())
            self.assertEqual(sliced.read("Metadata/project_settings.config"), archive["effective-config.json"])
            self.assertEqual(sliced.read("Metadata/slice_info.config"), archive["slice-info.xml"])
            for number, plate in enumerate(result["slicer_observations"]["plates"], 1):
                raw_plate = json.loads(archive[plate["input_artifact"]])
                self.assertEqual(raw_plate["approval"], approval)
                self.assertEqual(raw_plate["slice_id"], job["job"]["slice_id"])
                for name, digest in raw_plate["input_sha256"].items():
                    self.assertEqual(sha(archive[name]), digest)
                self.assertEqual(plate["plate"], number)
                self.assertEqual(plate["center_mm"], PLAN["plates"][number - 1]["center_mm"])
                self.assertEqual(plate["orientation"], PLAN["plates"][number - 1].get("orientation", "upright"))
                name = plate["gcode_artifact"]
                gcode = archive[name]
                self.assertEqual(sliced.read("Metadata/" + name), gcode)
                self.assertEqual(sliced.read(f"Metadata/{name}.md5").decode().strip().lower(),
                                 hashlib.md5(gcode, usedforsecurity=False).hexdigest())
                self.assertEqual(job["confirm_with"]["plate_gcode_sha256"][number - 1], sha(gcode))
                self.assertIn(f"; marker_slice_job={job['job']['slice_id']}".encode(), gcode.splitlines())
                seconds = report["sliced_plates"][number - 1]["total_predication"]
                grams = sum(filament["total_used_g"] for filament in report["sliced_plates"][number - 1]["filaments"])
                self.assertEqual(plate["estimated_seconds"]["value"], seconds)
                self.assertEqual(plate["total_filament_g"]["value"], grams)
                self.assertEqual(plate["observed_build_transform"][:9], plate["transform"][:9])
                self.assertEqual(plate["observed_bbox_mm"], json.loads(archive[plate["placement_artifact"]])["bbox_objects"][0]["bbox"])
                if plate["support_used"] is False:
                    self.assertEqual(plate["support_filament_g"]["value"], 0)
                    self.assertEqual(plate["support_filament_g"]["status"], "reported")
                else:
                    self.assertIsNone(plate["support_filament_g"]["value"])
                    self.assertEqual(plate["support_filament_g"]["status"], "unavailable")
        return archive

    def install_replay_slicer(self, old):
        # Test-only wrapper: run the real CLI successfully, then replace the
        # loose G-code and the packaged copy (including ZIP CRC and embedded MD5).
        # The original 3MF metadata, layout, and successful report are untouched.
        old_file = Path(self.temp.name) / "old.gcode"
        old_file.write_bytes(old)
        wrapper = Path(self.temp.name) / "replay-studio"
        wrapper.write_text(f"""#!/usr/bin/env python3
import sys
from pathlib import Path
import subprocess
sys.path.insert(0, {str(http_contract.ROOT / "tests")!r})
from m3_slice_http import old_gcode_payload, rewrite_zip
subprocess.run([{self.studio!r}, *sys.argv[1:]], check=True)
out = Path(sys.argv[sys.argv.index("--outputdir") + 1])
old = Path({str(old_file)!r}).read_bytes()
archive = out / "sliced.3mf"
archive.write_bytes(rewrite_zip(archive.read_bytes(), old_gcode_payload(old)))
(out / "plate_1.gcode").write_bytes(old)
Path({str(wrapper.with_suffix(".replayed"))!r}).write_bytes(archive.read_bytes())
""")
        wrapper.chmod(0o700)
        return wrapper

    def test_real_slice_review(self):
        preview_a_session = self.session()
        preview_a = self.fake(self.start(preview_a_session, 0), "v1")
        approval_path = f"/v1/previews/{preview_a['id']}/approve"
        self.reject("POST", approval_path, {"manifest_sha256": "0" * 64}, "preview_mismatch")
        self.reject("POST", f"/v1/model-approvals/{preview_a['id']}/slices", PLAN, "not_found", 404)
        approval_a = self.approve(preview_a)
        self.assertEqual(approval_a, self.approve(preview_a))
        preview_b = self.fake(self.start(preview_a_session, 1, preview_a["id"]), "v2")
        approval_b = self.approve(preview_b)
        self.assertNotEqual(approval_a["model_stl_sha256"], approval_b["model_stl_sha256"])
        self.reject("POST", f"/v1/model-approvals/{approval_a['id']}/slices",
                    {"plates": [], "enable_support": False}, "bad_input", 422)
        # B is current by the time the archived A is sliced.
        path_a = self.submit(approval_a)
        a = self.settle(path_a)
        archived_a = self.check_archive(path_a, a, preview_a, approval_a)
        path_b = self.submit(approval_b)
        b = self.settle(path_b)
        archived_b = self.check_archive(path_b, b, preview_b, approval_b)
        self.assertNotEqual(archived_a["plate_1.gcode"], archived_b["plate_1.gcode"])
        ap = a["result"]["slicer_observations"]["plates"]
        bp = b["result"]["slicer_observations"]["plates"]
        self.assertNotEqual(ap[0]["triangle_count"], bp[0]["triangle_count"])
        self.assertNotEqual(ap[0]["total_filament_g"]["value"], bp[0]["total_filament_g"]["value"])
        self.reject("POST", path_b + "/confirm", a["confirm_with"], "slice_mismatch")

        support_path = self.submit(approval_b, dict(PLAN, enable_support=True, submission_id=str(uuid4())))
        support = self.settle(support_path)
        self.check_archive(support_path, support, preview_b, approval_b, enable_support=True)
        self.assertTrue(all(plate["support_used"] is True
                            for plate in support["result"]["slicer_observations"]["plates"]))
        self.reject("POST", support_path + "/confirm", b["confirm_with"], "slice_mismatch")

        old_gcode = archived_a["plate_1.gcode"]
        repacked = rewrite_zip(archived_b["sliced.3mf"], old_gcode_payload(old_gcode))
        with zipfile.ZipFile(io.BytesIO(repacked)) as valid_zip:
            self.assertIsNone(valid_zip.testzip())
            expected_md5 = hashlib.md5(old_gcode, usedforsecurity=False).hexdigest().encode()
            self.assertEqual(valid_zip.read("Metadata/plate_1.gcode.md5"), expected_md5)
            self.assertEqual(valid_zip.read("Metadata/plate_1.gcode"), old_gcode)
        forged = deepcopy(b["confirm_with"])
        forged["sliced_3mf_sha256"] = sha(repacked)
        forged["plate_gcode_sha256"][0] = sha(old_gcode)
        self.reject("POST", path_b + "/confirm", forged, "slice_mismatch")
        swapped = deepcopy(b["confirm_with"])
        swapped["plate_gcode_sha256"].reverse()
        self.reject("POST", path_b + "/confirm", swapped, "slice_mismatch")
        for current_path, job in ((path_a, a), (path_b, b)):
            observed = self.request("POST", current_path + "/confirm", job["confirm_with"])
            self.assertEqual(observed, self.request("POST", current_path + "/confirm", job["confirm_with"]))
            job["confirmation"] = observed

        initial_args = self.api_args
        self.stop(self.api)
        replay_slicer = self.install_replay_slicer(old_gcode)
        self.api_args = ("--bambu-studio", str(replay_slicer), *initial_args[2:])
        self.start_api()
        failed_path = self.submit(approval_b)
        failed = self.settle(failed_path, "failed")
        self.assertEqual(failed["failure"]["code"], "slice_worker_failed")
        log = self.request("GET", failed["failure"]["log_url"], raw=True)
        self.assertIn(b"G-code is missing this invocation's marker", log)
        with zipfile.ZipFile(replay_slicer.with_suffix(".replayed")) as from_cli:
            self.assertIsNone(from_cli.testzip())
            self.assertEqual(from_cli.read("Metadata/plate_1.gcode"), old_gcode)
            self.assertEqual(from_cli.read("Metadata/plate_1.gcode.md5"), expected_md5)
        self.reject("POST", failed_path + "/confirm", b["confirm_with"], "slice_not_ready")
        self.request("GET", failed_path + "/artifacts/sliced.3mf", expected=404)

        self.stop(self.api)
        self.api_args = initial_args
        self.start_api()
        for path, record, archive in ((path_a, a, archived_a), (path_b, b, archived_b)):
            self.assertEqual(self.request("GET", path), record)
            self.assertEqual(sha(self.raw_artifact(path, "receipt.json")), record["receipt"]["sha256"])
            for name, original in archive.items():
                self.assertEqual(self.raw_artifact(path, name), original)
        self.assertEqual(self.request("GET", failed_path), failed)
        self.assertEqual(self.request("GET", failed["failure"]["log_url"], raw=True), log)

        self.stop(self.api)
        hold = Path(self.temp.name) / "hold-studio"
        reached = hold.with_suffix(".reached")
        release = hold.with_suffix(".release")
        self.addCleanup(release.touch)
        hold.write_text(f"""#!/usr/bin/env python3
import sys
import time
from pathlib import Path
import subprocess
subprocess.run([{self.studio!r}, *sys.argv[1:]], check=True)
Path({str(reached)!r}).touch()
for _ in range(300):
    if Path({str(release)!r}).exists():
        break
    time.sleep(0.1)
""")
        hold.chmod(0o700)
        self.api_args = ("--bambu-studio", str(hold), *initial_args[2:])
        self.start_api()
        endpoint = f"/v1/model-approvals/{approval_b['id']}/slices"
        pending = dict(PLAN, plates=PLAN["plates"][:1], submission_id=str(uuid4()))
        accepted = self.request("POST", endpoint, pending, expected=202)
        interrupted = self.slice_url(accepted)
        deadline = time.monotonic() + 20
        while not reached.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(reached.exists(), "single plate CLI did not produce its output")
        self.assertEqual(self.request("GET", interrupted)["state"], "running")
        self.assertEqual(self.request("POST", endpoint, pending, expected=202), accepted)
        self.reject("POST", endpoint, dict(pending, submission_id=str(uuid4())), "slice_busy", 503)
        self.reject("POST", interrupted + "/confirm", b["confirm_with"], "slice_not_ready")
        self.reject("POST", f"/v1/model-approvals/{approval_b['id']}/slices", PLAN, "slice_busy", 503)
        self.api.kill()
        self.api.wait(timeout=5)
        self.stop(self.api)
        self.api_args = initial_args
        self.start_api()
        self.assertEqual(self.settle(interrupted, "failed")["failure"]["code"], "slice_interrupted")
        self.assertEqual(self.request("POST", endpoint, pending, expected=202), accepted)
        self.assertEqual(self.request("GET", interrupted)["failure"]["code"], "slice_interrupted")
        self.reject("POST", interrupted + "/confirm", b["confirm_with"], "slice_not_ready")
        self.request("GET", interrupted + "/artifacts/sliced.3mf", expected=404)
        release.touch()

        single_path = self.submit(approval_b, {**PLAN, "plates": PLAN["plates"][:1]})
        single = self.settle(single_path)
        self.check_archive(single_path, single, preview_b, approval_b)
        self.assertEqual(len(single["confirm_with"]["plate_gcode_sha256"]), 1)
        self.request("POST", single_path + "/confirm", single["confirm_with"])

        # Simulate offline disk corruption in a throwaway database copy,
        # bypassing immutability only in that copy.
        self.stop(self.api)
        damaged = Path(self.temp.name) / "damaged-copy"
        damaged.mkdir()
        with sqlite3.connect(self.data_dir / "state.sqlite3") as source:
            with sqlite3.connect(damaged / "state.sqlite3") as copy:
                source.backup(copy)
                copy.execute("DROP TRIGGER immutable_slice_artifact_update")
                copy.execute("UPDATE slice_artifacts SET content=substr(content,1,length(content)-5) "
                             "WHERE slice_id=? AND name='sliced.3mf'", (support["job"]["slice_id"],))
        self.data_dir = damaged
        self.start_api()
        self.reject("GET", support_path + "/artifacts/sliced.3mf", None, "slice_mismatch")
        self.reject("POST", support_path + "/confirm", support["confirm_with"], "slice_mismatch")
        self.assertIsNone(self.request("GET", support_path)["confirmation"])

        evidence = {"jobs": {}, "negative_cases": [
            "cross-preview confirmation", "cross-config confirmation", "repacked old G-code via HTTP digests",
            "swapped per-plate G-code digests", "successful real CLI followed by old G-code replacement in both outputs",
            "corrupted archived 3MF in isolated SQLite copy", "no artifacts or confirmation for replay failure",
            "SIGKILL API before slice publication, restart marks it interrupted", "concurrent job refused while worker busy",

        ], "restart_preserved_archives": True}
        for name, item in (("A", a), ("B", b), ("B_support_enabled", support), ("B_single_plate", single)):
            receipt = item["result"]
            evidence["jobs"][name] = {
                "slicer": receipt["slicer_observations"]["slicer"],
                "model_stl_sha256": receipt["job"]["approval"]["model_stl_sha256"],
                "manifest_sha256": receipt["job"]["approval"]["manifest_sha256"],
                "effective_config_sha256": receipt["artifacts"]["effective-config.json"]["sha256"],
                "receipt_sha256": item["receipt"]["sha256"],
                "sliced_3mf_sha256": item["confirm_with"]["sliced_3mf_sha256"],
                "plates": [{**{field: plate[field] for field in (
                    "plate", "center_mm", "orientation", "triangle_count", "estimated_seconds",
                    "total_filament_g", "support_used", "support_filament_g", "warning",
                )}, "gcode_sha256": receipt["artifacts"][plate["gcode_artifact"]]["sha256"],
                    "plate_input_sha256": receipt["artifacts"][plate["input_artifact"]]["sha256"]}
                           for plate in receipt["slicer_observations"]["plates"]],
            }
        if self.evidence_path:
            self.evidence_path.write_text(json.dumps(evidence, indent=2) + "\n")
        print(json.dumps(evidence))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--bambu-studio", type=Path, required=True)
    parser.add_argument("--bambu-profiles", type=Path, required=True)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    SlicingHTTP.studio = str(args.bambu_studio.resolve())
    SlicingHTTP.api_args = ("--bambu-studio", SlicingHTTP.studio,
                            "--bambu-profiles", str(args.bambu_profiles.resolve()))
    SlicingHTTP.evidence_path = args.evidence
    suite = unittest.TestSuite([SlicingHTTP("test_real_slice_review")])
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())

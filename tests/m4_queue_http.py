#!/usr/bin/env python3
"""Exercise the local print queue with real public H2C slice archives over HTTP."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import io
import json
from pathlib import Path
import sqlite3
import threading
import unittest
import urllib.error
import urllib.request
import zipfile

import http_contract
from m3_slice_http import PLAN, SlicingHTTP, sha


QUEUE = "/v1/print-queue"


class QueueHTTP(SlicingHTTP):
    def send(self, method, path, body=None, headers=None):
        request = urllib.request.Request(
            self.url + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            response = urllib.request.urlopen(request, timeout=self.request_timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, response.headers, response.read()

    @staticmethod
    def selection(ready, confirmation_id):
        return {"slice_id": ready["job"]["slice_id"], "confirmation_id": confirmation_id,
                "receipt_sha256": ready["receipt"]["sha256"]}

    def current_selection(self, path, ready):
        confirmed = self.request("POST", path + "/confirm", ready["confirm_with"])
        return self.selection(ready, confirmed["id"])

    def queue_path(self, item):
        return f"{QUEUE}/{item['id']}"

    def checked_downloads(self, item, original):
        self.assertEqual(set(item["binding"]["artifacts"]), set(original))
        self.assertEqual(item["artifact_base_url"], self.queue_path(item) + "/artifacts/")
        for name, expected in original.items():
            status, headers, data = self.send("GET", item["artifact_base_url"] + name)
            digest = sha(expected)
            self.assertEqual(status, 200)
            self.assertEqual(data, expected)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["ETag"], f'"{digest}"')
            self.assertEqual(item["binding"]["artifacts"][name],
                             {"sha256": digest, "byte_length": len(expected)})

    def check_binding(self, item, preview, approval, ready, selection, *, plates=2):
        b = item["binding"]
        self.assertEqual(b["session_id"], preview["session_id"])
        self.assertEqual(b["model_uid"], preview["model_uid"])
        self.assertEqual(b["cad_identity"], preview["cad_identity"])
        self.assertEqual(b["approval"], approval)
        self.assertEqual(b["selection"], selection)
        self.assertEqual(b["effective_config_sha256"], ready["result"]["artifacts"]["effective-config.json"]["sha256"])
        self.assertEqual(b["artifacts"]["sliced.3mf"]["sha256"], ready["confirm_with"]["sliced_3mf_sha256"])
        self.assertEqual([b["artifacts"][f"plate_{n}.gcode"]["sha256"] for n in range(1, plates + 1)],
                         ready["confirm_with"]["plate_gcode_sha256"])
        self.assertEqual(item["state"], "pending")
        self.assertTrue(item["printable"])
        self.assertEqual(item["archive"], {"status": "verified", "error": None})

    @contextmanager
    def copy_database(self, original, name):
        self.stop(self.api)
        self.data_dir = Path(self.temp.name) / name
        self.data_dir.mkdir()
        with closing(sqlite3.connect(original / "state.sqlite3")) as source:
            with closing(sqlite3.connect(self.data_dir / "state.sqlite3")) as copy:
                source.backup(copy)
                with copy:
                    yield copy

    def test_real_queue(self):
        session = self.session()
        a = self.fake(self.start(session, 0), "v1")
        approval_a = self.approve(a)
        path_a = self.submit(approval_a)
        ready_a = self.settle(path_a)
        original_a = self.check_archive(path_a, ready_a, a, approval_a)
        original_a["receipt.json"] = self.raw_artifact(path_a, "receipt.json")

        self.reject("POST", QUEUE, self.selection(ready_a, "no-confirmation"), "queue_slice_unconfirmed")
        self.assertEqual(self.request("GET", QUEUE), {"items": [], "next_after": None})
        selected_a = self.current_selection(path_a, ready_a)
        self.reject("POST", QUEUE, {**selected_a, "receipt_sha256": "0" * 64}, "queue_confirmation_mismatch")
        self.reject("POST", QUEUE, {**selected_a, "artifacts": {"sliced.3mf": "another-path"}}, "bad_input", 422)

        count = 12
        barrier = threading.Barrier(count)

        def concurrent_request(_):
            barrier.wait(timeout=10)
            status, headers, body = self.send("POST", QUEUE, selected_a)
            self.assertEqual(headers["Cache-Control"], "no-store")
            return status, json.loads(body)

        with ThreadPoolExecutor(max_workers=count) as pool:
            attempts = list(pool.map(concurrent_request, range(count)))
        counts = Counter(status for status, _ in attempts)
        self.assertEqual(counts, {201: 1, 200: count - 1}, attempts)
        item_a = attempts[0][1]
        self.assertTrue(all(item == item_a for _, item in attempts))
        self.assertEqual(self.request("GET", QUEUE)["items"], [item_a])
        self.check_binding(item_a, a, approval_a, ready_a, selected_a)
        self.checked_downloads(item_a, original_a)

        b = self.fake(self.start(session, 1, a["id"]), "v2")
        approval_b = self.approve(b)
        path_b = self.submit(approval_b)
        ready_b = self.settle(path_b)
        original_b = self.check_archive(path_b, ready_b, b, approval_b)
        original_b["receipt.json"] = self.raw_artifact(path_b, "receipt.json")
        selected_b = self.current_selection(path_b, ready_b)
        alt_path = self.submit(approval_b, {**PLAN, "enable_support": True})
        ready_alt = self.settle(alt_path)
        selected_alt = self.current_selection(alt_path, ready_alt)
        self.assertEqual(ready_b["job"]["approval"], ready_alt["job"]["approval"])
        self.assertEqual(json.loads(self.raw_artifact(alt_path, "effective-config.json"))["enable_support"], "1")
        self.assertNotEqual(ready_b["result"]["artifacts"]["effective-config.json"]["sha256"],
                            ready_alt["result"]["artifacts"]["effective-config.json"]["sha256"])
        for wrong in (selected_a, selected_alt):
            cross = {**wrong, "slice_id": selected_b["slice_id"]}
            self.reject("POST", QUEUE, cross, "queue_confirmation_mismatch")
        self.assertEqual(self.request("GET", self.queue_path(item_a)), item_a)

        item_b = self.request("POST", QUEUE, selected_b, expected=201)
        self.check_binding(item_b, b, approval_b, ready_b, selected_b)
        self.checked_downloads(item_b, original_b)
        self.assertNotEqual(item_b["id"], item_a["id"])

        cancelled = self.request("POST", self.queue_path(item_a) + "/cancel", {})
        self.assertEqual(cancelled["id"], item_a["id"])
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertFalse(cancelled["printable"])
        self.assertIsNotNone(cancelled["cancelled_at"])
        self.assertEqual(cancelled["binding"], item_a["binding"])
        self.assertEqual(self.request("POST", self.queue_path(item_a) + "/cancel", {}), cancelled)
        self.assertEqual(self.request("POST", QUEUE, selected_a), cancelled)
        self.checked_downloads(cancelled, original_a)
        page = self.request("GET", QUEUE + "?limit=1")
        self.assertEqual(page, {"items": [cancelled], "next_after": item_a["sequence"]})
        self.assertEqual(self.request("GET", QUEUE + f"?after={page['next_after']}&limit=1"),
                         {"items": [item_b], "next_after": None})
        self.reject("GET", QUEUE + "?limit=21", None, "bad_input", 422)
        self.reject("POST", QUEUE + "/unknown/cancel", {}, "not_found", 404)

        original_dir = self.data_dir
        self.stop(self.api)
        self.api_args = ()  # Read/download/operate the local queue without a running slicer.
        self.start_api()
        self.assertEqual(self.request("GET", QUEUE)["items"], [cancelled, item_b])
        self.assertEqual(self.request("POST", QUEUE, selected_b), item_b)
        self.assertEqual(self.request("GET", self.queue_path(cancelled)), cancelled)
        self.checked_downloads(cancelled, original_a)
        self.checked_downloads(item_b, original_b)

        # Fault injection only in isolated copies. Case 1 removes a plate before enqueue.
        with self.copy_database(original_dir, "missing-plate") as copy:
            copy.execute("DROP TRIGGER immutable_slice_artifact_delete")
            deleted = copy.execute("DELETE FROM slice_artifacts WHERE slice_id=? AND name='plate_2.gcode'",
                                   (selected_alt["slice_id"],))
            self.assertEqual(deleted.rowcount, 1)
        self.start_api()
        missing = self.reject("POST", QUEUE, selected_alt, "queue_archive_unavailable")
        self.assertIn("plate_2.gcode", missing["error"]["message"])
        self.assertEqual(self.request("GET", QUEUE)["items"], [cancelled, item_b])

        # Case 2 replaces a 3MF before enqueue and after enqueue, using another
        # successful two-plate result with the correct ZIP CRC and stored row SHA.
        replacement = original_a["sliced.3mf"]
        with zipfile.ZipFile(io.BytesIO(replacement)) as package:
            self.assertIsNone(package.testzip())
            self.assertIn("Metadata/plate_2.gcode", package.namelist())
        with self.copy_database(original_dir, "cross-result-3mf") as copy:
            copy.execute("DROP TRIGGER immutable_slice_artifact_update")
            modified = copy.execute(
                "UPDATE slice_artifacts SET content=?,sha256=? WHERE name='sliced.3mf' AND slice_id IN (?,?)",
                (replacement, sha(replacement), selected_alt["slice_id"], selected_b["slice_id"]),
            )
            self.assertEqual(modified.rowcount, 2)
        self.start_api()
        self.reject("POST", QUEUE, selected_alt, "queue_archive_unavailable")
        self.reject("POST", QUEUE, selected_b, "queue_archive_unavailable")
        blocked = self.request("GET", self.queue_path(item_b))
        self.assertEqual(blocked["id"], item_b["id"])
        self.assertEqual(blocked["binding"], item_b["binding"])
        self.assertEqual(blocked["state"], "blocked")
        self.assertFalse(blocked["printable"])
        self.assertEqual(blocked["archive"]["status"], "unavailable")
        self.assertIn("sliced.3mf", blocked["archive"]["error"]["message"])
        self.assertEqual(self.request("GET", QUEUE)["items"], [cancelled, blocked])
        for name in ("sliced.3mf", "plate_1.gcode"):
            status, headers, body = self.send("GET", item_b["artifact_base_url"] + name,
                                             headers={"If-None-Match": f'"{sha(original_b[name])}"'})
            self.assertEqual(status, 409)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(json.loads(body)["error"]["code"], "queue_archive_unavailable")

        cancelled_blocked = self.request("POST", self.queue_path(blocked) + "/cancel", {})
        self.assertEqual(cancelled_blocked["state"], "cancelled")
        self.assertFalse(cancelled_blocked["printable"])
        self.assertEqual(cancelled_blocked["archive"], blocked["archive"])
        self.stop(self.api)
        self.start_api()
        self.assertEqual(self.request("GET", QUEUE)["items"], [cancelled, cancelled_blocked])
        self.assertEqual(self.request("POST", self.queue_path(blocked) + "/cancel", {}),
                         cancelled_blocked)

        # Case 3 truncates already queued B's second plate without updating metadata.
        with self.copy_database(original_dir, "truncated-plate") as copy:
            copy.execute("DROP TRIGGER immutable_slice_artifact_update")
            copy.execute(
                "UPDATE slice_artifacts SET content=substr(content,1,length(content)-5) "
                "WHERE slice_id=? AND name='plate_2.gcode'", (selected_b["slice_id"],),
            )
        self.start_api()
        damaged_plate = self.request("GET", self.queue_path(item_b))
        self.assertEqual(damaged_plate["state"], "blocked")
        self.assertFalse(damaged_plate["printable"])
        self.assertIn("plate_2.gcode", damaged_plate["archive"]["error"]["message"])
        self.reject("GET", item_b["artifact_base_url"] + "sliced.3mf", None, "queue_archive_unavailable")

        self.stop(self.api)
        with closing(sqlite3.connect(self.data_dir / "state.sqlite3")) as damaged:
            with damaged:
                damaged.execute("DROP TRIGGER immutable_slice_artifact_update")
                damaged.execute("UPDATE slice_artifacts SET content=? WHERE slice_id=? AND name='plate_2.gcode'",
                                (original_b["plate_2.gcode"], selected_b["slice_id"]))
        self.start_api()
        self.assertEqual(self.request("GET", self.queue_path(item_b)), item_b)
        self.checked_downloads(item_b, original_b)

        evidence = {
            "slicer": ready_a["result"]["slicer_observations"]["slicer"],
            "two_plate_queue_items": {
                key: {
                    "slice_id": item["binding"]["selection"]["slice_id"],
                    "confirmation_id": item["binding"]["selection"]["confirmation_id"],
                    "queue_id": item["id"], "manifest_sha256": item["binding"]["approval"]["manifest_sha256"],
                    "effective_config_sha256": item["binding"]["effective_config_sha256"],
                    "artifacts": {name: item["binding"]["artifacts"][name] for name in (
                        "receipt.json", "sliced.3mf", "plate_1.gcode", "plate_2.gcode",
                    )},
                    "downloaded_artifacts_byte_equal_after_restart": len(item["binding"]["artifacts"]),
                } for key, item in (("A", item_a), ("B", item_b))
            },
            "concurrent_submit": {"requests":count, "status_counts":dict(sorted(counts.items())),
                                  "unique_queue_items":len({item["id"] for _, item in attempts})},
            "cancelled_retry_returns_original": True,
            "archive_reads_when_slicer_disabled": True,
            "negative_cases": {
                "unconfirmed": 409, "cross_preview_or_config": 409, "artifact_override": 422,
                "missing_second_plate_before_enqueue": 409,
                "valid_cross_result_package_before_enqueue": 409,
                "post_enqueue_substitution": {"state":blocked["state"], "printable":blocked["printable"],
                                              "archive_error":blocked["archive"]["error"], "download":409},
                "cancelled_damaged_item_retains_error_across_restart": True,
                "exact_original_bytes_restore_pending": True,
                "post_enqueue_truncated_plate": {"state":damaged_plate["state"],
                                                 "printable":damaged_plate["printable"], "download":409},
            },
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
    QueueHTTP.api_args = ("--bambu-studio", str(args.bambu_studio.resolve()),
                         "--bambu-profiles", str(args.bambu_profiles.resolve()))
    QueueHTTP.evidence_path = args.evidence
    suite = unittest.TestSuite([QueueHTTP("test_real_queue")])
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())

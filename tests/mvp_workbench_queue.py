#!/usr/bin/env python3
"""Dedicated-cloud MVP verification using Chromium, rootless CAD and real Bambu Studio."""
import argparse
from contextlib import closing
from importlib import import_module
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from uuid import uuid4
import xml.etree.ElementTree as ET
import zipfile

from playwright.sync_api import expect, sync_playwright

import http_contract
from m3_slice_http import sha
from m4_queue_http import QUEUE, QueueHTTP


ROOT = http_contract.ROOT
sys.path.insert(0, str(ROOT / "web/scripts"))
workbench = import_module("check-m2-workbench")
slice_ui = import_module("check-slice-workbench")
measurement = import_module("check-measurement-toolbar")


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
        self.web_port = port()
        while self.web_port == self.api_port:
            self.web_port = port()
        self.url = f"http://127.0.0.1:{self.api_port}"
        self.web = f"http://127.0.0.1:{self.web_port}"
        self.args.output.mkdir(parents=True, exist_ok=True)
        self.cad_args = ("--cad-python", sys.executable, "--docker-socket", self.args.docker_socket,
                         "--agent-image", self.args.agent_image)
        self.slice_args = ("--bambu-studio", str(self.args.bambu_studio),
                           "--bambu-profiles", str(self.args.bambu_profiles))
        self.combined_args = (*self.cad_args, *self.slice_args)
        with (self.args.output / "vite.log").open("w") as log:
            web = subprocess.Popen([str(ROOT / "web/node_modules/.bin/vite"), "--host", "127.0.0.1",
                                    "--port", str(self.web_port), "--strictPort"],
                                   cwd=ROOT / "web", env={**os.environ, "MARKER_API_URL": self.url},
                                   stdout=log, stderr=subprocess.STDOUT)
        self.processes.append(web)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and web.poll() is None:
            try:
                with urllib.request.urlopen(self.web, timeout=1) as response:
                    if response.status == 200:
                        return
            except (OSError, TimeoutError):
                time.sleep(0.1)
        self.fail("Vite did not start; see vite.log")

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

    def browser_scenario(self, playwright, sid, label, after_section=None):
        directory = self.args.output / label
        directory.mkdir(exist_ok=True)
        browser = playwright.chromium.launch(executable_path=self.args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        try:
            return workbench.scenario(browser, f"{self.web}/?session={sid}", directory, after_section)
        finally:
            browser.close()

    def replay_original(self, playwright, sid, note, expected_face):
        browser = playwright.chromium.launch(executable_path=self.args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        ])
        try:
            page = browser.new_page(viewport={"width": 1540, "height": 960})
            page.goto(f"{self.web}/?session={sid}")
            chip = page.get_by_role("article", name="已发送消息").filter(has_text=note)
            workbench.button(chip, note).click()
            tab = page.get_by_role("tab", name=f"模型 · 风扇座 · {workbench.review.B}", exact=True)
            expect(tab).to_have_attribute("aria-selected", "true")
            workbench.review.selected(page, expected_face.rsplit("/", 1)[-1])
        finally:
            browser.close()

    def browser_lineage(self, sid, report):
        source = report["source_reference"]
        base = source["preview_id"]
        self.assertEqual(base, report["base_preview_id"])
        base_path = f"/v1/previews/{base}"
        messages = self.request("GET", f"/v1/sessions/{sid}/messages")
        message = next(item for item in messages if item["id"] == report["source_message_id"])
        attachment = next(item for item in message["attachments"] if item["id"] == report["source_attachment_id"])
        annotation = attachment["source"]["annotation"]
        self.assertEqual(annotation["reference"], source)
        resolved = self.request("POST", base_path + "/resolve", source)
        self.assertEqual(resolved["api_reference"], source)
        self.assertIn({**annotation, "preview_id":base}, self.request("GET", base_path + "/annotations"))
        old = self.request("GET", f"/v1/attempts/{report['superseded_attempt']['id']}")
        new = self.request("GET", f"/v1/attempts/{report['winning_attempt']['id']}")
        for attempt, depth, state in ((old, 2.1, "superseded"), (new, 2.4, "completed")):
            self.assertEqual(attempt["state"], state)
            self.assertEqual(attempt["base_preview_id"], base)
            self.assertEqual(attempt["sample_recess_edit"], {
                "message_id": message["id"], "attachment_id": attachment["id"], "depth_mm": depth,
            })
            checkpoint = attempt["checkpoint"]
            self.assertEqual(checkpoint["cad_reference"], resolved["cad_reference"])
            self.assertEqual(checkpoint["annotation_id"], annotation["id"])
            self.assertEqual(checkpoint["depth_mm"], depth)
        winner = self.request("GET", f"/v1/previews/{report['winning_preview_id']}")
        self.assertEqual(winner["attempt_id"], new["id"])
        self.assertEqual(winner["base_preview_id"], base)
        self.assertEqual(winner["cad_identity"]["geometry_sha256"], report["winning_model_brep_sha256"])
        return winner, old, new, annotation, resolved

    def exact_input_mesh(self, stl, prepared):
        """Compare every ordered triangle of both real slicer inputs to the frozen STL."""
        count, = struct.unpack_from("<I", stl, 80)
        self.assertEqual(len(stl), 84 + 50 * count)
        triangles = [row[3:12] for row in struct.iter_unpack("<12fH", stl[84:])]
        with zipfile.ZipFile(io.BytesIO(prepared)) as project:
            model = ET.fromstring(project.read("3D/3dmodel.model"))
        ns = {"c": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
        meshes = model.findall("./c:resources/c:object/c:mesh", ns)
        self.assertEqual(len(meshes), 2)
        for mesh in meshes:
            vertices = [tuple(float(node.attrib[key]) for key in "xyz")
                        for node in mesh.findall("./c:vertices/c:vertex", ns)]
            imported = [tuple(value for key in ("v1", "v2", "v3") for value in vertices[int(node.attrib[key])])
                        for node in mesh.findall("./c:triangles/c:triangle", ns)]
            self.assertEqual(imported, triangles)
        return count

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

    def advance_candidate(self, sid, report):
        path = f"/v1/sessions/{sid}"
        session = self.request("GET", path)
        third = self.request("POST", path + "/sample-recess-edits", {
            "expected_input_revision": session["input_revision"],
            "message_id": report["source_message_id"], "attachment_id": report["source_attachment_id"],
            "depth_mm": 2.7,
        }, expected=201)
        deadline = time.monotonic() + 100
        while time.monotonic() < deadline:
            state = self.request("GET", f"/v1/attempts/{third['id']}")
            if state["state"] == "completed":
                new_id = self.request("GET", path)["current_preview_id"]
                self.assertNotEqual(new_id, report["winning_preview_id"])
                latest = self.request("GET", f"/v1/previews/{new_id}")
                self.assertEqual(latest["attempt_id"], third["id"])
                self.assertEqual(latest["parameters"]["edited_recess_depth_mm"], 2.7)
                return latest
            self.assertEqual(state["state"], "running", state)
            time.sleep(0.2)
        self.fail("The newer candidate did not archive within 100 s")

    def freeze_more_legacy_attachments(self, sid, base):
        preview = self.request("GET", f"/v1/previews/{base}")
        review_url = f"/v1/previews/{base}/cad-review"
        first_edge = next(ref for ref in preview["geometry_refs"] if ref["kind"] == "edge")
        edge = {**first_edge, "preview_id":base}
        ring = self.request("POST", review_url, {"operation":"edge_loops","edge":edge})["result"]["candidates"][0]
        section = self.request("POST", review_url, {"operation":"section","section_id":"legacy-cut",
                                                    "revision":7,"origin_mm":[0,18,0],"normal":[0,-1,0]})["result"]
        self.assertEqual(section["status"], "intersected")
        payload = {"submission_id":str(uuid4()),"text":"保留公开样件原边环与剖面","attachments":[
            {"id":str(uuid4()),"preview_id":base,"source":{
                "kind":"edge_loop","loop_id":ring["loop_id"],"edge_id":edge["entity_id"],
            }},
            {"id":str(uuid4()),"preview_id":base,"source":{
                "kind":"section_contour","section_id":section["section_id"],"revision":section["revision"],
                "name":"原孔位剖面",
                # Viewer display frame has its own handedness. The CAD transport
                # axes stay in the worker result and are not a saved camera.
                "plane":{"origin":section["plane"]["origin"],"normal":section["plane"]["normal"],
                         "horizontal_axis":[1,0,0],"vertical_axis":[0,0,1]},
                "view":{"x":2,"y":-3,"zoom":1.4,"flipped":True},
                "brep_sha256":section["brep"]["sha256"],"edge_ordinal":section["edges"][0]["brep_edge_ordinal"],
            }},
        ]}
        receipt = self.request("POST", f"/v1/sessions/{sid}/messages", payload, expected=201)
        self.assertEqual(receipt["attachments"][0]["source"]["ring"], ring)
        self.assertEqual(receipt["attachments"][1]["source"]["section"]["brep"]["sha256"], section["brep"]["sha256"])
        return payload, receipt

    def verify_web_upgrade(self, playwright):
        data = self.scratch / "web-v3"
        self.serve(data, self.args.web_baseline_bin_dir, self.cad_args, "web-v3-before")
        before = self.schema()
        self.assertEqual(before, 3)
        sid = self.seed_ab()
        report = self.browser_scenario(playwright, sid, "web-v3-browser")
        winner, old, new, note, resolved = self.browser_lineage(sid, report)
        replay_payload, archive_message = self.freeze_more_legacy_attachments(sid, report["base_preview_id"])
        state = {"session":self.request("GET", f"/v1/sessions/{sid}"),
                 "messages":self.request("GET", f"/v1/sessions/{sid}/messages"),
                 "events":self.request("GET", f"/v1/sessions/{sid}/events")}
        files = {entry["download_url"]:self.request("GET", entry["download_url"], raw=True)
                 for entry in winner["snapshot"]["artifacts"]}
        self.serve(data, self.args.bin_dir, self.combined_args, "web-v3-after")
        self.assertEqual(self.schema(), 5)
        self.assertEqual(self.request("GET", QUEUE)["items"], [])
        self.assertEqual(self.request("GET", f"/v1/sessions/{sid}"), state["session"])
        self.assertEqual(self.request("GET", f"/v1/sessions/{sid}/messages"), state["messages"])
        self.assertEqual(self.request("GET", f"/v1/sessions/{sid}/events"), state["events"])
        self.assertEqual(self.request("POST", f"/v1/sessions/{sid}/messages", replay_payload), archive_message)
        after_winner, after_old, after_new, after_note, after_resolved = self.browser_lineage(sid, report)
        self.assertEqual((after_winner, after_old, after_new, after_note, after_resolved),
                         (winner, old, new, note, resolved))
        for url, data in files.items():
            self.assertEqual(self.request("GET", url, raw=True), data)
        self.replay_original(playwright, sid, note["text"], resolved["api_reference"]["entity_id"])
        return {"before_version":before,"after_version":5,"session_id":sid,
                "attachment_kinds":sorted({attachment["source"]["kind"] for message in state["messages"]
                                           for attachment in message["attachments"]}),
                "old_and_winning_checkpoint_equal":True,"source_resolved_reference":resolved["cad_reference"],
                "candidate_assets_byte_equal":len(files),"winner_brep_sha256":report["winning_model_brep_sha256"],
                "message_idempotency_and_browser_replay":True}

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
        self.serve(data, self.args.bin_dir, self.combined_args, "queue-v4-after")
        self.assertEqual(self.schema(), 5)
        self.assertEqual(self.request("GET", f"/v1/sessions/{sid}/messages"), [])
        self.assertEqual(self.request("GET", path), archived_slice)
        self.assertEqual(self.request("GET", self.queue_path(item)), cancelled)
        self.assertEqual(self.request("POST", QUEUE, selection), cancelled)
        self.checked_downloads(cancelled, files)
        self.assertEqual(self.approve(preview), item["binding"]["approval"])
        return {"before_version":before,"after_version":5,"slice_id":selection["slice_id"],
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

    def check_frontend(self, page, turn, winner, base, section, wall, output):
        cad = workbench.cad
        winner_id = winner["id"]
        choose = workbench.choose
        button = workbench.button

        choose(page, "测量", "两点距离")
        for fraction in (0, 1):
            page.mouse.click(*measurement.section_xy(page, section, wall, fraction))
        expect(cad.focused(page).get_by_label("测量读数")).to_contain_text("距离 2.40 mm")
        drawing = cad.drawing(cad.focused(page))
        expect(drawing).to_have_attribute("data-section-digest", section["brep"]["sha256"])
        first, second = drawing.locator(".measurement-point").evaluate_all(
            "nodes => nodes.map(n => [Number(n.getAttribute('cx')), Number(n.getAttribute('cy'))])")
        self.assertAlmostEqual(abs(second[1] - first[1]), 2.4)
        page.screenshot(path=output / "candidate-distance.png")

        label = "候选 · 孔深 2.4 mm"
        cad.focus_model(page, label)
        button(cad.focused(page), "顶视图").click()
        choose(page, "测量", "孔径")
        circle = cad.response_to(page, "measure_circle", lambda: page.mouse.click(*measurement.project(page, (18, 14.5, 6))))
        self.assertEqual(circle["identity"], winner["cad_identity"])
        self.assertEqual(circle["status"], "measured")
        self.assertAlmostEqual(circle["diameter_mm"], 7)
        expect(cad.focused(page).get_by_label("测量读数")).to_contain_text("Ø7.00 mm")

        original = cad.open_cut(page, 1, "XZ", (0, 18, 0), source=workbench.review.B)
        self.assertEqual(original["identity"], base["cad_identity"])
        self.assertEqual(original["plane"]["origin"], section["plane"]["origin"])
        self.assertEqual(original["plane"]["normal"], section["plane"]["normal"])
        original_wall, = (edge for edge in original["edges"] if edge["geometry_type"] == "LINE"
                          and all(abs(point[0] - 21.5) < 1e-7 and abs(point[1] - 18) < 1e-7
                                  for point in (edge["start_mm"], edge["end_mm"])))
        self.assertAlmostEqual(original_wall["length_mm"], 1.8)
        cad.focus_model(page, workbench.review.B)

        def open_source(panel):
            button(panel, "打开来源模型").click()
            cad.focus_model(page, label)
            expect(measurement.model(page)).to_have_attribute("data-preview-id", winner_id)
            expect(cad.focused(page).get_by_label("测量读数")).to_contain_text("Ø7.00 mm")

        evidence = slice_ui.exercise(page, output, prepare=lambda: button(turn, "准备此版本切片").click(),
                                    preview_id=winner_id, open_source=open_source)
        return {"ue08": evidence, "candidate_preview_id": winner_id,
                "candidate_section_brep": section["brep"]["sha256"], "original_section_brep": original["brep"]["sha256"],
                "candidate_distance_mm": wall["length_mm"], "original_wall_mm": original_wall["length_mm"],
                "candidate_circle": {"reference": circle["reference"], "diameter_mm": circle["diameter_mm"]}}

    def verify_candidate(self, playwright, frontend=False):
        data = self.scratch / "candidate"
        self.serve(data, self.args.bin_dir, self.combined_args, "candidate-start")
        self.assertEqual(self.schema(), 5)
        sid = self.seed_ab()
        report = self.browser_scenario(playwright, sid, "candidate-browser", self.check_frontend if frontend else None)
        winner, _, _, note, resolved = self.browser_lineage(sid, report)
        base = self.request("GET", f"/v1/previews/{report['base_preview_id']}")
        self.assertNotEqual(winner["cad_identity"]["geometry_sha256"], base["cad_identity"]["geometry_sha256"])
        self.assertNotEqual(winner["artifact"]["sha256"], base["artifact"]["sha256"])
        if frontend:
            evidence = report["frontend"]["ue08"]
            path = f"/v1/slices/{evidence['slice_id']}"
            ready = self.request("GET", path)
            item = self.request("GET", f"{QUEUE}/{evidence['queue_id']}")
            approval = ready["job"]["approval"]
            selection = self.selection(ready, evidence["confirmation_id"])
            self.check_binding(item, winner, approval, ready, selection)
            files = self.check_archive(path, ready, winner, approval, enable_support=True)
            files["receipt.json"] = self.raw_artifact(path, "receipt.json")
            self.checked_downloads(item, files)
        else:
            path, ready, files, selection, item = self.build_queue_item(winner)
        stl = self.download(winner)
        triangles = self.exact_input_mesh(stl, files["input.3mf"])
        self.assertEqual(item["binding"]["cad_identity"]["geometry_sha256"], report["winning_model_brep_sha256"])
        self.assertEqual(item["binding"]["approval"]["model_stl_sha256"], sha(stl))
        self.assertEqual(self.request("POST", QUEUE, selection), item)

        latest = self.advance_candidate(sid, report)
        self.assertNotEqual(latest["cad_identity"]["geometry_sha256"], winner["cad_identity"]["geometry_sha256"])
        self.assertEqual(self.request("GET", self.queue_path(item)), item)
        self.checked_downloads(item, files)

        messages_url = f"/v1/sessions/{sid}/messages"
        messages = self.request("GET", messages_url)
        saved_result = self.request("GET", path)
        self.serve(data, self.args.bin_dir, self.combined_args, "candidate-restart")
        self.assertEqual(self.request("GET", f"/v1/sessions/{sid}")["current_preview_id"], latest["id"])
        self.assertEqual(self.request("GET", messages_url), messages)
        self.assertEqual(self.request("GET", path), saved_result)
        self.assertEqual(self.request("GET", self.queue_path(item)), item)
        self.checked_downloads(item, files)
        self.replay_original(playwright, sid, note["text"], resolved["api_reference"]["entity_id"])
        damage = self.check_damaged_queue(data, item)
        return {
            **({"frontend": report["frontend"]} if frontend else {}),
            "session_id":sid,"browser":report["browser"],"source_reference":report["source_reference"],
            "source_native_reference":resolved["cad_reference"],"message_id":report["source_message_id"],
            "attachment_id":report["source_attachment_id"],"superseded_attempt":report["superseded_attempt"]["id"],
            "winning_attempt":report["winning_attempt"]["id"],"winner_preview":winner["id"],
            "winner_brep_sha256":report["winning_model_brep_sha256"],"winner_stl_sha256":sha(stl),
            "manifest_sha256":item["binding"]["approval"]["manifest_sha256"],
            "section_wall":report["section_wall"],"late_snapshot_rejected":report["late_valid_snapshot"],
            "slicer":ready["result"]["slicer_observations"]["slicer"],
            "same_ordered_triangles_on_both_input_plates":triangles,
            "slice_id":selection["slice_id"],"confirmation_id":selection["confirmation_id"],
            "queue_id":item["id"],"archive_byte_equal_after_restart":len(files),
            "key_artifacts":{name:item["binding"]["artifacts"][name] for name in (
                "receipt.json","effective-config.json","input.3mf","sliced.3mf",
                "plate_1-input.json","plate_1.gcode","plate_2-input.json","plate_2.gcode")},
            "latest_preview_after_enqueue":latest["id"],"latest_preview_depth_mm":2.7,
            "duplicate_enqueue_same_id":True,"original_browser_reference_after_restart":True,
            "damaged_copy":damage,
        }

    def test_mvp(self):
        if self.args.phase != "queue-upgrade":
            with sync_playwright() as playwright:
                if self.args.phase == "frontend":
                    self.write_evidence("frontend-browser-to-queue", self.verify_candidate(playwright, frontend=True))
                    print("Verified the browser candidate, measurements, slice confirmation and local queue.", flush=True)
                if self.args.phase in ("all", "candidate"):
                    candidate = self.verify_candidate(playwright)
                    self.write_evidence("browser-to-queue", candidate)
                    print("Browser-derived 2.4 mm candidate and restarted queue verified.", flush=True)
                if self.args.phase in ("all", "web-upgrade"):
                    web_upgrade = self.verify_web_upgrade(playwright)
                    self.write_evidence("web-schema-upgrade", web_upgrade)
                    print("PR #24 schema 3 data and browser attachment replay verified.", flush=True)
        if self.args.phase in ("all", "queue-upgrade"):
            queue_upgrade = self.verify_queue_upgrade()
            self.write_evidence("queue-schema-upgrade", queue_upgrade)
            print("PR #25 schema 4 slice, confirmation, cancellation and archive verified.", flush=True)
        if self.args.phase == "all":
            self.write_evidence("mvp-workbench-queue", {
                "browser_to_queue":candidate,
                "schema_upgrades":{"web_24":web_upgrade,"queue_25":queue_upgrade},
            })

    def write_evidence(self, name, evidence):
        (self.args.output / f"{name}.json").write_text(json.dumps(evidence, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("bin-dir", "bambu-studio", "bambu-profiles", "output"):
        parser.add_argument("--" + arg, type=lambda value: Path(value).resolve(), required=True)
    for arg in ("web-baseline-bin-dir", "queue-baseline-bin-dir"):
        parser.add_argument("--" + arg, type=lambda value: Path(value).resolve())
    parser.add_argument("--scratch-dir", type=Path)
    parser.add_argument("--agent-image", required=True)
    parser.add_argument("--docker-socket", default="/var/run/docker.sock")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--phase", choices=("all", "candidate", "frontend", "web-upgrade", "queue-upgrade"), default="all")
    MVP.args = parser.parse_args()
    if MVP.args.phase in ("all", "web-upgrade") and not MVP.args.web_baseline_bin_dir:
        parser.error("--web-baseline-bin-dir is required for web-upgrade")
    if MVP.args.phase in ("all", "queue-upgrade") and not MVP.args.queue_baseline_bin_dir:
        parser.error("--queue-baseline-bin-dir is required for queue-upgrade")
    suite = unittest.TestSuite([MVP("test_mvp")])
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())

#!/usr/bin/env python3
"""Verify the prepared Diff trial and the #22 standalone slice database upgrade."""
import argparse
import json
from pathlib import Path
import tempfile
import unittest

from playwright.sync_api import expect, sync_playwright

from m3_slice_http import sha
from m4_queue_http import QUEUE
from mvp_workbench_queue import MVP, port, workbench


class Trial(MVP):
    def setUp(self):
        self.args.output.mkdir(parents=True, exist_ok=True)
        self.url = self.args.api.rstrip("/")
        self.web = self.args.web.rstrip("/")

    def check_diff(self, fixture, base, winner, annotation):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=self.args.chromium, args=[
                "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            ])
            try:
                page = browser.new_page(viewport={"width": 1700, "height": 1000})
                page.set_default_timeout(25000)
                requests, responses, errors = [], [], []
                page.on("request", lambda request: requests.append(request.url))
                page.on("response", lambda response: responses.append(response))
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(self.web + "/")
                turn = page.get_by_role("article", name="已发送消息").filter(has_text=annotation["text"])
                candidate = turn.locator(".sample-edit-attempt").filter(has_text="候选 · 孔深 2.4 mm")
                expect(candidate).to_contain_text("当前候选")
                workbench.button(candidate, "审查变更").click()
                panel = page.get_by_role("region", name="变更审查")
                listing = panel.get_by_label("CAD 变更列表")
                removal = listing.get_by_role("button", name="删除 17.643 mm³")
                expect(removal).to_be_visible()

                overlay = f"/v1/previews/{winner['id']}/artifacts/diff/removed/model.glb"
                with page.expect_response(lambda reply: reply.url.endswith(overlay) and reply.ok) as loaded:
                    removal.click()
                canvas = workbench.cad.focused(page).locator(".model-canvas")
                expect(canvas).to_have_attribute("data-preview-id", base["id"])
                expect(canvas).to_have_attribute("data-diff-side", "removed")
                mesh_count = int(canvas.get_attribute("data-diff-meshes"))
                self.assertGreater(mesh_count, 0)
                overlay_sha = sha(loaded.value.body())
                descriptor = next(item for item in winner["snapshot"]["artifacts"]
                                  if item["name"] == "diff/removed/model.glb")
                self.assertEqual(overlay_sha, descriptor["sha256"])
                page.screenshot(path=self.args.output / "trial-removed.png")

                workbench.button(panel, "并排精确剖面").click()
                before = page.get_by_role("region", name="基准剖面")
                after = page.get_by_role("region", name="候选剖面")
                expect(before.get_by_text("实测孔深 1.80 mm")).to_be_visible()
                expect(after.get_by_text("实测孔深 2.40 mm")).to_be_visible()
                expect(workbench.cad.drawing(before).locator("polyline[data-measured]")).to_have_count(1)
                expect(workbench.cad.drawing(after).locator("polyline[data-measured]")).to_have_count(1)
                self.assertEqual(workbench.cad.drawing(before).get_attribute("viewBox"),
                                 workbench.cad.drawing(after).get_attribute("viewBox"))
                sections = []
                for response in responses:
                    if response.url.endswith("/cad-review") and response.request.method == "POST" and response.ok:
                        body = response.request.post_data_json
                        if body.get("operation") == "section" and body["section_id"].startswith("diff-section-"):
                            sections.append((body, response.json()))
                self.assertEqual(len(sections), 2)
                self.assertEqual(sections[0][0], sections[1][0])
                cut = sections[0][0]
                self.assertEqual(cut["origin_mm"], [0, 18, 0])
                self.assertEqual(cut["normal"], [0, -1, 0])
                section_inputs = {reply["preview_id"]:reply["cad_identity"]["geometry_sha256"]
                                  for _, reply in sections}
                self.assertEqual(section_inputs, {preview["id"]:preview["cad_identity"]["geometry_sha256"]
                                                  for preview in (base, winner)})
                self.assertFalse(any(fragment in url for url in requests for fragment in (
                    "/approve", "/v1/model-approvals/", "/v1/slices/", "/v1/print-queue",
                )))
                self.assertEqual(errors, [])
                page.screenshot(path=self.args.output / "trial-paired-sections.png")
                return {"chromium":browser.version, "root":self.web, "source_message_id":fixture["source_message_id"],
                        "archived_overlay_sha256":overlay_sha,"overlay_meshes":mesh_count,
                        "removed_volume_mm3":17.643,"paired_depths_mm":[1.8,2.4],
                        "paired_section_inputs":section_inputs,"plane":cut,"slice_or_queue_request_from_ui":False}
            finally:
                browser.close()

    def test_trial(self):
        fixture = json.loads(self.args.source_report.read_text())
        base = self.request("GET", f"/v1/previews/{fixture['base_preview_id']}")
        sid = base["session_id"]
        self.assertEqual(self.request("GET", f"/v1/sessions/{sid}")["current_preview_id"],
                         fixture["winning_preview_id"])
        winner, _, _, annotation, resolved = self.browser_lineage(sid, fixture)
        diff = self.check_diff(fixture, base, winner, annotation)
        _, result, files, selection, item = self.build_queue_item(winner)
        self.assertEqual(self.exact_input_mesh(self.download(winner), files["input.3mf"]),
                         result["result"]["slicer_observations"]["plates"][0]["triangle_count"])
        self.assertEqual(item["binding"]["cad_identity"]["geometry_sha256"], diff["paired_section_inputs"][winner["id"]])
        self.assertEqual(self.request("POST", QUEUE, selection), item)
        self.assertEqual(self.request("GET", f"/v1/sessions/{sid}")["current_preview_id"], winner["id"])
        self.write_evidence("trial-browser-and-http", {
            "preview_session":sid,"source_native_reference":resolved["cad_reference"],
            "preview_id":winner["id"],"manifest_sha256":item["binding"]["approval"]["manifest_sha256"],
            "geometry_sha256":winner["cad_identity"]["geometry_sha256"],"browser":diff,
            "slicer":result["result"]["slicer_observations"]["slicer"],
            "slice_id":selection["slice_id"],"confirmation_id":selection["confirmation_id"],"queue_id":item["id"],
            "receipt_sha256":selection["receipt_sha256"],"queue_state":item["state"],
            "artifact_digests":{name:item["binding"]["artifacts"][name]["sha256"] for name in (
                "input.3mf","sliced.3mf","plate_1.gcode","plate_2.gcode")},
        })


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
        self.assertEqual(self.schema(), 8)
        self.assertEqual(self.request("GET", path), confirmed)
        self.assertEqual(self.approve(preview), approval)
        self.assertEqual(self.request("POST", path + "/confirm", ready["confirm_with"]), confirmation)
        for name, original in files.items():
            self.assertEqual(self.raw_artifact(path, name), original)
        self.assertEqual(self.request("GET", QUEUE), {"items": [], "next_after": None})
        self.assertEqual(self.request("GET", f"/v1/sessions/{sid}/messages"), [])
        self.write_evidence("slice-22-upgrade", {
            "baseline":"d9c4e57","before_version":3,"after_version":8,"preview_id":pid,
            "slicer":ready["result"]["slicer_observations"]["slicer"],
            "approval_id":approval["id"],"original_confirmation":confirmation,
            "archives_byte_equal_after_upgrade":len(files),"queue_initially_empty":True,
            "artifact_sha256":{name:sha(files[name]) for name in ("receipt.json","sliced.3mf",
                                                                 "plate_1.gcode","plate_2.gcode")},
        })


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    live = modes.add_parser("preview")
    live.add_argument("--api", default="http://127.0.0.1:3011")
    live.add_argument("--web", default="http://127.0.0.1:5173")
    live.add_argument("--chromium", default="/usr/bin/chromium")
    live.add_argument("--source-report", required=True, type=Path)
    live.add_argument("--output", required=True, type=Path)
    migration = modes.add_parser("schema22")
    for name in ("baseline-bin-dir", "bin-dir", "bambu-studio", "bambu-profiles", "output"):
        migration.add_argument("--" + name, type=lambda value: Path(value).resolve(), required=True)
    migration.add_argument("--scratch-dir", type=Path)
    args = parser.parse_args()
    test, method = (Trial, "test_trial") if args.mode == "preview" else (SliceUpgrade, "test_slice_upgrade")
    test.args = args
    suite = unittest.TestSuite([test(method)])
    raise SystemExit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())

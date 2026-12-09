#!/usr/bin/env python3
"""Run managed corrections and multipart slicing against one production workbench."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile

from playwright.sync_api import expect, sync_playwright

from exploded_preview_browser import invalid_bounds
from managed_cad_receipts_browser import scenario as corrections
from multipart_review_browser import scenario as multipart
from multipart_source_release_workbench import STL_SHA256
from single_host_deployment import Deployment, ROOT, record_web_crypto, result


def check_corrected_archive(playwright, url, report):
    api = playwright.request.new_context(base_url=url)
    try:
        correction = report["correction"]
        revisions = correction["revisions"]
        event_ids = {item["id"] for item in revisions}
        events = result(api.get(f"/v1/sessions/{revisions[0]['session_id']}/events"))
        assert [event for event in events if event["id"] in event_ids] == revisions
        archived = correction["winner_preview_id"]
        preview = result(api.get(f"/v1/previews/{archived}"))
        assert preview["attempt_id"] == revisions[-1]["attempt_id"]
        assert preview["parameters"]["edited_recess_depth_mm"] == correction["exact_depth_mm"]
        model = api.get(f"/v1/previews/{archived}/artifacts/model.glb")
        assert model.ok and sha256(model.body()).hexdigest() == correction["winner_glb_sha256"]
    finally:
        api.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch-parent", type=Path, required=True)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    expect.set_options(timeout=20_000)
    with tempfile.TemporaryDirectory(prefix="marker-unified-", dir=args.scratch_parent) as scratch, sync_playwright() as pw:
        workspace = Path(scratch)
        fixture = workspace / "fixture"
        subprocess.run([os.environ["MARKER_CAD_PYTHON"], "-m", "cad_samples.multipart_fixture",
                        "--base-height", "4", "--output", fixture], cwd=ROOT, check=True)
        deploy = Deployment(workspace / "data", output)
        browser = pw.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage", "--no-proxy-server",
        ])
        try:
            url = deploy.start("production")
            deploy.seed(url)
            context = browser.new_context(base_url=url, viewport={"width": 1540, "height": 960})
            record_web_crypto(context)
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            receipt = corrections(page, deploy, output)
            assert not errors, errors
            context.close()
            print("Managed Agent workbench passed", flush=True)

            review = multipart(browser, deploy, output, fixture, explosion=True, url=url)
            assert review["original_stl_sha256"] == STL_SHA256
            invalid_bounds(browser, deploy.url, review)
            check_corrected_archive(pw, deploy.url, receipt)
            correction = receipt["correction"]
            summary = {
                "status": "passed",
                "browser": browser.version,
                "first_receipt_s": receipt["receipt_from_submit_s"],
                "first_cad_progress_s": receipt["agent_first_progress_from_submit_s"],
                "correction_receipts_s": [correction[version]["receipt_from_submit_s"] for version in ("middle", "latest")],
                "final_cad_progress_s": correction["latest"]["agent_first_progress_from_submit_s"],
                "receipts_before_old_cleanup": correction["receipts_before_old_cleanup"],
                "obsolete_agent_write_status": correction["stale_progress_and_preview_status"],
                "corrected_section_depth_mm": correction["exact_depth_mm"],
                "explosion_and_reset": all(review["explosion"][key] for key in (
                    "pose_and_canvas_equal_after_reset", "close_reset_both_viewers", "refresh_reset",
                    "sliced_while_exploded_with_pin_hidden", "historical_annotation_reset")),
                "multipart_section_x_mm": review["section_x_coordinates_mm"],
                "h2c_plates": len(review["input_3mf_x_bounds_mm_by_plate"]),
                "queue_files_verified_after_restart": len(review["queue_archives"]),
                "corrected_preview_and_receipts_verified_after_restart": True,
            }
            assert summary["explosion_and_reset"] and summary["h2c_plates"] == 2
            rendered = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
            (output / "unified-summary.json").write_text(rendered)
            print(rendered, end="")
        except Exception:
            for index, page in enumerate(page for ctx in browser.contexts for page in ctx.pages):
                page.screenshot(path=output / f"failure-{index}.png", timeout=7000)
            raise
        finally:
            browser.close()
            deploy.stop()


if __name__ == "__main__":
    main()

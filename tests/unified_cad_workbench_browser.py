#!/usr/bin/env python3
"""Review multipart models and slicing in the production workbench."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

from playwright.sync_api import expect, sync_playwright

from exploded_preview_browser import invalid_bounds
from multipart_review_browser import scenario as multipart
from multipart_source_release_workbench import STL_SHA256
from single_host_deployment import Deployment, ROOT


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
            review = multipart(browser, deploy, output, fixture, explosion=True, url=url)
            assert review["original_stl_sha256"] == STL_SHA256
            invalid_bounds(browser, deploy.url, review)
            summary = {
                "status": "passed",
                "browser": browser.version,
                "explosion_and_reset": all(review["explosion"][key] for key in (
                    "pose_and_canvas_equal_after_reset", "close_reset_both_viewers", "refresh_reset",
                    "sliced_while_exploded_with_pin_hidden", "historical_annotation_reset")),
                "multipart_section_x_mm": review["section_x_coordinates_mm"],
                "h2c_plates": len(review["input_3mf_x_bounds_mm_by_plate"]),
                "queue_files_verified_after_restart": len(review["queue_archives"]),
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

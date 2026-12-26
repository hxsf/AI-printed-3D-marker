#!/usr/bin/env python3
"""Preserve production preview supplements and queue assets through restart."""

import argparse
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import tempfile

from playwright.sync_api import sync_playwright

from single_host_deployment import Deployment


supp = import_module("check-preview-supplements")
fixture = supp.fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--bin-dir", type=Path, default=fixture.ROOT / "target/debug")
    parser.add_argument("--scratch-parent", type=Path)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.scratch_parent) as temp, sync_playwright() as pw:
        deploy = Deployment(Path(temp) / "data", args.output)
        browser = pw.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        try:
            args.url = deploy.start("supplements")
            report = supp.scenario(browser, args)
            deploy.stop()
            with browser.new_context(base_url=deploy.start("supplements-restored")) as context:
                api = context.request
                preview = fixture.reply(api.get(f"/v1/previews/{report['b']}"))
                assert supp.verify_model_assets(api, preview) == report["model_files"]
                events = fixture.reply(api.get(f"/v1/sessions/{report['session']}/events"))
                by_id = {event["id"]: event for event in events if event["kind"] == "supplement"}
                materials = {kind: by_id[event_id] for kind, event_id in report["events"].items()}
                assert all(e["preview_id"] == preview["id"] for e in materials.values())
                image = supp.asset(api, materials["image"], "image/png")
                section = json.loads(supp.asset(api, materials["section"], "application/json"))
                assert sha256(image).hexdigest() == report["image_sha256"]
                assert section["result"]["brep"]["sha256"] == report["section_brep_sha256"]
                queued, = fixture.reply(api.get("/v1/print-queue"))["items"]
                assert queued["id"] == report["queue_item"]
                assert fixture.archive_digests(api, queued) == report["queue_artifacts"]
            (args.output / "supplements.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        finally:
            browser.close()
            deploy.stop()


if __name__ == "__main__":
    main()

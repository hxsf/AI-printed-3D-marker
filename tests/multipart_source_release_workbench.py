#!/usr/bin/env python3
"""Exercise the built workbench against an isolated API when Docker cannot be started."""

import argparse
from functools import partial
from http.client import HTTPConnection
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from combined_schema_migration import inspect
from local_release_workbench import verify_git_source
import multipart_review_browser as multipart
from single_host_deployment import Deployment, ROOT, result

STL_SHA256 = "554d9a3fb2c0f01e4c6057535c8edec211db3c47c78b862c834152e60aca92e7"


class LoopbackWorkbench(Deployment):
    """Serve the unchanged build and forward same-origin /v1 requests to real Rust."""

    def __init__(self, data, output, bin_dir, web_dir):
        super().__init__(data, output, [bin_dir / "marker-api", "--data-dir", data,
            "--bind", "127.0.0.1:0", "--cad-python", os.environ["MARKER_CAD_PYTHON"],
            "--bambu-studio", os.environ["BAMBU_STUDIO"], "--bambu-profiles", os.environ["BAMBU_PROFILES"]])
        self.web_dir = web_dir
        self.front = None

    def start(self, label):
        api = urlsplit(super().start(label))
        catalog = self.data / "workbench-sessions.json"

        class Handler(SimpleHTTPRequestHandler):
            def forward(self):
                backend = HTTPConnection(api.hostname, api.port, timeout=120)
                length = int(self.headers.get("Content-Length", 0))
                content_type = self.headers.get("Content-Type")
                headers = {"Content-Type": content_type} if content_type else {}
                try:
                    backend.request(self.command, self.path, self.rfile.read(length) if length else None, headers)
                    response = backend.getresponse()
                    self.send_response(response.status)
                    for key, value in response.getheaders():
                        if key.lower() in ("content-type", "content-length", "content-disposition", "etag"):
                            self.send_header(key, value)
                    self.end_headers()
                    self.wfile.write(response.read())
                finally:
                    backend.close()

            def do_GET(self):
                if self.path.startswith("/v1/") or self.path == "/health":
                    self.forward()
                elif urlsplit(self.path).path == "/workbench-sessions.json":
                    body = catalog.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    super().do_GET()

            def do_POST(self):
                if self.path.startswith("/v1/"):
                    self.forward()
                else:
                    self.send_error(404)

            def log_message(self, *args):
                pass

        self.front = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=self.web_dir))
        self.thread = Thread(target=self.front.serve_forever)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.front.server_port}"
        return self.url

    def stop(self):
        if self.front is not None:
            self.front.shutdown()
            self.thread.join()
            self.front.server_close()
            self.front = None
        super().stop()


def multipart_release(pw, browser, workspace, output, args):
    fixture = workspace / "multipart-fixture"
    subprocess.run([os.environ["MARKER_CAD_PYTHON"], "-m", "cad_samples.multipart_fixture",
                    "--output", fixture, "--base-height", "4"], cwd=ROOT, check=True)
    deploy = LoopbackWorkbench(workspace / "multipart", output, args.bin_dir, args.web_dir)
    try:
        try:
            report = multipart.scenario(browser, deploy, output, fixture)
        except HTTPError as error:
            raise AssertionError(f"Multipart fixture archive failed ({error.code}): {error.read().decode()}") from error
        assert report["original_stl_sha256"] == STL_SHA256
        api = pw.request.new_context(base_url=deploy.url)
        try:
            previews = [result(api.get(f"/v1/previews/{pid}")) for pid in report["preview_ids"]]
            a, b = previews
            report["a_source"] = verify_git_source(deploy.data, api, a, None)
            report["b_source"] = verify_git_source(deploy.data, api, b, a["source_commit_id"])
            assert all(sorted(row["entity_id"] for row in p["geometry_refs"] if row["kind"] == "part")
                       == ["base", "pin"] for p in previews)
            report["schema"] = inspect(deploy.data)[0]
            assert report["schema"] == 8
        finally:
            api.dispose()
        return report
    finally:
        deploy.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    for key in ("bin_dir", "web_dir", "output"):
        setattr(args, key, getattr(args, key).resolve())
    args.output.mkdir(parents=True, exist_ok=True)
    expect.set_options(timeout=20_000)
    with TemporaryDirectory(prefix="marker-unified-data-") as temporary, sync_playwright() as pw:
        workspace = Path(temporary)
        browser = pw.chromium.launch(executable_path="/usr/bin/chromium", args=["--use-angle=swiftshader",
            "--enable-unsafe-swiftshader", "--disable-dev-shm-usage", "--no-proxy-server"])
        try:
            output = args.output / "multipart"
            output.mkdir(exist_ok=True)
            try:
                report = multipart_release(pw, browser, workspace, output, args)
            except BaseException:
                for index, context in enumerate(browser.contexts):
                    if context.pages:
                        context.pages[0].screenshot(path=output / f"failure-{index}.png", timeout=7000)
                raise
            (output / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
            print(f"Multipart Chromium {browser.version} PASS", flush=True)
        finally:
            browser.close()


if __name__ == "__main__":
    main()

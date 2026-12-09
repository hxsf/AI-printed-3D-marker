#!/usr/bin/env python3
"""Exercise the built workbench against an isolated API when Docker cannot be started."""

import argparse
from functools import partial
from http.client import HTTPConnection
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from shutil import copytree
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

import annotation_release_workbench as review
from combined_schema_migration import inspect
from local_release_workbench import bytes_at, confirm, download, history, publish, publish_ui
from local_release_workbench import request_for, sha, slice_job, verify_git_source
import multipart_review_browser as multipart
from single_host_deployment import Deployment, ROOT, archives, cad_ui as cad, context_status, result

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


def manual_candidate(api, url, bin_dir, base, depth):
    route = f"/v1/sessions/{base['session_id']}"
    state = result(api.get(route))
    assert state["current_preview_id"] == base["id"]
    attempt = result(api.post(route + "/attempts", data={
        "expected_input_revision": state["input_revision"],
        "base_preview_id": base["id"],
        "goal": json.dumps({"command": "set_manual_recess_depth", "depth_mm": depth}),
    }), 201)
    process = subprocess.run([bin_dir / "cad-agent", "--api", url, "--attempt", attempt["id"],
                              "--python", os.environ["MARKER_CAD_PYTHON"]],
                             cwd=ROOT, capture_output=True, text=True, timeout=90)
    assert process.returncode == 0, (process.stdout, process.stderr)
    reply = json.loads(process.stdout.strip().splitlines()[-1])
    assert reply["status"] == 201, reply
    preview = reply["body"]
    finished = result(api.get(f"/v1/attempts/{attempt['id']}"))
    assert finished["state"] == "completed" and finished["parameter_edit"]["result_preview_id"] == preview["id"]
    assert result(api.get(route))["current_preview_id"] == preview["id"]
    return preview


def source_release(pw, browser, workspace, output, args):
    before = workspace / "baseline-data"
    sid, c0, old_message, old_release, queue, c0_source, old_archives = review.seed_predecessor(
        pw, args.baseline_api, before, output)
    sqlite_before, git_before = inspect(before), review.git_files(before)
    assert sqlite_before[0] == 8 and git_before
    deploy = LoopbackWorkbench(workspace / "candidate", output, args.bin_dir, args.web_dir)
    restored = LoopbackWorkbench(workspace / "restored", output, args.bin_dir, args.web_dir)
    downloads = workspace / "downloads"
    downloads.mkdir()
    copytree(before, deploy.data)
    try:
        url = deploy.start("source-candidate")
        assert inspect(deploy.data) == sqlite_before and review.git_files(deploy.data) == git_before
        ctx = browser.new_context(base_url=url, viewport={"width": 1640, "height": 960}, accept_downloads=True)
        page, api = ctx.new_page(), ctx.request
        page.goto("/")
        assert context_status(page) == {"isSecureContext": True, "crypto_subtle": True}
        route = f"/v1/sessions/{sid}"
        c1 = manual_candidate(api, url, args.bin_dir, c0, 2.10)
        c1_source = verify_git_source(deploy.data, api, c1, c0_source["source_commit_id"])
        frozen = confirm(page, api, slice_job(page, api, c1["id"], 1))
        cad.button(publish_ui(page), "打开来源模型").click()
        cad.focus_model(page, review.C1)
        message, section, moved = review.capture_review(page, api, sid, c1)
        assert result(api.get(route + "/messages")) == [old_message, message]

        c2 = manual_candidate(api, url, args.bin_dir, c1, 2.60)
        c2_source = verify_git_source(deploy.data, api, c2, c1_source["source_commit_id"])
        assert c2["cad_identity"]["geometry_sha256"] != c1["cad_identity"]["geometry_sha256"]
        positions = review.replay_review(page, message, section, c1)
        cad.button(page, "打开切片结果 1").click()
        release = publish(page, "2.0.0", 201)
        assert release["binding"]["source_commit_id"] == c1_source["source_commit_id"]
        assert release["binding"]["selection"] == request_for(frozen, "2.0.0")
        exact = bytes_at(api, f"/v1/slices/{frozen['job']['slice_id']}/artifacts/sliced.3mf")
        assert download(page, publish_ui(page), downloads, release) == exact
        assert sha(exact) == release["binding"]["model_3mf"]["sha256"]
        assert result(api.get(route))["current_preview_id"] == c2["id"]
        assert result(api.get("/v1/releases"))["items"] == [release, old_release]
        assert result(api.get("/v1/print-queue"))["items"] == [queue]
        assert archives(api, queue) == old_archives
        assert bytes_at(api, old_release["download_url"]) == old_archives["sliced.3mf"]
        page.screenshot(path=output / "c1-release.png", animations="disabled")
        ctx.close()
        deploy.stop()

        sqlite_after, git_after = inspect(deploy.data), review.git_files(deploy.data)
        assert sqlite_after[0] == 8 and all(git_after.get(path) == digest for path, digest in git_before.items())
        copytree(deploy.data, restored.data)
        url = restored.start("source-restored")
        assert inspect(restored.data) == sqlite_after and review.git_files(restored.data) == git_after
        ctx = browser.new_context(base_url=url, viewport={"width": 1400, "height": 870}, accept_downloads=True)
        page, api = ctx.new_page(), ctx.request
        queries = []
        page.on("request", lambda query: queries.append(query.url) if query.url.endswith("/cad-review") else None)
        page.goto("/")
        assert result(api.get(route + "/messages")) == [old_message, message]
        assert review.replay_review(page, message, section, c1) == positions
        assert not queries
        page.screenshot(path=output / "restored-review.png", animations="disabled")
        releases = history(page)
        row = releases.locator(f'[data-release-id="{release["id"]}"]')
        row.get_by_text("发布来源与摘要", exact=True).click()
        expect(row.get_by_text(c1_source["source_commit_id"], exact=True)).to_be_visible()
        assert download(page, row, downloads, release) == exact
        assert verify_git_source(restored.data, api, c1, c0_source["source_commit_id"]) == c1_source
        assert verify_git_source(restored.data, api, c2, c1_source["source_commit_id"]) == c2_source
        assert result(api.get("/v1/print-queue"))["items"] == [queue]
        assert archives(api, queue) == old_archives
        assert bytes_at(api, old_release["download_url"]) == old_archives["sliced.3mf"]
        assert inspect(before) == sqlite_before and review.git_files(before) == git_before
        ctx.close()
        return {"schema_before": sqlite_before[0], "schema_after": sqlite_after[0], "old_rows_and_git_preserved": True,
                "browser": browser.version, "cad_agent_mode": "host binary and loopback HTTP",
                "c1_source": c1_source, "c2_source": c2_source, "c2_remains_current": True, "c1_release": release,
                "c1_3mf_sha256": sha(exact), "original_queue_verified": queue["id"], "original_release_verified": old_release["id"],
                "message_id": message["id"], "attachment_count": len(message["attachments"]),
                "original_section_revision": section["revision"], "moved_section_revision": moved["revision"],
                "original_section_sha256": section["brep"]["sha256"], "restored_playback_positions_equal": True,
                "cad_requests_from_replay": len(queries)}
    finally:
        restored.stop()
        deploy.stop()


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
    parser.add_argument("--baseline-api", type=Path, required=True)
    parser.add_argument("--bin-dir", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    for key in ("baseline_api", "bin_dir", "web_dir", "output"):
        setattr(args, key, getattr(args, key).resolve())
    args.output.mkdir(parents=True, exist_ok=True)
    expect.set_options(timeout=20_000)
    with TemporaryDirectory(prefix="marker-unified-data-") as temporary, sync_playwright() as pw:
        workspace = Path(temporary)
        browser = pw.chromium.launch(executable_path="/usr/bin/chromium", args=["--use-angle=swiftshader",
            "--enable-unsafe-swiftshader", "--disable-dev-shm-usage", "--no-proxy-server"])
        try:
            for name, case in (("multipart", multipart_release), ("source-release", source_release)):
                output = args.output / name
                output.mkdir(exist_ok=True)
                try:
                    report = case(pw, browser, workspace, output, args)
                except BaseException:
                    for index, context in enumerate(browser.contexts):
                        if context.pages:
                            context.pages[0].screenshot(path=output / f"failure-{index}.png", timeout=7000)
                    raise
                (output / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
                print(f"{name}: Chromium {browser.version} PASS", flush=True)
        finally:
            browser.close()


if __name__ == "__main__":
    main()

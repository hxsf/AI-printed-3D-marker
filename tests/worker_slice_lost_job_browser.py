"""Hold a synthetic failed job and drop its real 202. No slicer or printer."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event

from playwright.sync_api import expect, sync_playwright

from project_sessions_http import ROOT, api
from worker_claim_recovery import local_page
from worker_slice_recovery_queue_browser import card, pending, stored
from worker_slice_submission_browser import prepare


def fail_one(sock, tmp, release):
    conn, _ = sock.accept()
    with conn:
        conn.settimeout(15)
        conn.sendall(b"H2C1")
        job_id = conn.recv(36, socket.MSG_WAITALL).decode()
        directory = tmp / ("slice-work-" + job_id)
        assert json.loads((directory / "job.json").read_bytes())["slice_id"] == job_id
        assert release.wait(35)
        (directory / "slice.log").write_text("synthetic failed worker, no slicer invoked")
        conn.sendall(bytes([0]))
        return job_id


def check(browser, tmp, bins, web):
    os.environ["MARKER_SLICE_SCRATCH"] = str(tmp)
    d = tmp / "data"
    stop = Event()
    with api(bins, d, "--single-worker", "--web-dir", web, "--cad-python", sys.executable) as (get, url):
        subprocess.run([sys.executable, ROOT / "web/scripts/seed-review.py", "--create-project", "--api", url,
                        "--bin-dir", bins, "--registry", d / "workbench-sessions.json"], check=True)
        sid = get("/v1/projects")["items"][0]["default_session_id"]
        root = "/v1/sessions/" + sid
        old, newer = get(root + "/previews")
        page = local_page(browser, url)
        errors, posts, captured = [], [], {}
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("request", lambda r: posts.append(r) if r.method == "POST" else None)
        send, alert = prepare(page, old)
        expect(page.locator(".slice-conversation")).to_contain_text("暂无切片任务")
        posts.clear()

        def drop(route):
            reply = route.fetch()
            captured.update(status=reply.status, body=reply.json())
            route.abort("connectionreset")

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock, ThreadPoolExecutor(1) as pool:
            sock.bind(str(tmp / "bambu.sock"))
            sock.listen(1)
            sock.settimeout(15)
            failed = pool.submit(fail_one, sock, tmp, stop)
            try:
                page.route("**/v1/model-approvals/*/slices", drop, times=1)
                send.click()
                expect(alert).to_be_visible()
                assert captured["status"] == 202
                receipt = captured["body"]
                job = receipt["job"]
                assert job["approval"]["preview_id"] == old["id"] != newer["id"]
                assert get(root + "/slice-jobs")["items"][0]["state"] == "running"
                # The original tab must also refresh via GET, with no claim of acceptance.
                expect(alert).to_contain_text("未收到可核对的切片回执")
                expect(card(page, job)).to_contain_text("运行中")
                other = local_page(browser, url)
                other.on("request", lambda r: errors.append((r.method, r.url)) if r.method != "GET" else None)
                other.goto("/?session=" + sid)
                expect(card(other, job)).to_contain_text("运行中")
                assert not pending(other) and not stored(other)
                assert pending(page) == [receipt["submission_id"]] and not stored(page)
                assert len(posts) == 2 and posts[0].url.endswith("/approve") and posts[1].url.endswith("/slices")
            finally:
                stop.set()
            assert failed.result(timeout=5) == job["slice_id"]
        expect(card(page, job)).to_contain_text("失败", timeout=12_000)
        expect(card(other, job)).to_contain_text("失败", timeout=12_000)
        other.close()
        assert len(posts) == 2 and not errors
        with page.expect_response(posts[1].url) as result:
            send.click()
        assert result.value.status == 202 and result.value.json() == receipt
        assert len(posts) == 4 and posts[3].post_data_json == posts[1].post_data_json
        expect(alert).to_be_hidden()
        expect(card(page, job)).to_contain_text("失败")
        assert not pending(page)
        page.wait_for_function("() => JSON.parse(localStorage.getItem('marker-workbench/slice-jobs-v1') || '[]').length === 1")
        assert stored(page) == [[job["slice_id"], old["id"]]]
        assert len(get(root + "/slice-jobs")["items"]) == 1 and get(root + "/slices")["items"] == []
        assert not errors
        with closing(sqlite3.connect((d / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            for table in ("slice_confirmations", "print_queue", "local_releases"):
                assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        print("PASS both lists read running and failed, same receipt on explicit retry, no automatic submit")
        page.close()


if __name__ == "__main__":
    with TemporaryDirectory() as work, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which("chromium"), args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--disable-background-networking", "--disable-sync"])
        try:
            check(browser, Path(work), *(Path(arg).resolve() for arg in sys.argv[1:]))
        finally:
            browser.close()

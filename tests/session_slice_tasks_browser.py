"""Run python3 -B tests/session_slice_tasks_browser.py target/debug web/dist.

Use public synthetic A/B snapshots, a disposable API and clean Chromium
contexts. Seed only task metadata. A ready row deliberately lacks a receipt
so the directory cannot accidentally grant confirmation or queue access.
"""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from project_sessions_http import ROOT, api, submit


@contextmanager
def reader(browser, url, db):
    # Commits by another connection change data_version, even a write which
    # preserves row counts. Fixture transitions below use this connection.
    before = db.execute("PRAGMA data_version").fetchone()
    context = browser.new_context(base_url=url, viewport={"width": 1600, "height": 1000})
    assert context.storage_state() == {"cookies": [], "origins": []}
    problems, replies = [], []

    def guard(route):
        request = route.request
        if request.method == "GET" and request.url.startswith(url + "/"):
            return route.continue_()
        problems.append((request.method, request.url))
        route.abort()

    try:
        context.route("**/*", guard)
        page = context.new_page()
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.on("response", lambda r: replies.append(r.headers.get("cache-control"))
                if "/slice-jobs" in r.url else None)
        yield page
        assert replies and set(replies) == {"no-store"}, replies
        assert not problems, problems
        assert db.execute("PRAGMA data_version").fetchone() == before
    finally:
        context.close()


def check(browser, binaries, web, data):
    options = ("--single-worker", "--web-dir", web, "--cad-python", sys.executable)
    with api(binaries, data, *options) as (get, url):
        subprocess.run([sys.executable, str(ROOT / "web/scripts/seed-review.py"),
                        "--api", url, "--bin-dir", str(binaries), "--create-project",
                        "--registry", str(data / "workbench-sessions.json")], check=True)
        [project] = get("/v1/projects")["items"]
        pid, sid = project["project_id"], project["default_session_id"]
        empty = get(f"/v1/projects/{pid}/sessions", submit(name="空白对照"), 201)["session_id"]
        other = get("/v1/projects", submit(start={"kind": "blank"}), 201)
        root = f"/v1/sessions/{sid}"
        directory = root + "/slice-jobs"
        path = f"/?project={pid}&session={sid}"
        old, new = get(root + "/previews")
        approvals = [get(f"/v1/previews/{p['id']}/approve", {"manifest_sha256": p["snapshot"]["manifest_sha256"]})
                     for p in (old, new)]
        plan = json.dumps({"plates": [{"center_mm": [100, 110]}], "enable_support": False})
        ready, running, interrupted = (str(uuid4()) for _ in range(3))
        with closing(sqlite3.connect(data / "state.sqlite3", isolation_level=None)) as db:
            db.execute("INSERT INTO slice_jobs(id,approval_id,plan,state,receipt_sha256)"
                       " VALUES(?,?,?,'ready','missing')", (ready, approvals[0]["id"], plan))
            db.execute("INSERT INTO slice_jobs(id,approval_id,plan) VALUES(?,?,?)", (running, approvals[1]["id"], plan))
            with reader(browser, url, db) as page:
                assert get(f"/v1/sessions/{empty}/slice-jobs") == {"items": [], "next_after": None}
                for wrong in (empty, other["default_session_id"], str(uuid4())):
                    get(f"/v1/sessions/{wrong}/slice-jobs/{running}", status=404)
                for suffix in ("", "/" + ready):
                    get(directory + suffix + "?project_id=" + other["project_id"], status=404)
                for invalid, status in (("limit=0", 422), ("limit=1001", 422), ("after=abc", 422), ("other=1", 400)):
                    get(directory + "?" + invalid, status=status)
                first = get(directory + "?limit=1")
                second = get(directory + "?limit=1&after=" + first["next_after"])
                assert second["next_after"] is None
                items = first["items"] + second["items"]
                assert [row["slice_id"] for row in items] == sorted([ready, running])
                for row in items:
                    assert row == get(directory + "/" + row["slice_id"] + "?project_id=" + pid)
                    p = old if row["slice_id"] == ready else new
                    assert row == dict(project_id=pid, session_id=sid, slice_id=row["slice_id"],
                                       preview_id=p["id"], input_revision=p["input_revision"],
                                       state="ready" if p is old else "running", failure_code=None)
                assert get(root + "/slices")["items"] == [dict(slice_id=ready, session_id=sid, preview_id=old["id"])]
                held = []
                poll = f"{url}{directory}/{running}*"
                page.route(poll, lambda route: held.append(route), times=1)
                with page.expect_request(poll):
                    page.goto(path)
                cards = page.locator(".slice-conversation button.preview-card")
                active = page.locator(f'button[data-slice-id="{running}"]')
                expect(cards).to_have_count(2)
                expect(active).to_contain_text("运行中")
                expect(active).to_have_attribute("data-preview-id", new["id"])
                page.locator(f'button[data-session="{empty}"]').click()
                expect(page.locator(".slice-conversation")).to_contain_text("暂无切片任务")
                late, = held
                assert late.request.method == "GET"
                late.fulfill(response=late.fetch())
                expect(cards).to_have_count(0)
                page.locator(f'button[data-session="{sid}"]').click()
                expect(active).to_contain_text("运行中")
                db.execute("UPDATE slice_jobs SET state='failed',failure='slice_worker_failed' WHERE id=?", (running,))
                expect(active).to_contain_text("失败")
                page.reload()
                expect(active).to_contain_text("失败")
                active.click()
                panel = page.get_by_role("region", name="切片结果", exact=True)
                expect(panel).to_contain_text("slice_worker_failed")
                history = page.locator(f'button[data-slice-id="{ready}"]')
                expect(history).to_have_attribute("data-preview-id", old["id"])
                expect(history).to_contain_text("已完成")
                history.click()
                expect(page.get_by_text("无法读取切片归档", exact=True)).to_be_visible()
                for label in ("确认此切片结果", "加入本机待打印队列"):
                    expect(panel.get_by_text(label)).to_have_count(0)

                # Simulate one job completing between the task and archive scans.
                settling = str(uuid4())
                db.execute("INSERT INTO slice_jobs(id,approval_id,plan) VALUES(?,?,?)", (settling, approvals[0]["id"], plan))

                def settle(route):
                    assert route.request.method == "GET"
                    db.execute("UPDATE slice_jobs SET state='ready',receipt_sha256='missing' WHERE id=?", (settling,))
                    route.continue_()

                page.route(f"{url}{root}/slices?*", settle, times=1)
                page.get_by_role("button", name="刷新切片任务").click()
                expect(page.locator(f'button[data-slice-id="{settling}"]')).to_contain_text("已完成")
                expect(cards).to_have_count(3)
                assert page.evaluate("localStorage.getItem('marker-workbench/slice-jobs-v1')") == "[]"
            db.execute("INSERT INTO slice_jobs(id,approval_id,plan) VALUES(?,?,?)", (interrupted, approvals[0]["id"], plan))

    # Only writer startup (before the read checks) may interrupt a running job.
    os.environ["MARKER_SLICE_SCRATCH"] = str(data.parent)
    with api(binaries, data, *options) as (get, url), closing(sqlite3.connect(data / "state.sqlite3")) as db:
        with reader(browser, url, db) as page:
            assert get(directory + "/" + interrupted)["failure_code"] == "slice_interrupted"
            page.goto("/?session=" + sid)
            expect(page.locator(".slice-conversation button.preview-card")).to_have_count(4)
            expect(page.locator(f'button[data-slice-id="{interrupted}"]')).to_contain_text("已中断")
            expect(page.locator(f'button[data-slice-id="{running}"]')).to_contain_text("失败")
            page.get_by_role("button", name="刷新切片任务").click()
            expect(page.locator(".slice-conversation button.preview-card")).to_have_count(4)
    print("PASS scoped GETs, pagination, switch, failure, missing receipt, restart and clean browser", sid)


if __name__ == "__main__":
    for key in ("OPENAI_API_KEY", "MARKER_PROVIDER_ACCESS_FILE", "MARKER_SLICE_SCRATCH"):
        os.environ.pop(key, None)
    binaries, web = (Path(arg).resolve() for arg in sys.argv[1:])
    with TemporaryDirectory() as tmp, sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which("chromium"), args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        try:
            check(browser, binaries, web, Path(tmp) / "data")
        finally:
            browser.close()

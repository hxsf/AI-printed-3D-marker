"""Restore only the API volume, then reattach its original Worker and run CAD.

python3 -B tests/worker_claim_health_browser.py target/debug web/dist /usr/bin/chromium
"""
import json
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from fixtures.initial_project_decision import COMPLETE
from message_source_dialogue_browser import composer_send
from project_sessions_http import ROOT, api, submit
from worker_claim_recovery import CLAIM, events, jobs, local_page, lose_exchange, wait, worker
from worker_h2c_browser import button, click_post
from worker_model_job_http import blank
from worker_project_writes import initial
from worker_provider_followup import check_cad
from worker_provider_parameter import settled

UNKNOWN = "Worker 状态未知"
REFUSED = "领取请求多次被拒（身份不匹配）"
MISMATCH = "worker_owner_mismatch"
REASON = "recent_worker_claim_rejection"
TTL = REASON + "_ttl_ms"
QUEUED = dict(phase="queued", can_stop=True)


def owner(folder):
    with sqlite3.connect((folder / "data/state.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
        return db.execute("SELECT worker_id FROM remote_worker_owner WHERE id=1").fetchone()


def check(browser, bins, web, tmp):
    options = ("--single-worker", "--web-dir", web, "--cad-python", sys.executable,
               "--worker-initial-project-decision", ROOT / "tests/fixtures/initial_project_decision.py")
    original, live, empty = tmp / "backup", tmp / "restored", tmp / "unpaired"
    empty.mkdir()
    with api(bins, original / "data", *options) as (get, url):
        sid, members = blank(get)
        sibling = get(members, submit(), 201)["session_id"]
        root = "/v1/sessions/" + sid
        with worker(bins, original, url) as proc:
            wait(proc, lambda: owner(original))
            assert not jobs(original) and "worker_job" not in get(root) and REASON not in get(root)
        assert not any(e["event"] == "worker_blocked" for e in events(original))
    shutil.copytree(original / "data", live / "data")
    with api(bins, live / "data", *options) as (get, url):
        page = local_page(browser, url)
        writes, errors, attempt_reads = [], [], []

        def record(request):
            path = urlsplit(request.url).path
            if request.method != "GET":
                writes.append(path)
            elif path.startswith("/v1/attempts/"):
                attempt_reads.append(path)

        page.on("request", record)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto("/?session=" + sid)
        cards = page.get_by_role("article", name="已发送消息").filter(has_text=COMPLETE)
        status = cards.last.get_by_role("status")

        def send():
            composer_send(page, sid, COMPLETE)
            expect(button(cards.last, "取消排队")).to_be_enabled(timeout=12_000)
            assert writes == [root + "/messages"]
            writes.clear()
            return get(root)["current_attempt_id"]

        def check_refusal(aid):
            expect(status).to_contain_text(REFUSED, timeout=12_000)
            expect(status).to_contain_text("请查 Worker 日志，核对数据卷是否配套")
            expect(button(cards.last, "取消排队")).to_be_in_viewport()
            assert get("/health") == {"status": "ok"}
            assert get(members)["active_session_id"] == sid
            assert get("/v1/sessions/" + sibling + "/messages", initial(), 409)["error"]["code"] == "project_busy"
            idle = get("/v1/sessions/" + sibling)
            assert "worker_job" not in idle and REASON not in idle and TTL not in idle
            observed, attempt = get(root), get("/v1/attempts/" + aid)
            assert observed["worker_job"] == attempt["worker_job"] == QUEUED
            assert observed[REASON] == MISMATCH and REASON not in attempt and TTL not in attempt
            assert 0 < observed[TTL] <= 5000 and observed[TTL] % 250 == 0
            assert owner(original) == owner(live)
            private = [owner(original)[0], events(empty)[0]["worker_id"], str(tmp),
                       "worker_id", "journal_id", "workspace_path"]
            visible = json.dumps(observed) + page.content()
            assert not any(item in visible for item in private)
            assert not writes and not errors and not get(root + "/previews")
            assert not any(e["event"] == "cad_started" for e in events(empty))

        with worker(bins, empty, url) as proc:
            wait(proc, lambda: any(e.get("code") == MISMATCH for e in events(empty)))
            assert [e["event"] for e in events(empty)][:2] == ["worker_ready", "worker_blocked"]
            assert "worker_job" not in get(root) and REASON not in get(root) and not jobs(live)
            expect(page.get_by_text("暂无对话记录", exact=True)).to_be_visible()
            first = send()
            frozen = get(root + "/events")
            check_refusal(first)
            assert get(root + "/events") == frozen and jobs(live) == [(first, "queued")]
            page.reload()
            check_refusal(first)
            # A failed poll must not present a cached refusal as current evidence.
            page.route("**" + root, lambda route: route.abort())
            expect(status).to_contain_text(UNKNOWN)
            expect(status).not_to_contain_text(REFUSED)
            page.unroute("**" + root)
            check_refusal(first)
        stop = f"{root}/attempts/{first}/stop"
        click_post(page, cards.last, "取消排队", stop)
        expect(cards.first).to_contain_text("已取消排队")
        expect(cards.first).not_to_contain_text(REFUSED)
        assert get(members)["active_session_id"] is None and writes == [stop]
        writes.clear()
        print("PASS idle, API-only restore, no diagnostic POST, read failure, explicit withdrawal")

        second = send()
        assert second != first
        path = "/v1/worker/jobs/" + second
        other = dict(worker_id=str(uuid4()))
        # Neither a self-report nor a failed read/confirmation supplies claim evidence.
        assert get(CLAIM, dict(other, code=MISMATCH), 422)["error"]["code"] == "bad_input"
        assert get(CLAIM, other, 409)["error"]["code"] == MISMATCH
        expect(status).to_contain_text(UNKNOWN)
        page.wait_for_timeout(1200)
        assert get(path + "?worker_id=" + other["worker_id"], status=409)["error"]["code"] == MISMATCH
        wrong = dict(other, input_revision=2, journal_id=str(uuid4()))
        assert get(path + "/confirm", wrong, 409)["error"]["code"] == MISMATCH
        assert get(root)["worker_job"] == get("/v1/attempts/" + second)["worker_job"] == QUEUED
        assert REASON not in get(root) and TTL not in get(root)
        expect(status).to_contain_text("排队中，等待领取")
        expect(status).not_to_contain_text(REFUSED)
        attempt_reads.clear()
        # Hold a *real* successful GET past expiry. Hold the next poll too so
        # a newer response cannot mask the stale reply even for a single poll.
        held = []

        def wait_for_poll(number):
            end = monotonic() + 8
            while len(held) < number and monotonic() < end:
                page.wait_for_timeout(25)
            assert len(held) == number
            return held[-1]

        with worker(bins, empty, url):
            check_refusal(second)
            page.route(url + root, lambda route: held.append(route), times=2)
            delayed = wait_for_poll(1)
            reply = delayed.fetch(max_redirects=0)
            assert reply.ok and reply.json()[REASON] == MISMATCH
        stopped = monotonic()
        expect(status).to_contain_text(UNKNOWN, timeout=12_000)
        while monotonic() - stopped < 5.1:
            page.wait_for_timeout(100)
        assert get(root)["worker_job"] == QUEUED and REASON not in get(root) and TTL not in get(root)
        delayed.fulfill(response=reply)
        following = wait_for_poll(2)
        expect(status).to_contain_text(UNKNOWN)
        expect(status).not_to_contain_text(REFUSED)
        following.continue_()
        with worker(bins, empty, url):
            check_refusal(second)
        assert not attempt_reads  # Hint-only changes use the existing session poll.
        print("PASS new attempt, single refusal, invalid diagnostics, stalled and late GET, expiry and renewal")

        # Lose the first successful reply to inspect the reservation before CAD starts.
        shutil.copytree(original / "worker", live / "worker")
        reserved = lose_exchange(bins, live, url, CLAIM)
        assert reserved["response"]["job"]["id"] == second
        expect(status).to_have_text("已预约，等待确认")
        assert get(root)["worker_job"] == dict(phase="reserved", can_stop=False)
        assert REASON not in get(root)
        denied = get(f"{root}/attempts/{second}/stop", dict(input_revision=2), 409)
        assert denied["error"]["code"] == "worker_job_not_queued"
        assert get(members)["active_session_id"] == sid and not writes
        with worker(bins, live, url) as proc:
            settled(proc, live, second)
        expect(status).to_have_text("建模完成", timeout=12_000)
        expect(page.get_by_text(REFUSED)).to_have_count(0)
        assert REASON not in get(root) and get(members)["active_session_id"] is None
        assert owner(original) == owner(live)
        assert [e["attempt_id"] for e in events(live) if e["event"] == "cad_started"] == [second]
        assert not writes and not errors
        check_cad(page, get, live, root, second)
        page.close()
        print("PASS original Worker restored, refusal cleared on reservation, one CAD and settlement")


if __name__ == "__main__":
    binaries, web_dir, executable = [Path(arg).resolve() for arg in sys.argv[1:]]
    with TemporaryDirectory(prefix="worker-health-") as folder, sync_playwright() as play:
        chromium = play.chromium.launch(executable_path=executable, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--no-proxy-server", "--disable-background-networking"])
        try:
            check(chromium, binaries, web_dir, Path(folder))
        finally:
            chromium.close()

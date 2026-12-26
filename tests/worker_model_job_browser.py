"""Cancel ordinary queued modeling from the production conversation, then run the real Worker.

After building the binaries and production Web:
python3 -B tests/worker_model_job_browser.py target/debug web/dist
"""
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from fixtures.initial_project_decision import COMPLETE
from message_source_dialogue_browser import assert_dispatch, composer_send
from project_sessions_http import ROOT, api as local_api, snapshots
from worker_claim_recovery import CLAIM, disconnect, events, jobs, local_page, lose_exchange, wait, worker
from worker_h2c_browser import button, click_post
from worker_provider_followup import check_cad, project
from worker_provider_recovery import api, provider

FIRST = "做一个 40×40×4 mm 方垫片，孔径 8 mm"
CANCELLED = "已取消排队，未启动建模。"


def offline(browser, bins, web, tmp):
    # The offline decision executable can accept a plain message without
    # source_dispatch. Two identical messages must keep distinct job controls.
    options = ("--single-worker", "--web-dir", web, "--cad-python", sys.executable,
               "--worker-initial-project-decision", ROOT / "tests/fixtures/initial_project_decision.py")
    with local_api(bins, tmp / "data", *options) as (get, url):
        page = local_page(browser, url)
        page.goto("/")
        sid, members = project(page)
        root = "/v1/sessions/" + sid
        cards = page.get_by_role("article", name="已发送消息").filter(has_text=COMPLETE)
        composer_send(page, sid, COMPLETE)
        first = get(root)["current_attempt_id"]
        expect(button(cards.first, "取消排队")).to_be_in_viewport(timeout=10_000)
        stop = f"{root}/attempts/{first}/stop"
        receipt = click_post(page, cards.first, "取消排队", stop).json()
        expect(cards.first.locator(".conversation-reply")).to_have_text(CANCELLED)
        assert get(members)["active_session_id"] is None
        page.set_viewport_size({"width": 1350, "height": 480})
        composer_send(page, sid, COMPLETE)
        second = get(root)["current_attempt_id"]
        assert second != first and get(stop, {"input_revision": 1}) == receipt
        expect(button(cards.last, "取消排队")).to_be_in_viewport(ratio=0.98, timeout=10_000)
        page.reload()
        expect(cards).to_have_count(2)
        expect(button(cards.first, "取消排队")).to_have_count(0)
        expect(button(cards.last, "取消排队")).to_be_enabled(timeout=10_000)
        with worker(bins, tmp, url) as proc:
            wait(proc, lambda: (tmp / "worker/journals" / (second + ".json")).is_file(), 90)
        expect(cards.last.get_by_role("status")).to_have_text("建模完成", timeout=10_000)
        expect(cards.first.locator(".conversation-reply")).to_have_text(CANCELLED)
        assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == [second]
        assert get(root + "/previews")[0]["attempt_id"] == second
        page.close()
        print("PASS offline decision, identical messages, original card binding and one successor launch")


def unlock(page, tmp):
    button(page, "模型设置").click()
    dialog = page.get_by_role("dialog", name="模型设置")
    dialog.get_by_label("工作台访问口令").fill((tmp / "fixture-access").read_text())
    click_post(page, dialog, "解锁", "/v1/provider")
    button(dialog, "关闭").click()


def send(page, sid, text):
    body, msg = composer_send(page, sid, text)
    assert msg["source_dispatch"]["status"] == "accepted"
    card = page.get_by_role("article", name="已发送消息").filter(has_text=text)
    expect(card.get_by_role("status")).to_contain_text("排队中，等待领取", timeout=12_000)
    expect(button(card, "取消排队")).to_be_enabled()
    return card, msg["source_dispatch"]["attempt_id"], body, msg


def check(browser, bins, web, tmp, endpoint, calls):
    active = tmp / "worker/active.json"
    with api(bins, web, tmp, endpoint) as (_, get, url):
        first, other = [local_page(browser, url) for _ in range(2)]
        for page in (first, other):
            page.goto("/")
        sid, members = project(first)
        root = "/v1/sessions/" + sid
        unlock(first, tmp)
        card, aid, body, msg = send(first, sid, FIRST)
        stop = f"{root}/attempts/{aid}/stop"
        assert jobs(tmp) == [(aid, "queued")] and get(members)["active_session_id"] == sid
        draft = first.get_by_role("textbox", name="对话草稿")
        draft.fill("保留的草稿")
        response = click_post(first, card, "取消排队", stop)
        saved = response.json()
        assert response.request.post_data_json == {"input_revision": 1}
        assert saved["attempt_id"] == aid and saved["status"] == "cancelled"
        expect(card.locator(".conversation-reply")).to_have_text(CANCELLED)
        expect(card).not_to_contain_text("失败")
        expect(button(card, "取消排队")).to_have_count(0)
        expect(draft).to_have_value("保留的草稿")
        assert get(root + "/messages", body) == msg and get(root + "/previews") == []
        assert get(members)["active_session_id"] is None and calls == [FIRST]
        print("PASS offline Worker, explicit browser cancellation, draft preserved, project released")

        # A different project wins /claim while a stale browser click is in flight.
        second, parallel = project(other)
        unlock(other, tmp)
        btext = "项目乙 · " + FIRST
        bcard, b, _, _ = send(other, second, btext)
        bstop = f"/v1/sessions/{second}/attempts/{b}/stop"

        def reserve_first(route):
            record = lose_exchange(bins, tmp, url, CLAIM)
            assert record["response"]["job"]["id"] == b
            route.continue_()

        other.route("**" + bstop, reserve_first, times=1)
        response = click_post(other, bcard, "取消排队", bstop, 409)
        assert response.json()["error"]["code"] == "worker_job_not_queued"
        expect(bcard.get_by_role("status")).to_have_text("已预约，等待确认")
        expect(button(bcard, "取消排队")).to_have_count(0)
        assert get(parallel)["active_session_id"] == second
        retry = "重新建模 · " + FIRST
        later, next_id, _, _ = send(first, sid, retry)
        assert get(stop, {"input_revision": 1}) == saved
        expect(button(later, "取消排队")).to_be_enabled()
        assert get(root)["current_attempt_id"] == next_id and get(root)["input_revision"] == 2
        assert calls == [FIRST, btext, retry]

        path = f"/v1/worker/jobs/{b}"
        lose_exchange(bins, tmp, url, path + "/confirm")
        expect(bcard.get_by_role("status")).to_have_text("已授权，等待建模进展")
        assert get(bstop, {"input_revision": 1}, 409)["error"]["code"] == "worker_job_not_queued"
        assert not any(row["event"] == "cad_started" for row in events(tmp))
        print("PASS stale click lost to real /claim, reservation and authorization visible before launch")

        with disconnect(url, path + "/complete", active, before=True) as (proxy, dropped, _), \
                worker(bins, tmp, proxy) as proc:
            expect(bcard.get_by_role("status")).to_have_text("正在建模", timeout=30_000)
            assert get(bstop, {"input_revision": 1}, 409)["error"]["code"] == "worker_job_not_queued"
            expect(button(bcard, "取消排队")).to_have_count(0)
            expect(bcard.get_by_role("status")).to_have_text("等待 Worker 确认结束", timeout=60_000)
            wait(proc, dropped.is_set)
        assert get(parallel)["active_session_id"] == second and get(members)["active_session_id"] == sid
        assert get(bstop, {"input_revision": 1}, 409)["error"]["code"] == "stale_attempt"
        assert jobs(tmp) == [(aid, "settled"), (b, "claimed"), (next_id, "queued")]
        assert get(root + "/previews") == []
        first.close()
        other.close()

    with api(bins, web, tmp, endpoint) as (_, get, url):
        assert get(stop, {"input_revision": 1}) == saved
        assert get(parallel)["active_session_id"] == second
        assert get(root)["worker_job"] == dict(phase="queued", can_stop=True)
        page = local_page(browser, url)
        page.goto("/?session=" + sid)
        expect(page.locator(".conversation-reply")).to_have_text(CANCELLED)
        expect(button(page, "取消排队")).to_have_count(1)
        with worker(bins, tmp, url) as proc:
            wait(proc, lambda: (tmp / "worker/journals" / (next_id + ".json")).is_file(), 90)
        assert get(parallel)["active_session_id"] is None and get(members)["active_session_id"] is None
        assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == [b, next_id]
        assert not (tmp / "worker/attempts" / aid).exists()
        assert not (tmp / "worker/journals" / (aid + ".json")).exists()
        expect(page.get_by_text("建模完成", exact=True)).to_be_visible(timeout=10_000)
        expect(button(page, "取消排队")).to_have_count(0)
        check_cad(page, get, tmp, root, next_id)
        assert len(snapshots(get, second)) == 1
        print("PASS API + Worker restart, settlement retained, FIFO, cancelled work never spawned")

        # A response lost after commit must converge via GET without automatic POST.
        unlock(page, tmp)
        frozen = snapshots(get, sid)
        version = frozen[0][0]
        edit, edit_id, _, reply = send(page, sid, "把孔径改为 8.8 mm")
        assert assert_dispatch(reply, version) == edit_id
        edit_stop = f"{root}/attempts/{edit_id}/stop"
        requests = []

        def drop_reply(route):
            requests.append(route.request.post_data_json)
            assert route.fetch().status == 200
            route.abort("failed")

        page.route("**" + edit_stop, drop_reply)
        button(edit, "取消排队").click()
        expect(edit.locator(".conversation-reply")).to_have_text(CANCELLED, timeout=12_000)
        expect(edit).not_to_contain_text("失败")
        page.reload()
        expect(edit.locator(".conversation-reply")).to_have_text(CANCELLED)
        assert requests == [{"input_revision": 3}]
        assert get(root)["current_preview_id"] == version["id"] and snapshots(get, sid) == frozen
        assert get(members)["active_session_id"] is None and calls == [FIRST, btext, retry]
        assert json.loads((tmp / "worker/journals" / (next_id + ".json")).read_bytes())["child_group_exited"]
        page.close()
        print("PASS lost stop response, one POST, cancelled edit preserved the source and all archived bytes")


if __name__ == "__main__":
    binaries, web_dir = [Path(arg).resolve() for arg in sys.argv[1:]]
    with TemporaryDirectory(prefix="model-job-browser-") as folder, sync_playwright() as play:
        chromium = play.chromium.launch(executable_path=shutil.which("chromium"), args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--no-proxy-server", "--disable-background-networking"])
        with TemporaryDirectory(prefix="model-job-offline-") as local:
            offline(chromium, binaries, web_dir, Path(local))
        with provider(Path(folder)) as (base, recorded, _, _):
            check(chromium, binaries, web_dir, Path(folder), base, recorded)
        chromium.close()

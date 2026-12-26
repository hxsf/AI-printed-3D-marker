"""Two real tabs submit the same historical dimension with different delivery outcomes.

python3 -B tests/worker_parameter_tabs_browser.py target/debug web/dist /usr/bin/chromium
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID

from playwright.sync_api import expect, sync_playwright

from first_project_parameters_browser import cad, open_history
from message_source_dialogue_browser import download_archive
from project_sessions_http import snapshots
from single_host_deployment import record_web_crypto, secure_model
from worker_claim_recovery import events, jobs, worker
from worker_h2c_browser import button, click_post
from worker_provider_followup import A, loopback
from worker_provider_parameter import fixture, settled, verify
from worker_provider_recovery import api
from worker_saved_thickness_browser import seed


def hold(page, path, action):
    held = []
    page.route("**" + path, lambda route: held.append(route), times=1)
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith(path)):
        action()
    end = monotonic() + 5
    while not held and monotonic() < end:
        page.wait_for_timeout(10)
    route, = held
    return route


def check(browser, bins, tmp, get, url, endpoint, calls):
    sid, members = seed(browser, bins, tmp, get, url, endpoint)
    root = "/v1/sessions/" + sid
    path = root + "/parameter-edits"
    frozen = snapshots(get, sid)
    (old, _), (latest, _) = frozen
    assert old["parameters"]["hole_diameter_mm"] == 8 and latest["parameters"]["hole_diameter_mm"] == 8.8
    context = browser.new_context(base_url=url, viewport=dict(width=1550, height=1000))
    context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
    record_web_crypto(context)
    writes, errors = [], []

    def fresh(another):
        page = context.new_page()
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("request", lambda r: writes.append(urlsplit(r.url).path) if r.method == "POST" else None)
        page.goto("/?session=" + sid)
        open_history(page, old)
        panel = page.get_by_role("region", name="参数", exact=True)
        if not panel.count():
            cad.choose(page, "添加控件", "参数")
        button(panel, "从修订 1 另开草稿" if another else "打开参数草稿").click()
        field = panel.get_by_role("textbox", name="thickness_mm")
        expect(field).to_have_value("4")
        return page, panel, field, panel.locator(".parameter-panel").get_attribute("data-draft-id")

    a, left, first, one = fresh(False)
    b, right, second, two = fresh(True)
    assert one and two and one != two
    original = download_archive(a, old)
    writes.clear()

    def saved(key):
        return a.evaluate("k => JSON.parse(localStorage.getItem('marker-workbench/parameter-' + k + '-v1'))", key)

    def owners(aid):
        drafts = saved("drafts")
        assert set(drafts) == {one, two}, drafts
        return [k for k, row in drafts.items() if row.get("build", {}).get("id") == aid]

    def reopen(page, panel, draft, field, value):
        page.reload()
        page.locator(f'[role="tab"][aria-controls="viewer-{draft}"]').click()
        expect(panel.locator(".parameter-panel")).to_have_attribute("data-draft-id", draft)
        expect(field).to_have_value(value)

    lost = hold(a, path, lambda: first.fill("5.62"))
    with b.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(path)) as posted:
        second.fill("5.62")
    response = posted.value
    assert response.status == 201, response.text()
    left_body, right_body = lost.request.post_data_json, response.request.post_data_json
    left_id, right_id = left_body["submission_id"], right_body["submission_id"]
    assert UUID(left_id) != UUID(right_id) and dict(left_body, submission_id=right_id) == right_body
    accepted = response.json()
    aid = accepted["id"]
    assert accepted["submission_id"] == right_id == get("/v1/attempts/" + aid)["submission_id"]
    expect(right.get_by_role("status")).to_contain_text("已接收")
    lost.abort()
    expect(left.get_by_role("alert")).to_contain_text("当前任务与草稿回执不符", timeout=10_000)
    expect(left.get_by_role("status")).to_have_count(0)
    expect(button(b, "取消排队")).to_be_enabled(timeout=10_000)
    expect(a.get_by_text("排队中，等待领取", exact=True)).to_be_visible(timeout=10_000)
    expect(button(a, "取消排队")).to_have_count(0)
    expect(button(a, "恢复排队控制")).to_have_count(0)
    assert owners(aid) == [two] and saved("rejected")[one]["text"] == "5.62"
    assert jobs(tmp)[2:] == [(aid, "queued")] and get(members)["active_session_id"] == sid
    assert get(path, right_body) == accepted
    print("PASS", left_id, "never delivered,", right_id, "owns", aid, "only in draft", two)

    reopen(a, left, one, first, "5.62")
    expect(button(a, "取消排队")).to_have_count(0)
    expect(button(a, "恢复排队控制")).to_have_count(0)
    button(left, "重试重建").click()
    expect(left.get_by_role("alert")).to_contain_text("此会话正在处理另一项工作")
    assert writes == [path, path] and owners(aid) == [two]
    # A now has a stale, read-only copy of B's queued edit. Its poll after
    # cancellation cannot erase the newer input typed in B.
    second.fill("31")
    expect(second).to_have_attribute("aria-invalid", "true")
    stop = f"{root}/attempts/{aid}/stop"
    assert click_post(b, b, "取消排队", stop).json()["status"] == "cancelled"
    expect(a.get_by_text("已取消排队，未启动建模。", exact=True)).to_be_visible(timeout=10_000)
    expect(button(b, "取消排队")).to_have_count(0)
    assert not owners(aid) and snapshots(get, sid) == frozen
    assert saved("rejected")[two]["text"] == "31" and saved("rejected")[one]["text"] == "5.62"
    assert not (tmp / "worker/attempts" / aid).exists()
    reopen(b, right, two, second, "31")
    expect(second).to_have_attribute("aria-invalid", "true")
    print("PASS no borrowed stop or correction after reload, cancellation preserves both newer inputs")

    sent = hold(b, path, lambda: second.fill("5.62"))
    received = sent.fetch()
    assert received.status == 201
    job = received.json()
    assert job["submission_id"] not in (left_id, right_id)
    # Navigate away with the POST still intercepted. The restored page has
    # only the pending UUID and must recover from GET, with no repeat POST.
    assert not owners(job["id"])
    assert saved("rejected")[two]["pending"]["submissionId"] == job["submission_id"]
    reopen(b, right, two, second, "5.62")
    sent.abort()  # Release the old document's intercepted route in Playwright.
    expect(right.get_by_role("status")).to_contain_text("已接收", timeout=10_000)
    assert owners(job["id"]) == [two]
    expect(button(b, "取消排队")).to_be_enabled(timeout=10_000)
    expect(button(a, "取消排队")).to_have_count(0)
    assert get(path, right_body) == accepted and get(root)["current_attempt_id"] == job["id"]
    with worker(bins, tmp, url) as proc:
        settled(proc, tmp, job["id"])
    child = get(root + "/previews")[-1]
    assert child["attempt_id"] == job["id"]
    expect(right.locator(".parameter-panel")).to_have_attribute("data-parameter-preview", child["id"], timeout=25_000)
    glb = next(x for x in child["snapshot"]["artifacts"] if x["name"] == "model.glb")
    secure_model(b, cad.focused(b), child["id"], glb["sha256"])
    verify(tmp, get, b, old, original[1], child, 5.62)
    assert get(path, sent.request.post_data_json) == job
    assert get(members)["active_session_id"] is None and download_archive(a, old) == original
    expect(left.locator(".parameter-panel")).to_have_attribute("data-parameter-preview", old["id"])
    expect(first).to_have_value("5.62")
    expect(button(left, "重试重建")).to_be_enabled()
    assert saved("drafts")[two]["previewId"] == child["id"] and saved("drafts")[one]["previewId"] == old["id"]
    assert writes == [path, path, stop, path] and len(calls) == 1
    assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == [
        old["attempt_id"], latest["attempt_id"], job["id"]]
    print("PASS lost accepted reply recovered after reload, only B advances to", child["id"], "from", old["id"])

    # With no receipt or competing attempt, explicitly retry exactly the
    # undelivered request. Reload and normal polling must not send it.
    missing = hold(a, path, button(left, "重试重建").click)
    missing.abort()
    expect(button(left, "重试重建")).to_be_enabled()
    reopen(a, left, one, first, "5.62")
    assert writes == [path, path, stop, path, path]
    replay = click_post(a, left, "重试重建", path, 201)
    assert replay.request.post_data_json == missing.request.post_data_json
    final = replay.json()["id"]
    assert owners(final) == [one]
    expect(button(a, "取消排队")).to_be_enabled(timeout=10_000)
    click_post(a, a, "取消排队", f"{root}/attempts/{final}/stop")
    expect(first).to_have_value("4", timeout=10_000)
    assert snapshots(get, sid)[:2] == frozen and len(get(root + "/previews")) == 3
    assert len(jobs(tmp)) == 5 and len(calls) == 1 and not errors, errors
    print("PASS undelivered retry uses original UUID with no automatic POST", final)
    context.close()


if __name__ == "__main__":
    bins, web, chromium = (Path(arg).resolve() for arg in sys.argv[1:])
    with TemporaryDirectory() as work, sync_playwright() as pw:
        tmp = Path(work)
        browser = pw.chromium.launch(executable_path=chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--disable-background-networking", "--disable-sync"])
        with loopback(tmp, fixture) as (endpoint, calls, _, _), api(bins, web, tmp, endpoint + A) as (_, get, url):
            check(browser, bins, tmp, get, url, endpoint, calls)
        browser.close()

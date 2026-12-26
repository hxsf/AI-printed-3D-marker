"""Close every tab with an unclaimed historical edit. Recover only its withdrawal.

python3 -B tests/worker_parameter_recovery_browser.py target/debug web/dist /usr/bin/chromium
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from first_project_parameters_browser import cad, open_history
from project_sessions_http import ROOT, api, snapshots, submit
from single_host_deployment import record_web_crypto
from worker_claim_recovery import CLAIM, events, jobs, local_page, lose_exchange, worker
from worker_h2c_browser import button, click_post
from worker_parameter_tabs_browser import hold
from worker_project_writes import initial
from worker_provider_parameter import settled

RECOVER = "恢复排队控制"
STOP = "取消排队"
QUEUED = "排队中，等待领取"


def seed(bins, tmp, get, url):
    project = get("/v1/projects", submit(start=dict(kind="blank")), 201)
    root = "/v1/sessions/" + project["default_session_id"]
    with worker(bins, tmp, url) as proc:
        settled(proc, tmp, get(root + "/messages", initial(), 201)["source_dispatch"]["attempt_id"])
        old, = get(root + "/previews")
        edit = submit(text="孔径改为 8.8 mm", attachments=[], source_context=dict(
            expected_input_revision=old["input_revision"], base_preview_id=old["id"],
            source_commit_id=old["source_commit_id"]))
        settled(proc, tmp, get(root + "/messages", edit, 201)["source_dispatch"]["attempt_id"])
    return project


def check(browser, bins, tmp, get, url, project):
    sid = project["default_session_id"]
    members = f"/v1/projects/{project['project_id']}/sessions"
    sibling = get(members, submit(), 201)["session_id"]
    other = f"/v1/sessions/{sibling}/attempts"
    start = dict(expected_input_revision=0, base_preview_id=None, goal="check project admission")
    root = "/v1/sessions/" + sid
    frozen = snapshots(get, sid)
    (old, _), (latest, _) = frozen
    assert old["parameters"]["hole_diameter_mm"] == 8 and latest["parameters"]["hole_diameter_mm"] == 8.8
    context = browser.new_context(base_url=url, viewport=dict(width=1550, height=1000))
    record_web_crypto(context)
    context.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
    writes, errors = [], []
    context.on("request", lambda r: writes.append(urlsplit(r.url).path) if r.method != "GET" else None)
    context.on("weberror", lambda e: errors.append(str(e.error)))

    def page():
        p = context.new_page()
        p.goto("/?session=" + sid)
        return p

    def submit_edit(p):
        field = p.get_by_role("textbox", name="thickness_mm")
        expect(field).to_have_value("4", timeout=15_000)
        with p.expect_response(lambda r: r.url.endswith(root + "/parameter-edits")) as reply:
            field.fill("5.62")
        assert reply.value.status == 201
        job = reply.value.json()
        assert job["base_preview_id"] == old["id"] and job["submission_id"] == reply.value.request.post_data_json["submission_id"]
        expect(button(p, STOP)).to_be_enabled(timeout=12_000)
        return job

    owner = page()
    open_history(owner, old)
    panel = owner.get_by_role("region", name="参数", exact=True)
    if not panel.count():
        cad.choose(owner, "添加控件", "参数")
    button(panel, "打开参数草稿").click()
    job = submit_edit(owner)
    aid = job["id"]
    stop = f"{root}/attempts/{aid}/stop"
    writes.clear()
    owner.reload()
    expect(button(owner, STOP)).to_be_enabled(timeout=12_000)
    # Opening a window can copy the submitting tab's storage, even if that
    # window cannot coordinate through Web Locks. It must remain an observer.
    context.add_init_script("""if (window.opener)
        Object.defineProperty(navigator, 'locks', {value: undefined})""")
    with owner.expect_popup() as popup:
        owner.evaluate("() => { window.open(location.href, '_blank') }")
    clone = popup.value
    expect(clone.get_by_text(QUEUED, exact=True)).to_be_visible()
    assert clone.evaluate("() => !navigator.locks")
    assert clone.evaluate("sid => sessionStorage.getItem('marker-workbench/parameter-owner-v1/' + sid)",
                          sid) == job["submission_id"]
    expect(clone.get_by_role("textbox", name="thickness_mm")).to_be_visible(timeout=12_000)
    for action in (RECOVER, STOP):
        expect(button(clone, action)).to_have_count(0)
    expect(button(owner, STOP)).to_be_enabled()
    assert not writes
    clone.close()
    print("PASS copied tab marker without Web Locks supplies no control")
    peer = page()
    button(peer, RECOVER).click()
    expect(peer.get_by_text("另一个标签页正在控制此任务。请回到该标签页取消排队。")).to_be_visible()
    expect(button(peer, STOP)).to_have_count(0)
    draft_key = "marker-workbench/parameter-drafts-v1"
    saved = owner.evaluate("key => JSON.parse(localStorage.getItem(key))", draft_key)
    owner.close()
    peer.close()
    assert not context.pages
    assert get(root)["worker_job"] == dict(phase="queued", can_stop=True)
    busy = get(other, start, 409)["error"]
    assert busy["code"] == "project_busy" and busy["active_session_id"] == sid
    print("PASS original reload, competing tab refused, all pages closed and project_busy", aid)

    clean = local_page(browser, url)
    clean.on("pageerror", lambda error: errors.append(str(error)))
    clean.goto("/?session=" + sid)
    expect(clean.get_by_text(QUEUED, exact=True)).to_be_visible()
    for action in (RECOVER, STOP):
        expect(button(clean, action)).to_have_count(0)
    draft, = saved.values()
    del draft["build"]["parameter"]
    damaged = dict(saved, broken=None)
    clean.evaluate("([key, data]) => localStorage.setItem(key, JSON.stringify(data))", [draft_key, damaged])
    clean.reload()
    expect(clean.get_by_text(QUEUED, exact=True)).to_be_visible()
    for action in (RECOVER, STOP):
        expect(button(clean, action)).to_have_count(0)
    assert clean.evaluate("key => JSON.parse(localStorage.getItem(key))", draft_key) == damaged
    clean.close()
    p = page()
    expect(p.locator(".sample-edit-state").filter(has_text=QUEUED)).to_contain_text(job["submission_id"][:8])
    expect(button(p, STOP)).to_have_count(0)
    assert not p.evaluate("sid => sessionStorage.getItem('marker-workbench/parameter-owner-v1/' + sid)", sid)

    # Corrupt only explicit verification reads, never the saved API receipt.
    attempt = "/v1/attempts/" + aid
    accepted = get(attempt)
    event = accepted["acceptance_event"]
    for path, wrong in [
        (members + "/" + sid, dict(get(members + "/" + sid), project_id=str(uuid4()))),
        (f"/v1/previews/{old['id']}/source-version", get(f"/v1/previews/{latest['id']}/source-version")),
        (attempt, dict(accepted, submission_id=str(uuid4()))),
        (attempt, dict(accepted, acceptance_event=None)),
        (attempt, dict(accepted, acceptance_event=dict(event, payload=dict(event["payload"], request_sha256="0" * 64)))),
        (attempt, dict(accepted, session_id=sibling)),
        (attempt, dict(accepted, input_revision=job["input_revision"] + 1)),
        (attempt, dict(accepted, worker_job=dict(phase="reserved", can_stop=False))),
    ]:
        p.route("**" + path, lambda r: r.fulfill(json=wrong), times=1)
        with p.expect_response(lambda r: r.url.endswith(path)):
            button(p, RECOVER).click()
        expect(p.get_by_text("无法核对原排队任务，请刷新后重试。")).to_be_visible()
        expect(button(p, STOP)).to_have_count(0)
    assert not writes and get(attempt) == accepted
    print("PASS missing local receipt, wrong project/source/request/event/revision and claimed state refused")

    button(p, RECOVER).click()
    expect(button(p, STOP)).to_be_enabled()
    p.reload()
    expect(button(p, RECOVER)).to_be_enabled()
    expect(button(p, STOP)).to_have_count(0)
    button(p, RECOVER).click()
    expect(button(p, STOP)).to_be_enabled()
    # Do not turn the last GET from a former selection into a POST.
    cursor = root + "/events?after=" + str(event["id"] - 1)
    held = []
    p.route("**" + cursor, lambda route: held.append(route), times=1)
    with p.expect_request(lambda r: r.url.endswith(cursor)):
        button(p, STOP).click()
    p.locator(f'[data-session="{sibling}"]').click()
    expect(p.get_by_text("暂无对话记录", exact=True)).to_be_visible()
    held[0].continue_()
    expect(button(p, STOP)).to_have_count(0)
    assert not writes and get(attempt) == accepted
    p.close()
    p = page()
    button(p, RECOVER).click()
    expect(button(p, STOP)).to_be_enabled()
    # Even after a successful recovery, the second step must not accept a
    # different attempt or keep control after losing its evidence.
    p.route("**" + attempt, lambda r: r.fulfill(json=dict(accepted, id=str(uuid4()))), times=1)
    button(p, STOP).click()
    expect(button(p, RECOVER)).to_be_enabled()
    expect(button(p, STOP)).to_have_count(0)
    button(p, RECOVER).click()
    expect(button(p, STOP)).to_be_enabled()
    assert not writes and get(members)["active_session_id"] == sid
    reply = click_post(p, p, STOP, stop)
    assert reply.request.post_data_json == dict(input_revision=job["input_revision"])
    assert reply.json()["attempt_id"] == aid and reply.json()["status"] == "cancelled"
    expect(p.get_by_role("textbox", name="thickness_mm")).to_have_value("4", timeout=10_000)
    assert writes == [stop] and get(root)["current_preview_id"] == latest["id"]
    assert jobs(tmp)[-1] == (aid, "settled") and get(members)["active_session_id"] is None
    successor = get(other, start, 201)
    get(f"/v1/attempts/{successor['id']}/finish", dict(input_revision=1, outcome="failed"))
    assert snapshots(get, sid) == frozen
    print("PASS GET-only recovery, one explicit stop, unchanged archives, sibling admitted", successor["id"])

    # Lose the 201 after commitment and close the sender with only a pending
    # request on disk. GET must resolve that exact request without replay.
    lost = hold(p, root + "/parameter-edits", lambda: p.get_by_role("textbox", name="thickness_mm").fill("5.62"))
    sent = lost.fetch()
    assert sent.status == 201
    later = sent.json()
    p.close()
    lost.abort()
    p = page()
    expect(p.locator(".sample-edit-state").filter(has_text=QUEUED)).to_contain_text(later["submission_id"][:8])
    button(p, RECOVER).click()
    expect(button(p, STOP)).to_be_enabled()
    late_stop = f"{root}/attempts/{later['id']}/stop"

    def reserve(route):
        # The real Worker wins the transaction after both browser checks.
        assert lose_exchange(bins, tmp, url, CLAIM)["response"]["job"]["id"] == later["id"]
        route.continue_()

    p.route("**" + late_stop, reserve, times=1)
    denied = click_post(p, p, STOP, late_stop, 409).json()
    assert denied["error"]["code"] == "worker_job_not_queued"
    expect(p.get_by_text("已预约，等待确认", exact=True)).to_be_visible()
    for action in (RECOVER, STOP):
        expect(button(p, action)).to_have_count(0)
    assert writes == [stop, root + "/parameter-edits", late_stop] and not errors, (writes, errors)
    assert get(members)["active_session_id"] == sid and snapshots(get, sid) == frozen
    assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == [
        old["attempt_id"], latest["attempt_id"]]
    assert get(attempt)["worker_job"]["phase"] == "cancelled"
    print("PASS real reservation defeats stale stop, no replay and no CAD for either edit", later["id"])
    context.close()


if __name__ == "__main__":
    bins, web, chromium = (Path(arg).resolve() for arg in sys.argv[1:])
    options = ("--single-worker", "--web-dir", web, "--cad-python", sys.executable,
               "--worker-initial-project-decision", ROOT / "tests/fixtures/initial_project_decision.py")
    with TemporaryDirectory() as work, sync_playwright() as pw:
        tmp = Path(work)
        browser = pw.chromium.launch(executable_path=chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--disable-background-networking", "--disable-sync"])
        with api(bins, tmp / "data", *options) as (get, url):
            check(browser, bins, tmp, get, url, seed(bins, tmp, get, url))
        browser.close()

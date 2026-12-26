"""A reviewed proposal and several drafts with overlapping provenance in Chromium.

python3 -B tests/worker_proposal_drafts_browser.py target/debug web/dist /usr/bin/chromium
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from first_project_parameters_browser import cad, open_history
from message_source_dialogue_browser import assert_dispatch, composer_send, download_archive, wait_attempt
from project_sessions_http import snapshots
from single_host_deployment import record_web_crypto
from worker_claim_recovery import events, jobs, local_page, worker
from worker_h2c_browser import button, click_post
from worker_model_job_browser import unlock
from worker_parameter_proposal import CHANGE, CONFIRM, fixture
from worker_provider_followup import A, loopback
from worker_provider_parameter import settled, verify
from worker_provider_recovery import api
from worker_saved_thickness_browser import card, seed


def check(browser, bins, tmp, get, url, endpoint, calls):
    sid, members = seed(browser, bins, tmp, get, url, endpoint)
    root = "/v1/sessions/" + sid
    edits = root + "/parameter-edits"
    initial = snapshots(get, sid)
    (old, _), (newer, _) = initial
    assert old["parameters"]["hole_diameter_mm"] == 8 and newer["parameters"]["hole_diameter_mm"] == 8.8
    page = local_page(browser, url)
    record_web_crypto(page.context)
    posts, errors = [], []
    page.on("request", lambda r: posts.append(urlsplit(r.url).path) if r.method == "POST" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto("/?session=" + sid)
    unlock(page, tmp)
    original = download_archive(page, old)
    panel = page.get_by_role("region", name="参数", exact=True)
    editor = panel.locator(".parameter-panel")
    field = panel.get_by_role("textbox", name="thickness_mm")

    def view(preview, value, draft=None):
        if draft:
            page.locator(f'[role="tab"][aria-controls="viewer-{draft}"]').click()
            expect(editor).to_have_attribute("data-draft-id", draft)
        expect(editor).to_have_attribute("data-parameter-preview", preview["id"], timeout=25_000)
        expect(field).to_have_value(str(value))
        expect(panel.get_by_role("textbox", name="hole_diameter_mm")).to_have_value(
            str(preview["parameters"]["hole_diameter_mm"]).removesuffix(".0"))
        return editor.get_attribute("data-draft-id")

    def fresh(preview, another=False):
        open_history(page, preview)
        if not panel.count():
            cad.choose(page, "添加控件", "参数")
        button(panel, "从修订 1 另开草稿" if another else "打开参数草稿").click()
        return view(preview, 4)

    def edit(preview, value):
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(edits)) as result:
            field.fill(str(value))
        response = result.value
        assert response.status == 201 and response.request.post_data_json["base_preview_id"] == preview["id"]
        assert response.request.post_data_json["parameter"] == dict(parameter_id="thickness_mm", value=value)
        return response.json()["id"]

    def intercept(path, action):
        # The request event can precede Playwright's route callback.
        held = []
        page.route("**" + path, lambda route: held.append(route), times=1)
        with page.expect_request(lambda r: r.url.endswith(path)):
            action()
        deadline = monotonic() + 5
        while not held and monotonic() < deadline:
            page.wait_for_timeout(10)
        route, = held
        return route

    # A manual job has already made exactly the shape the user is about to review.
    first = fresh(old)
    # Recovery must still recognize a real manual edit whose reply was lost.
    sent = intercept(edits, lambda: field.fill("5.75"))
    response = sent.fetch()
    assert response.status == 201 and sent.request.post_data_json["base_preview_id"] == old["id"]
    manual_id = response.json()["id"]
    sent.abort()
    expect(panel.get_by_role("status")).to_contain_text("已接收", timeout=12_000)
    with worker(bins, tmp, url) as proc:
        settled(proc, tmp, manual_id)
    manual = get(root + "/previews")[-1]
    assert manual["attempt_id"] == manual_id and view(manual, 5.75) == first
    verify(tmp, get, page, old, original[1], manual, 5.75)
    other = fresh(newer)
    second = fresh(old, another=True)
    assert len({first, second, other}) == 3 and len(calls) == 1
    before = jobs(tmp)
    assert len(before) == 3 and posts.count(edits) == 1
    body, message = composer_send(page, sid, CHANGE)
    question = assert_dispatch(message, old)
    proposal = wait_attempt(page, question, "awaiting_input", timeout=10)["parameter_proposal"]
    plan = proposal["plan"]
    assert plan["base_preview_id"] == old["id"] and plan["source_commit_id"] == old["source_commit_id"]
    assert plan["input_revision"] == body["source_context"]["expected_input_revision"] + 1
    assert plan["change"]["target_value"] == 5.75 and plan["message_id"] == message["id"]
    article = card(page, CHANGE)
    expect(button(article, CONFIRM)).to_be_enabled(timeout=10_000)
    expect(article.locator("button.preview-card")).to_have_count(0)
    view(manual, 5.75, first)
    expect(button(article, CONFIRM)).to_have_count(0)
    view(newer, 4, other)
    expect(button(article, CONFIRM)).to_have_count(0)
    view(old, 4, second)
    expect(button(article, CONFIRM)).to_be_enabled()
    field.fill("31")
    expect(field).to_have_attribute("aria-invalid", "true")
    expect(button(article, CONFIRM)).to_have_count(0)
    expect(article).to_contain_text("请先打开修订 1")
    open_history(page, old)
    expect(button(article, CONFIRM)).to_be_enabled()
    assert jobs(tmp) == before and len(calls) == 2
    print("PASS proposal pinned to original, independent manual candidate, invalid draft and other origin")

    # This equal manual request never reaches the server. The next revision
    # will belong to the confirmation, with the same source, field and value.
    third = fresh(old, another=True)
    assert third not in {first, second, other}
    lost = intercept(edits, lambda: field.fill("5.75"))
    submission = lost.request.post_data_json["submission_id"]
    assert submission and submission != sent.request.post_data_json["submission_id"]
    assert lost.request.post_data_json == dict(submission_id=submission, expected_input_revision=plan["input_revision"],
                                               base_preview_id=old["id"],
                                               parameter=dict(parameter_id="thickness_mm", value=5.75))
    expect(button(article, CONFIRM)).to_have_count(0)
    open_history(page, old)
    expect(button(article, CONFIRM)).to_be_enabled()

    # Commit the real POST, change tabs while the reply is held, then drop it.
    path = f"{root}/attempts/{question}/confirm-parameter"
    route = intercept(path, button(article, CONFIRM).click)
    request = route.request
    headers = {k: request.headers[k] for k in ("x-provider-version", "x-workbench-access")}
    reply = route.fetch()
    assert reply.status == 201
    receipt = reply.json()
    aid = receipt["attempt_id"]
    assert receipt["question_id"] == question and receipt["proposal_id"] == proposal["proposal_id"]
    assert receipt["base_preview_id"] == old["id"] and receipt["source_commit_id"] == old["source_commit_id"]
    assert receipt["submission_id"] == request.post_data_json["submission_id"]
    view(newer, 4, other)
    route.abort()
    lost.abort()
    expect(button(article, "取消排队")).to_be_enabled(timeout=12_000)
    expect(button(page, "取消排队")).to_have_count(1)
    assert get(root)["current_attempt_id"] == aid and get(root)["current_preview_id"] == manual["id"]
    assert jobs(tmp) == before + [(aid, "queued")] and get(members)["active_session_id"] == sid
    assert get("/v1/attempts/" + aid)["source_dialogue"] == dict(
        confirmation_of=question, proposal_id=proposal["proposal_id"], message_id=message["id"])
    view(old, 5.75, third)
    expect(panel.get_by_role("alert")).to_contain_text("当前任务与草稿回执不符", timeout=10_000)
    expect(button(panel, "重试重建")).to_be_enabled(timeout=10_000)
    expect(panel.locator(".parameter-progress")).to_have_count(0)
    page.reload()
    view(old, 5.75, third)
    expect(button(panel, "重试重建")).to_be_enabled()
    saved = page.evaluate("() => JSON.parse(localStorage.getItem('marker-workbench/parameter-drafts-v1'))")
    assert len(saved) == 4 and all("build" not in draft for draft in saved.values())
    expect(button(article, "取消排队")).to_be_enabled(timeout=12_000)
    expect(button(page, CONFIRM)).to_have_count(0)
    view(old, 31, second)
    expect(field).to_have_attribute("aria-invalid", "true")
    view(manual, 5.75, first)
    assert get(path, request.post_data_json, extra=headers) == receipt
    print("PASS response loss, tab switch and reload, queued once for", question, "as", aid)

    with worker(bins, tmp, url) as proc:
        settled(proc, tmp, aid)
    expect(article.get_by_role("status")).to_have_text("建模完成", timeout=15_000)
    expect(article.locator("button.preview-card")).to_have_count(1)
    after = snapshots(get, sid)
    assert after[:2] == initial and len(after) == 4 and after[2][0] == manual
    confirmed = after[3][0]
    assert confirmed["attempt_id"] == aid and confirmed["id"] != manual["id"]
    assert view(manual, 5.75) == first
    article.locator("button.preview-card").click()
    expect(editor).to_have_attribute("data-parameter-preview", confirmed["id"])
    expect(field).to_have_count(0)
    verify(tmp, get, page, old, original[1], confirmed, 5.75)
    assert download_archive(page, manual)[1]["model.brep"] == download_archive(page, confirmed)[1]["model.brep"]
    assert download_archive(page, old) == original
    assert get(members)["active_session_id"] is None
    assert posts.count(path) == 1 and posts.count(edits) == 2 and len(calls) == 2
    print("PASS equal BREP, distinct previews", manual["id"], confirmed["id"], "and unchanged original", old["id"])

    # Neither a matching value nor the next revision proves a manual receipt.
    view(old, 5.75, third)
    expect(button(panel, "重试重建")).to_be_enabled()
    print("PASS real lost manual reply recovered, lost unreceived edit did not adopt the confirmation")

    # A later edit on a different origin owns its own cancellation control.
    view(old, 31, second)
    view(newer, 4, other)
    next_job = edit(newer, 6.25)
    expect(button(page, "取消排队")).to_be_enabled(timeout=12_000)
    expect(button(article, "取消排队")).to_have_count(0)
    assert get(path, request.post_data_json, extra=headers) == receipt
    assert get(root)["current_attempt_id"] == next_job
    click_post(page, page, "取消排队", f"{root}/attempts/{next_job}/stop")
    expect(field).to_have_value("4", timeout=12_000)
    page.reload()
    view(newer, 4, other)
    view(manual, 5.75, first)
    view(old, 31, second)
    expect(article.get_by_role("status")).to_have_text("建模完成")
    assert get(members)["active_session_id"] is None
    assert snapshots(get, sid) == after and posts.count(edits) == 3 and len(calls) == 2
    assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == [
        old["attempt_id"], newer["attempt_id"], manual_id, aid]
    assert not errors, errors
    print("PASS later manual edit on other origin cancelled without CAD, 4 real builds, 2 loopback calls")
    page.close()


if __name__ == "__main__":
    bins, web, chromium = (Path(arg).resolve() for arg in sys.argv[1:])
    with TemporaryDirectory() as work, sync_playwright() as pw:
        tmp = Path(work).resolve()
        browser = pw.chromium.launch(executable_path=chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--disable-background-networking", "--disable-sync"])
        with loopback(tmp, fixture) as (endpoint, calls, _, _), api(bins, web, tmp, endpoint + A) as (_, get, url):
            check(browser, bins, tmp, get, url, endpoint, calls)
        browser.close()

"""A locked tab sends a historical thickness change through the production composer.

python3 -B tests/worker_saved_thickness_browser.py target/debug web/dist /usr/bin/chromium
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from first_project_parameters_browser import open_history
from message_source_dialogue_browser import (
    assert_dispatch, composer_send, download_archive, source_context, wait_attempt,
)
from project_sessions_http import snapshots
from single_host_deployment import record_web_crypto
from worker_claim_recovery import events, jobs, local_page, worker
from worker_h2c_browser import button, click_post
from worker_model_job_browser import unlock
from worker_provider_followup import A, configure, loopback, project
from worker_provider_parameter import ANSWER, ASK, COMPLETE, fixture, settled, verify
from worker_provider_recovery import api


REQUEST = "把厚度改为 5.4 mm"
SAVED = "消息已保存，未启动建模"
LOCAL = "发送时本标签页未启用在线模型"


def card(page, text):
    return page.get_by_role("article", name="已发送消息").filter(has=page.get_by_text(text, exact=True))


def seed(browser, bins, tmp, get, url, endpoint):
    page = local_page(browser, url)
    page.goto("/")
    sid, members = project(page)
    configure(page, endpoint + A, (tmp / "fixture-access").read_text())
    with worker(bins, tmp, url) as proc:
        for text in (COMPLETE, "把孔径改为 8.8 mm"):
            _, receipt = composer_send(page, sid, text)
            settled(proc, tmp, receipt["source_dispatch"]["attempt_id"])
            card(page, text).locator("button.preview-card").click(timeout=30_000)
            expect(card(page, text)).not_to_contain_text(SAVED)
    page.close()
    return sid, members


def declaration_guards(page, old, current, sibling):
    path = f"/v1/previews/{old['id']}/editable-parameters"
    source = page.request.get(path).json()
    saved = card(page, REQUEST)
    # A stale or mismatched history entry cannot borrow even a valid declaration.
    def mismatched_history(route):
        messages = route.fetch().json()
        row, = [entry for entry in messages if entry["text"] == REQUEST]
        row["source_context"]["source_commit_id"] = current["source_commit_id"]
        route.fulfill(json=messages)

    page.route("**/messages?after=0", mismatched_history, times=1)
    page.reload()
    expect(saved).to_have_text(REQUEST)

    # Faults are limited to GET. The original saved receipt must survive
    # missing capability, a legacy diameter-only archive and a wrong response.
    for fault in (dict(manual_rebuild_available=False), dict(preview_id=current["id"]),
                  dict(parameters=[p for p in source["parameters"] if p["id"] != "thickness_mm"])):
        page.route("**" + path, lambda route: route.fulfill(json={**source, **fault}), times=1)
        with page.expect_response(lambda r: r.url.endswith(path)):
            page.reload()
        expect(saved.get_by_role("status")).to_contain_text(SAVED)
        expect(page.locator(".editor-pane[data-focused] .model-stage")).to_have_attribute(
            "data-state", "ready", timeout=20_000)
        expect(saved.get_by_role("button")).to_have_count(0)
        expect(saved).not_to_contain_text("可手动")

    delayed = []
    page.route("**" + path, lambda route: delayed.append(route), times=1)
    with page.expect_request(lambda r: r.url.endswith(path)):
        page.reload()
    expect(saved.get_by_role("status")).to_contain_text(SAVED)
    expect(saved.get_by_role("button")).to_have_count(0)
    page.locator(f'[data-session="{sibling}"]').click()
    expect(saved).to_have_text(REQUEST)
    with page.expect_response(lambda r: r.url.endswith(path)):
        delayed[0].continue_()
    expect(saved).to_have_text(REQUEST)
    page.locator(f'[data-session="{old["session_id"]}"]').click()
    print("PASS wrong commit, missing capability, undeclared thickness, wrong preview and delayed cross-session read")


def lost_reply(page, tmp, get, old, current, posts):
    page.reload()
    open_history(page, current)
    root = "/v1/sessions/" + current["session_id"]
    path = root + "/messages"
    text = "把厚度改成 5.7 mm"
    before = get(root)
    committed = []

    def drop(route):
        response = route.fetch()
        assert response.status == 201
        committed.append(response.json())
        route.abort()

    page.route("**" + path, drop, times=1)
    page.get_by_role("textbox", name="对话草稿").fill(text)
    button(page, "发送消息").click()
    expect(button(page, "重试上次发送")).to_be_enabled()
    expect(card(page, text)).to_have_count(0)
    assert committed[0]["source_dispatch"] == dict(status="disabled")
    open_history(page, old)
    posts.clear()
    unlock(page, tmp)
    assert posts == ["/v1/provider"]
    replay = click_post(page, page, "重试上次发送", path)
    assert replay.json() == committed[0]
    assert not {"x-provider-version", "x-workbench-access"} & replay.request.headers.keys()
    assert replay.request.post_data_json["source_context"] == source_context(current, before["input_revision"])
    retried = card(page, text)
    expect(retried.get_by_role("status")).to_contain_text(SAVED)
    expect(retried).not_to_contain_text(LOCAL)
    expect(button(retried, "打开修订 2 的参数草稿")).to_be_enabled()
    assert get(root) == before and [row for row in get(path) if row["text"] == text] == committed
    print("PASS lost acknowledgement, explicit retry after unlock retains the original archive and no new access")


def locked_offsets(browser, url, get, old):
    # A fresh tab has no authorization or existing draft. Its saved offset
    # must offer the actual ancestor, never a computed value or latest child.
    sid = old["session_id"]
    root = "/v1/sessions/" + sid
    before = get(root)
    assert before["current_preview_id"] != old["id"]
    page = local_page(browser, url)
    record_web_crypto(page.context)
    posts, errors = [], []
    page.on("request", lambda r: posts.append(urlsplit(r.url).path) if r.method == "POST" else None)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto("/?session=" + sid)
    open_history(page, old)
    # Only the initial explicit history click records a viewer action.
    assert posts == [root + "/feedback-actions"], posts
    posts.clear()
    commands = ("thickness_mm += 1 mm", "thickness_mm -= 0.5 mm", "厚度 += 1 mm",
                "increase thickness by 1 mm", "thickness = 5 mm", ASK)
    chat = ("如何加厚？", "不想加厚了", "不要把厚度改为 5 mm", "厚度改成 5 mm 合适吗？")
    for text in (*commands, *chat):
        body, receipt = composer_send(page, sid, text)
        assert receipt["source_dispatch"] == dict(status="disabled")
        assert body["source_context"] == source_context(old, before["input_revision"])
        message = card(page, text).last  # The same ASK was accepted in the unlocked tab.
        if text in commands:
            expect(message.get_by_role("status")).to_contain_text(SAVED)
            expect(button(message, "打开修订 1 的参数草稿")).to_be_enabled()
        else:
            expect(message).to_have_text(text)
    page.reload()
    expect(card(page, ASK)).to_have_count(2)
    expect(card(page, ASK).first).not_to_contain_text(SAVED)
    expect(card(page, ASK).last.get_by_role("status")).to_contain_text(SAVED)
    button(card(page, commands[0]), "打开修订 1 的参数草稿").click()
    panel = page.get_by_role("region", name="参数", exact=True)
    expect(panel.locator(".parameter-panel")).to_have_attribute("data-parameter-preview", old["id"])
    expect(panel.get_by_role("textbox", name="thickness_mm")).to_have_value("4")
    expect(panel.get_by_role("textbox", name="hole_diameter_mm")).to_have_value("8")
    assert posts == [root + "/messages"] * (len(commands) + len(chat)), posts
    assert get(root) == before and not errors, errors
    page.close()
    print("PASS locked assignments and offsets reopen original values only, questions and negation stay quiet")


def check(browser, bins, tmp, get, url, endpoint, calls):
    sid, members = seed(browser, bins, tmp, get, url, endpoint)
    root = "/v1/sessions/" + sid
    (old, _), (current, _) = snapshots(get, sid)
    assert old["parameters"]["hole_diameter_mm"] == 8 and current["parameters"]["hole_diameter_mm"] == 8.8
    before = get(root)
    assert before["current_preview_id"] == current["id"]
    page = local_page(browser, url)  # New context, configured server, no tab authorization.
    record_web_crypto(page.context)
    errors, posts = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda r: posts.append(urlsplit(r.url).path) if r.method == "POST" else None)
    page.goto("/?session=" + sid)
    open_history(page, old)
    _, original = download_archive(page, old)
    for text in ("谢谢", "这版厚度是多少？", "上次改的厚度是多少？"):
        _, ordinary = composer_send(page, sid, text)
        assert ordinary["source_dispatch"] == dict(status="disabled")
        expect(card(page, text)).to_have_text(text)
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith(root + "/messages")) as sent:
        body, receipt = composer_send(page, sid, REQUEST)
    assert not {"x-provider-version", "x-workbench-access"} & sent.value.headers.keys()
    assert body["source_context"] == receipt["source_context"] == source_context(old, before["input_revision"])
    assert receipt["source_dispatch"] == dict(status="disabled")
    saved = card(page, REQUEST)
    status = saved.get_by_role("status")
    manual = button(saved, "打开修订 1 的参数草稿")
    expect(status).to_contain_text(SAVED)
    expect(status).to_contain_text(LOCAL)
    expect(status).to_contain_text("不会自动重发")
    expect(status).to_contain_text("修订 1 · 孔径 8 mm")
    expect(manual).to_be_enabled()
    expect(manual).to_be_in_viewport(ratio=0.98)
    expect(saved.locator(".operation-log")).to_have_count(0)
    expect(page.get_by_text(SAVED, exact=False)).to_have_count(1)
    assert get(root) == before and get(root + "/messages")[-1] == receipt
    assert len(jobs(tmp)) == 2 and len(calls) == 1
    print("PASS disabled on the selected archive, no extra attempt, plain chat unchanged", receipt["id"])

    open_history(page, current)
    expect(manual).to_be_enabled()
    page.locator('.directory-project button[aria-label$="新建会话"]').click()
    dialog = page.get_by_role("dialog", name="新建会话")
    sibling = click_post(page, dialog, "创建会话", members, 201).json()["session_id"]
    expect(page.get_by_text("暂无对话记录", exact=True)).to_be_visible()
    _, unbound = composer_send(page, sibling, REQUEST)
    assert "source_context" not in unbound and "source_dispatch" not in unbound
    expect(saved).to_have_text(REQUEST)
    page.reload()
    expect(saved).to_have_text(REQUEST)
    page.locator(f'[data-session="{sid}"]').click()
    expect(manual).to_be_enabled()
    posts.clear()
    page.reload()
    expect(status).to_contain_text(SAVED)
    expect(status).not_to_contain_text(LOCAL)  # History does not prove which tab sent it.
    expect(status).to_contain_text("模型设置")
    expect(manual).to_be_enabled()
    expect(page.locator(".editor-pane[data-focused] .model-canvas")).to_have_attribute("data-preview-id", current["id"])
    declaration_guards(page, old, current, sibling)
    expect(manual).to_be_enabled()
    assert not posts

    # Only this explicit click may open the draft, and opening must not submit the requested number.
    manual.click()
    panel = page.get_by_role("region", name="参数", exact=True)
    draft = panel.locator(".parameter-panel")
    expect(draft).to_have_attribute("data-draft-id", "parameters-" + old["id"])
    expect(draft).to_have_attribute("data-parameter-preview", old["id"])
    thickness = panel.get_by_role("textbox", name="thickness_mm")
    expect(thickness).to_have_value("4")
    expect(panel.get_by_role("textbox", name="hole_diameter_mm")).to_have_value("8")
    thickness.fill("31")
    expect(thickness).to_have_attribute("aria-invalid", "true")
    expect(manual).to_have_count(0)
    thickness.fill("4")
    expect(manual).to_be_enabled()
    assert not posts and get(root) == before and len(calls) == 1 and len(jobs(tmp)) == 2
    print("PASS sibling, reload, changed focus and explicit draft without writes", sid, old["id"])

    with worker(bins, tmp, url) as proc:
        with page.expect_response(lambda r: r.url.endswith(root + "/parameter-edits")) as edit:
            thickness.fill("5.4")
        attempt = edit.value.json()
        assert edit.value.status == 201 and attempt["base_preview_id"] == old["id"]
        settled(proc, tmp, attempt["id"])
    child = get(root + "/previews")[-1]
    expect(draft).to_have_attribute("data-parameter-preview", child["id"], timeout=25_000)
    verify(tmp, get, page, old, original, child, 5.4)
    expect(manual).to_have_count(0)  # Its draft now displays a child, no longer the sent version.
    expect(status).to_contain_text("修订 1 · 孔径 8 mm")
    assert posts == [root + "/parameter-edits"] and len(jobs(tmp)) == 3 and len(calls) == 1

    unlock(page, tmp)
    expect(status).to_contain_text(SAVED)
    assert posts == [root + "/parameter-edits", "/v1/provider"] and len(calls) == 1
    assert get(root + "/messages")[-1] == receipt
    open_history(page, old)
    _, question = composer_send(page, sid, ASK)
    aid = assert_dispatch(question, old)
    ask = wait_attempt(page, aid, "awaiting_input")["source_dialogue"]["clarification"]
    expect(card(page, ASK).locator(".conversation-reply")).to_have_text(ask["message"])
    _, answer = composer_send(page, sid, ANSWER)
    queued = assert_dispatch(answer, old)
    expect(button(card(page, ANSWER), "取消排队")).to_be_enabled()
    expect(page.get_by_text(SAVED, exact=False)).to_have_count(1)
    click_post(page, card(page, ANSWER), "取消排队", f"{root}/attempts/{queued}/stop")
    _, bad = composer_send(page, sid, "厚 31 mm")
    wait_attempt(page, assert_dispatch(bad, old), "failed")
    expect(card(page, "厚 31 mm").locator(".conversation-reply")).to_be_visible()
    # Identical text, now explicitly sent with access. The fixture returns
    # no_action after acceptance, so only the API's existing reply belongs here.
    _, accepted = composer_send(page, sid, REQUEST)
    assert accepted["source_dispatch"]["decision"] == "provider_parameter"
    assert "worker_job" not in wait_attempt(page, assert_dispatch(accepted, old), "completed")
    expect(saved).to_have_count(2)
    expect(saved.first.get_by_role("status")).to_contain_text(SAVED)
    expect(saved.last.locator(".conversation-reply")).to_contain_text("未识别出单项改参要求")
    expect(page.get_by_text(SAVED, exact=False)).to_have_count(1)
    print("PASS no resend on unlock, accepted question, queue, cancellation, failure and no_action stay distinct")
    lost_reply(page, tmp, get, old, current, posts)
    locked_offsets(browser, url, get, old)
    assert len(jobs(tmp)) == 4 and len(calls) == 5
    assert len([event for event in events(tmp) if event["event"] == "cad_started"]) == 3
    assert not errors, errors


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

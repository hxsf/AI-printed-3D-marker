"""One real conversation through local diameter and provider thickness questions.

python3 -B tests/worker_parameter_withdrawal.py target/debug web/dist /usr/bin/chromium
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from first_project_parameters_browser import cad, open_history
from message_source_dialogue_browser import assert_dispatch, composer_send, download_archive, wait_attempt
from project_sessions_http import snapshots
from single_host_deployment import record_web_crypto
from worker_claim_recovery import events, jobs, local_page, worker
from worker_h2c_browser import button, click_post
from worker_model_job_browser import CANCELLED
from worker_provider_followup import A, configure, loopback, project
from worker_provider_parameter import ANSWER, ASK, COMPLETE, DIRECT, fixture, settled, verify
from worker_provider_recovery import api


def check(page, bins, tmp, get, url, endpoint, calls):
    page.goto("/")
    sid, members = project(page)
    root = "/v1/sessions/" + sid
    path = root + "/messages"
    headers = configure(page, endpoint + A, (tmp / "fixture-access").read_text())

    def card(text):
        return page.get_by_role("article", name="已发送消息").filter(
            has=page.get_by_text(text, exact=True))

    def open_result(text):
        card(text).locator("button.preview-card").click(timeout=30_000)
        expect(page.locator(".editor-pane[data-focused] .model-stage")).to_have_attribute(
            "data-state", "ready", timeout=25_000)

    def question(text, need, base, decision=None):
        _, reply = composer_send(page, sid, text)
        aid = assert_dispatch(reply, base)
        assert reply["source_dispatch"].get("decision") == decision
        attempt = wait_attempt(page, aid, "awaiting_input", timeout=15)
        ask = attempt["source_dialogue"]["clarification"]
        assert ask["need"] == need and "worker_job" not in attempt
        expect(card(text).locator(".conversation-reply")).to_contain_text(ask["message"])
        expect(button(card(text), "取消排队")).to_have_count(0)
        return aid

    with worker(bins, tmp, url) as proc:
        _, first = composer_send(page, sid, COMPLETE)
        seed = first["source_dispatch"]["attempt_id"]
        settled(proc, tmp, seed)
        open_result(COMPLETE)
        original, = get(root + "/previews")
        diameter = question("把孔径改大一点", "source_washer_diameter", original)
        payload, reply = composer_send(page, sid, "8.8 mm")
        assert payload["source_context"]["clarification_of"] == diameter
        assert "decision" not in reply["source_dispatch"]
        newer = assert_dispatch(reply, original)
        settled(proc, tmp, newer)
        open_result("8.8 mm")

    frozen = snapshots(get, sid)
    (old, _), (latest, _) = frozen
    assert old == original and old["parameters"]["hole_diameter_mm"] == 8
    assert latest["parameters"]["hole_diameter_mm"] == 8.8 and len(calls) == 1
    open_history(page, old)
    _, old_files = download_archive(page, old)
    thickness = question(ASK, "source_washer_thickness", old, "provider_parameter")
    body, reply = composer_send(page, sid, ANSWER)
    assert body["source_context"]["clarification_of"] == thickness
    cancelled = assert_dispatch(reply, old)
    assert reply["source_dispatch"]["decision"] == "provider_parameter"
    assert calls[-1][1]["clarification"]["text"] == ASK and len(calls) == 3
    assert get(root)["worker_job"] == dict(phase="queued", can_stop=True)
    assert get(members)["active_session_id"] == sid
    expect(button(page, "取消排队")).to_have_count(1, timeout=15_000)
    stop = f"{root}/attempts/{cancelled}/stop"
    response = click_post(page, card(ANSWER), "取消排队", stop)
    receipt = response.json()
    revision = response.request.post_data_json
    assert revision == dict(input_revision=body["source_context"]["expected_input_revision"] + 1)
    assert receipt["attempt_id"] == cancelled and receipt["status"] == "cancelled"
    expect(card(ANSWER).locator(".conversation-reply")).to_have_text(CANCELLED)
    expect(button(page, "取消排队")).to_have_count(0)
    assert get(path, body, extra=headers) == reply
    assert get(members)["active_session_id"] is None and snapshots(get, sid) == frozen
    assert get(root)["current_preview_id"] == latest["id"]
    assert get("/v1/attempts/" + cancelled)["worker_job"] == dict(phase="cancelled", can_stop=False)
    stale = dict(body, submission_id=str(uuid4()), source_context=dict(
        body["source_context"], expected_input_revision=get(root)["input_revision"]))
    assert get(path, stale, 409, extra=headers)["error"]["code"] == "source_clarification_stale"
    assert len(calls) == 3
    print("PASS local diameter ask and selected thickness ask, no replay of the cancelled answer", cancelled)

    open_history(page, old)
    payload, retry = composer_send(page, sid, DIRECT)
    successor = assert_dispatch(retry, old)
    assert successor != cancelled and "clarification_of" not in payload["source_context"]
    assert retry["source_dispatch"]["decision"] == "provider_parameter"
    expect(button(card(DIRECT), "取消排队")).to_be_enabled(timeout=15_000)
    assert get(stop, revision) == receipt and get(members)["active_session_id"] == sid
    assert get(root)["current_attempt_id"] == successor and len(calls) == 4
    with worker(bins, tmp, url) as proc:
        settled(proc, tmp, successor)
    open_result(DIRECT)
    expect(card(ANSWER).locator(".conversation-reply")).to_have_text(CANCELLED)
    expect(card(DIRECT).get_by_role("status")).to_have_text("建模完成", timeout=15_000)
    assert get(members)["active_session_id"] is None
    assert all(state == "settled" for _, state in jobs(tmp)) and len(jobs(tmp)) == 4
    assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == [seed, newer, successor]
    assert not (tmp / "worker/attempts" / cancelled).exists()
    assert not (tmp / "worker/journals" / (cancelled + ".json")).exists()
    after = snapshots(get, sid)
    assert after[:2] == frozen and len(after) == 3 and after[-1][0]["attempt_id"] == successor
    verify(tmp, get, page, old, old_files, after[-1][0], 5)
    print("PASS no CAD on withdrawal, same project resumed from Ø8 while Ø8.8 was current", successor)

    # A manual edit has no message card. Cancelling it from the conversation
    # also has to release the tracked build in the parameter panel.
    open_history(page, old)
    panel = page.get_by_role("region", name="参数", exact=True)
    if not panel.count():
        cad.choose(page, "添加控件", "参数")
    button(panel, "打开参数草稿").click()
    field = panel.get_by_role("textbox", name="thickness_mm", exact=True)
    expect(field).to_have_value("4")

    def withdraw_manual(value, later=None):
        with page.expect_response(lambda r: r.url.endswith(root + "/parameter-edits")) as edit:
            field.fill(value)
        assert edit.value.status == 201, edit.value.text()
        job = edit.value.json()
        assert job["base_preview_id"] == old["id"]
        expect(button(page, "取消排队")).to_have_count(1, timeout=15_000)
        if later:
            field.fill(later)
            expect(field).to_have_attribute("aria-invalid", "true")
        click_post(page, page, "取消排队", f"{root}/attempts/{job['id']}/stop")
        expect(button(page, "取消排队")).to_have_count(0)
        assert get("/v1/attempts/" + job["id"])["worker_job"]["phase"] == "cancelled"
        assert snapshots(get, sid) == after and get(members)["active_session_id"] is None
        return job["id"]

    manual = withdraw_manual("5.25")
    expect(panel.locator(".parameter-progress")).to_have_count(0, timeout=15_000)
    expect(panel.get_by_role("alert")).to_have_count(0)
    expect(field).to_have_value("4")
    page.reload()
    expect(field).to_have_value("4", timeout=15_000)
    expect(button(panel, "重试重建")).to_have_count(0)
    assert len(calls) == 4 and len(jobs(tmp)) == 5
    print("PASS manual withdrawal restores the applied thickness without failure or retry", manual)
    later = withdraw_manual("5.75", later="31")
    expect(page.locator(".conversation-reply").filter(has_text=CANCELLED)).to_have_count(3, timeout=15_000)
    expect(field).to_have_value("31")
    expect(field).to_have_attribute("aria-invalid", "true")
    expect(button(panel, "重试重建")).to_have_count(0)
    assert len(calls) == 4 and len(jobs(tmp)) == 6 and all(state == "settled" for _, state in jobs(tmp))
    print("PASS withdrawal cannot discard a newer unsent input", later)


if __name__ == "__main__":
    bins, web, chromium = (Path(arg).resolve() for arg in sys.argv[1:])
    with TemporaryDirectory() as work, sync_playwright() as pw:
        tmp = Path(work).resolve()
        browser = pw.chromium.launch(executable_path=chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--disable-background-networking", "--disable-sync"])
        with loopback(tmp, fixture) as (endpoint, calls, _, _), api(bins, web, tmp, endpoint + A) as (_, get, url):
            page = local_page(browser, url)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            record_web_crypto(page.context)
            check(page, bins, tmp, get, url, endpoint, calls)
            assert not errors, errors
        browser.close()

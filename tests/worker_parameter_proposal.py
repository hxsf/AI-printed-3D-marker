"""Ordinary Send -> review one proposal -> single Worker, with only loopback Responses.

python3 -B tests/worker_parameter_proposal.py target/debug web/dist /usr/bin/chromium
"""
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from first_project_parameters_browser import open_history
from message_source_dialogue_browser import assert_dispatch, composer_send, download_archive, wait_attempt
from project_sessions_http import snapshots
from single_host_deployment import record_web_crypto
from worker_claim_recovery import events, jobs, local_page, worker
from worker_h2c_browser import button, click_post
from worker_model_job_browser import CANCELLED, unlock
from worker_provider_followup import A, CREATE, configure, loopback
from worker_provider_parameter import COMPLETE, settled, verify
from worker_provider_recovery import api
from worker_saved_thickness_browser import card, seed


CONFIRM = "确认并生成候选"
CHANGE = "按装配需要多留 1.75 mm"
SUGGEST = "这块试试 5.75 mm"
DIAMETER = "孔这边少留 0.25 mm"
SET = dict(edit=dict(parameter_id="thickness_mm", value=5.75))


def adjust(parameter="thickness_mm", operation="increase", current=4, amount=1.75):
    return dict(adjust=dict(parameter_id=parameter, unit="mm", operation=operation, current_value=current, amount=amount))


def fixture(data, *_):
    # Even on an unqualified answer the synthetic service proposes a valid
    # absolute edit. Only a separate, bound button press may apply a plan.
    return {
        COMPLETE: CREATE,
        CHANGE: adjust(),
        DIAMETER: adjust("hole_diameter_mm", "decrease", 8, 0.25),
        "装配再留 26.01 mm": adjust(amount=26.01),
        "装配再留 1.75 mm": adjust(current=5.25),
        "厚度再看看": dict(ask=dict(need="source_washer_parameter")),
        "不要修改": "no_action",
    }.get(data["text"], SET)


def storage(tmp):
    return sqlite3.connect(tmp / "data/state.sqlite3")


def assert_immutable(db, table, proposal):
    for action in (f"UPDATE {table} SET proposal_id=proposal_id", f"DELETE FROM {table}"):
        try:
            db.execute(action + " WHERE proposal_id=?", [proposal])
        except sqlite3.IntegrityError as blocked:
            assert "immutable" in str(blocked)
        else:
            raise AssertionError(f"{action} was allowed")


def race_and_drop(route, replies):
    # Forward the actual browser POST on eight simultaneous connections.
    # Cut the response on its way back to the UI after the transaction committed.
    request = route.request
    headers = {k: request.headers[k] for k in ("x-provider-version", "x-workbench-access", "content-type")}
    url, body = request.url, request.post_data_buffer
    gate = Barrier(8)

    def send(_):
        gate.wait(timeout=10)
        with build_opener(ProxyHandler({})).open(Request(url, body, headers), timeout=15) as result:
            assert result.headers["Cache-Control"] == "no-store"
            return result.status, json.load(result)

    with ThreadPoolExecutor(8) as pool:
        replies.extend(pool.map(send, range(8)))
    route.abort()


def two_tabs(browser, tmp, get, url, page, old, article, path, proposal):
    """Both tabs use ordinary controls, with different submission IDs."""
    sid = old["session_id"]
    question = proposal["plan"]["question_id"]
    previous = jobs(tmp)

    def tamper(route):
        attempt = route.fetch().json()
        attempt["parameter_proposal"]["plan"]["change"]["target_value"] = 5.74
        route.fulfill(json=attempt)

    page.route("**/v1/attempts/" + question, tamper, times=1)
    page.reload()
    open_history(page, old)
    expect(article.get_by_role("alert")).to_contain_text("无法核对这条建议")
    expect(button(article, CONFIRM)).to_have_count(0)
    page.reload()
    unlock(page, tmp)
    open_history(page, old)
    other = local_page(browser, url)
    record_web_crypto(other.context)
    other.goto("/?session=" + sid)
    unlock(other, tmp)
    open_history(other, old)

    def is_approval(response):
        return response.url.endswith(path)

    held = []
    for tab in (page, other):
        tab.route("**/confirm-parameter", lambda route: held.append(route), times=1)
        with tab.expect_request(is_approval):
            button(card(tab, SUGGEST).last, CONFIRM).click()
    with page.expect_response(is_approval) as one, other.expect_response(is_approval) as two:
        for request in held:
            request.continue_()
    accepted, denied = sorted((one.value, two.value), key=lambda r: r.status)
    assert accepted.status == 201 and denied.status == 409 and denied.json()["error"]["code"] == "proposal_consumed"
    assert accepted.request.post_data_json["submission_id"] != denied.request.post_data_json["submission_id"]
    aid = accepted.json()["attempt_id"]
    assert jobs(tmp) == [*previous, (aid, "queued")]
    for tab in (page, other):
        expect(button(card(tab, SUGGEST).last, "取消排队")).to_be_enabled(timeout=10_000)
        expect(button(tab, CONFIRM)).to_have_count(0)
    click_post(page, article, "取消排队", f"/v1/sessions/{sid}/attempts/{aid}/stop")
    for tab in (page, other):
        expect(card(tab, SUGGEST).last).to_contain_text(CANCELLED, timeout=10_000)
    assert get(path, accepted.request.post_data_json) == accepted.json()
    assert jobs(tmp) == [*previous, (aid, "settled")]
    assert not any(e.get("attempt_id") == aid for e in events(tmp))
    other.close()
    print("PASS altered GET suppressed, independent tab clicks had one winner, withdrawal and replay", aid)


def verify_diameter(page, tmp, child, old, original):
    import cadquery as cq

    preview, source = child
    assert preview["base_preview_id"] == old["id"] and source["parent_commit_id"] == old["source_commit_id"]
    assert preview["parameters"] == dict(old["parameters"], hole_diameter_mm=7.75)
    assets, files = download_archive(page, preview)
    for name in ("source/model.py", "source/dimensions.py", "source/editable_parameters.py"):
        assert files[name] == original[name].replace(b"HOLE_DIAMETER_MM = 8\n", b"HOLE_DIAMETER_MM = 7.75\n")
    change, = json.loads(files["diff/diff.json"])["changes"]
    assert change["regions"]["removed"] is None
    added = math.pi * (4**2 - 3.875**2) * 4
    assert math.isclose(change["regions"]["added"]["volume_mm3"], added, abs_tol=1e-7)
    path = tmp / "diameter.brep"
    path.write_bytes(files["model.brep"])
    shape = cq.Shape.importBrep(str(path))
    assert shape.isValid() and len(shape.Solids()) == 1
    wall, = [face for face in shape.Faces() if face.geomType() == "CYLINDER"]
    assert math.isclose(wall._geomAdaptor().Radius(), 3.875)
    assert math.isclose(shape.Volume(), 4*(40**2 - math.pi*3.875**2), abs_tol=1e-6)
    print("PASS Ø8 -> Ø7.75 from original, height 4 mm", preview["source_commit_id"], assets["model.brep"]["sha256"])


def check(browser, bins, tmp, get, url, endpoint, calls):
    sid, members = seed(browser, bins, tmp, get, url, endpoint)
    root = "/v1/sessions/" + sid
    initial = snapshots(get, sid)
    (old, _), (latest, _) = initial
    assert old["parameters"]["hole_diameter_mm"] == 8 and latest["parameters"]["hole_diameter_mm"] == 8.8
    page = local_page(browser, url)
    record_web_crypto(page.context)
    posts, errors = [], []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
    page.goto("/?session=" + sid)
    unlock(page, tmp)
    open_history(page, old)
    archives = [download_archive(page, p)[1] for p in (old, latest)]
    before = jobs(tmp)
    assert len(before) == 2 and len(calls) == 1

    def ask(text, state="awaiting_input"):
        previous_calls, previous_jobs = len(calls), jobs(tmp)
        body, receipt = composer_send(page, sid, text)
        aid = assert_dispatch(receipt, old)
        assert receipt["source_dispatch"]["decision"] == "provider_parameter"
        row = wait_attempt(page, aid, state, timeout=10)
        assert len(calls) == previous_calls + 1 and calls[-1][1]["text"] == text
        assert jobs(tmp) == previous_jobs and "worker_job" not in row
        assert not (tmp / "worker/attempts" / aid).exists() and not (tmp / "worker/journals" / (aid + ".json")).exists()
        article = card(page, text).last
        expect(article.locator(".conversation-reply").first).to_be_visible(timeout=10_000)
        expect(button(article, "取消排队")).to_have_count(0)
        if text not in (CHANGE, SUGGEST, DIAMETER):
            assert "parameter_proposal" not in row
            expect(button(article, CONFIRM)).to_have_count(0)
            return
        proposal = row["parameter_proposal"]
        plan = proposal["plan"]
        assert proposal["can_confirm"] and row["source_dialogue"]["clarification"]["need"] == "source_washer_parameter"
        assert plan == dict(session_id=sid, question_id=aid, message_id=receipt["id"],
                            input_revision=body["source_context"]["expected_input_revision"] + 1,
                            base_preview_id=old["id"], base_input_revision=old["input_revision"],
                            source_commit_id=old["source_commit_id"], change=plan["change"], summary=plan["summary"])
        assert get(root)["current_attempt_id"] == aid and get(root)["state"] == "idle"
        expect(article).to_contain_text("修订 1")
        expect(button(article, CONFIRM)).to_be_enabled(timeout=10_000)
        expect(button(page, CONFIRM)).to_have_count(1)
        return article, f"{root}/attempts/{aid}/confirm-parameter", proposal, body, receipt

    def rejected(path, data, status, code, headers):
        response = page.request.post(path, data=data, headers=headers)
        assert response.status == status and response.json()["error"]["code"] == code, (response.status, response.text())

    for text in ("装配再留 26.01 mm", "装配再留 1.75 mm"):
        ask(text, "failed")
    ask("厚度再看看")
    ask("不要修改", "completed")
    for answer in ("确认", "同意", "5.75", "5.75 mm"):
        article, path, proposal, _, _ = ask(SUGGEST)
        expect(article).to_contain_text("thickness_mm = 5.75 mm")
        assert proposal["plan"]["change"] == dict(parameter_id="thickness_mm", operation="set", unit="mm",
                                                  current_value=4, operand=5.75, target_value=5.75)
        # A request lost before reaching the API cannot be reused once a new turn starts.
        page.route("**/confirm-parameter", lambda route: route.abort(), times=1)
        with page.expect_request(lambda r: r.url.endswith(path)) as dropped:
            button(article, CONFIRM).click()
        expect(article.get_by_role("alert")).to_contain_text("未收到确认回执")
        ask(answer, "failed")
        expect(button(page, CONFIRM)).to_have_count(0)
        headers = {k: dropped.value.headers[k] for k in ("x-provider-version", "x-workbench-access")}
        rejected(path, dropped.value.post_data_json, 409, "proposal_stale", headers)
    assert jobs(tmp) == before and snapshots(get, sid) == initial
    print("PASS over-limit and wrong ancestor, generic ask, bare confirmation, consent and number, stale clicks")

    article, path, proposal, original, receipt = ask(CHANGE)
    plan = proposal["plan"]
    question = plan["question_id"]
    assert plan["change"] == dict(parameter_id="thickness_mm", operation="increase", unit="mm",
                                  current_value=4, operand=1.75, target_value=5.75)
    expect(article).to_contain_text("从 4 mm 增加 1.75 mm 至 5.75 mm")
    open_history(page, latest)
    expect(button(article, CONFIRM)).to_have_count(0)
    expect(article).to_contain_text("请先打开修订 1")
    page.reload()
    open_history(page, old)
    count = len(posts)
    button(article, CONFIRM).click()
    expect(article.get_by_role("alert")).to_contain_text("解锁")
    assert len(posts) == count
    unlock(page, tmp)
    assert get(root + "/messages", original, extra=headers) == receipt and jobs(tmp) == before

    # The original question released the project. Its sibling can hold the
    # writer, and confirmation must not consume the plan until release.
    page.locator('.directory-project button[aria-label$="新建会话"]').click()
    sibling = click_post(page, page.get_by_role("dialog", name="新建会话"), "创建会话", members, 201).json()["session_id"]
    expect(button(page, CONFIRM)).to_have_count(0)
    _, other = composer_send(page, sibling, COMPLETE)
    other_aid = other["source_dispatch"]["attempt_id"]
    assert get(members)["active_session_id"] == sibling
    page.locator(f'[data-session="{sid}"]').click()
    open_history(page, old)
    count = len(calls)
    busy = click_post(page, article, CONFIRM, path, 409)
    assert busy.json()["error"]["code"] == "project_busy" and get(root)["current_attempt_id"] == question
    expect(article.get_by_role("alert")).to_contain_text("占用此项目")
    data = busy.request.post_data_json
    assert data == dict(proposal_id=proposal["proposal_id"], submission_id=data["submission_id"],
                        expected_input_revision=plan["input_revision"], base_preview_id=old["id"],
                        source_commit_id=old["source_commit_id"])
    page.locator(f'[data-session="{sibling}"]').click()
    click_post(page, page, "取消排队", f"/v1/sessions/{sibling}/attempts/{other_aid}/stop")
    page.locator(f'[data-session="{sid}"]').click()
    open_history(page, old)
    assert get(members)["active_session_id"] is None
    state, waiting = get(root), jobs(tmp)
    assert len(waiting) == len(before) + 1
    rejected(path.replace(sid, sibling), data, 422, "invalid_reference", headers)
    rejected(path.replace(question, other_aid), data, 409, "proposal_stale", headers)
    rejected(path, data, 403, "provider_locked", {})
    rejected(path, data, 403, "provider_locked", {**headers, "x-workbench-access": "invalid"})
    for fault in (dict(proposal_id="0"*64), dict(base_preview_id=latest["id"]),
                  dict(source_commit_id=latest["source_commit_id"])):
        rejected(path, {**data, **fault}, 422, "invalid_reference", headers)
    rejected(path, {**data, "expected_input_revision": plan["input_revision"]-1}, 409, "revision_conflict", headers)
    for extra in (dict(target_value=31), dict(value=6), dict(unit="cm"), dict(operation="decrease"),
                  dict(current_value=5.25), dict(parameter_id="hole_diameter_mm"), dict(submission_id=""),
                  dict(submission_id="00000000-0000-0000-0000-000000000000"),
                  dict(change=plan["change"]), dict(source="unexpected")):
        rejected(path, {**data, **extra}, 422, "bad_input", headers)
    rejected(path, {**data, "source_commit_id": "a"*1025}, 413, "bad_input", headers)
    for raw in (json.dumps(list(data.values())), json.dumps(data)[:-1] + ',"proposal_id":"duplicate"}'):
        rejected(path, raw, 422, "bad_input", {**headers, "Content-Type": "application/json"})
    # Point the disposable archive's real pin at its newer child temporarily.
    # Matching request fields cannot authorize an unverified source tree.
    repo = tmp / "data/model-sources" / (old["model_uid"] + ".git")
    pin = repo / "refs/marker/previews" / old["id"]
    original_pin = pin.read_bytes()
    assert original_pin.decode().strip() == old["source_commit_id"]
    try:
        pin.write_text(latest["source_commit_id"] + "\n")
        rejected(path, data, 503, "source_git_unavailable", headers)
    finally:
        pin.write_bytes(original_pin)
    assert get(root) == state and jobs(tmp) == waiting and len(calls) == count
    print("PASS selected history, locked tab, project busy, cross-session, forged ID, revision, commit, values and Git pin")

    # Fail the last write in the disposable DB. The job, new attempt, events,
    # session advance and consumption must all roll back together.
    baseline = get(root + "/events")
    workspaces = tmp / "data/workspaces" / sid
    existing = set(workspaces.iterdir())
    with storage(tmp) as db:
        db.execute("""CREATE TRIGGER reject_receipt BEFORE INSERT ON parameter_confirmations
                   BEGIN SELECT RAISE(ABORT,'fixture receipt failure'); END""")
    failed = click_post(page, article, CONFIRM, path, 500)
    retry = failed.request.post_data_json
    expect(article.get_by_role("alert")).to_contain_text("未收到确认回执")
    assert get(root) == state and jobs(tmp) == waiting and get(root + "/events") == baseline
    assert set(workspaces.iterdir()) == existing
    assert get("/v1/attempts/" + question)["parameter_proposal"] == proposal
    with storage(tmp) as db:
        assert db.execute("SELECT count(*) FROM parameter_confirmations").fetchone() == (0,)
        db.execute("DROP TRIGGER reject_receipt")

    draft = page.get_by_role("textbox", name="对话草稿", exact=True)
    draft.fill("下一轮未发送的输入")
    posted = len(posts)
    replies = []
    page.route("**/confirm-parameter", lambda route: race_and_drop(route, replies), times=1)
    with page.expect_request(lambda r: r.url.endswith(path)) as pressed:
        button(article, CONFIRM).dblclick()
    expect(button(article, "取消排队")).to_be_enabled(timeout=12_000)
    assert posts[posted:] == [url + path] and pressed.value.post_data_json == retry
    assert sorted(status for status, _ in replies) == [200]*7 + [201]
    accepted = replies[0][1]
    assert all(saved == accepted for _, saved in replies)
    aid = accepted["attempt_id"]
    assert accepted == dict(status="accepted", session_id=sid, question_id=question, input_revision=plan["input_revision"]+1,
                            attempt_id=aid, proposal_id=proposal["proposal_id"], submission_id=retry["submission_id"],
                            base_preview_id=old["id"], source_commit_id=old["source_commit_id"])
    assert jobs(tmp) == waiting + [(aid, "queued")] and get(members)["active_session_id"] == sid
    assert get(path, retry, extra=headers) == accepted and get(root + "/messages", original, extra=headers) == receipt
    rejected(path, {**retry, "submission_id": str(uuid4())}, 409, "proposal_consumed", headers)
    rejected(path, {**retry, "source_commit_id": latest["source_commit_id"]}, 422, "invalid_reference", headers)
    rejected(path.replace(sid, sibling), retry, 422, "invalid_reference", headers)
    assert not get("/v1/attempts/" + question)["parameter_proposal"]["can_confirm"]
    build = get("/v1/attempts/" + aid)
    assert build["source_dialogue"] == dict(confirmation_of=question, proposal_id=proposal["proposal_id"],
                                             message_id=receipt["id"])
    assert json.loads(build["goal"])["parameter"] == SET["edit"]
    assert get(root)["current_preview_id"] == latest["id"] and len(calls) == count
    page.reload()
    expect(button(article, "取消排队")).to_be_enabled()
    expect(button(page, CONFIRM)).to_have_count(0)
    expect(draft).to_have_value("下一轮未发送的输入")
    assert len(calls) == count
    print("PASS receipt rollback, stable UUID, double-click, 1×201 + 7×200, lost acknowledgement and reload", aid)

    with worker(bins, tmp, url) as proc:
        settled(proc, tmp, aid)
    article.locator("button.preview-card").click(timeout=30_000)
    expect(article.get_by_role("status")).to_have_text("建模完成", timeout=12_000)
    assert get(members)["active_session_id"] is None
    assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == [before[0][0], before[1][0], aid]
    assert not (tmp / "worker/attempts" / other_aid).exists()
    after = snapshots(get, sid)
    assert after[:2] == initial and len(after) == 3 and after[-1][0]["attempt_id"] == aid
    assert [download_archive(page, p)[1] for p in (old, latest)] == archives
    verify(tmp, get, page, old, archives[0], after[-1][0], 5.75)
    assert len(calls) == count and get(path, retry, extra=headers) == accepted
    with storage(tmp) as db:
        assert db.execute("SELECT count(*) FROM parameter_confirmations").fetchone() == (1,)
        for table in ("parameter_proposals", "parameter_confirmations"):
            assert_immutable(db, table, proposal["proposal_id"])
        assert db.execute("SELECT kind FROM remote_worker_jobs WHERE attempt_id=?", [aid]).fetchone() == ("washer_hole",)
        assert db.execute("SELECT journal_id FROM remote_worker_reservations WHERE attempt_id=?", [aid]).fetchone()[0]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    unlock(page, tmp)
    open_history(page, old)
    direct, direct_path, direct_proposal, _, _ = ask(SUGGEST)
    count = len(calls)
    reused = dict(retry, proposal_id=direct_proposal["proposal_id"],
                  expected_input_revision=direct_proposal["plan"]["input_revision"])
    rejected(direct_path, reused, 409, "submission_conflict", headers)
    two_tabs(browser, tmp, get, url, page, old, direct, direct_path, direct_proposal)
    assert len(calls) == count and snapshots(get, sid) == after

    # A second legal parameter and the opposite operation use the same button.
    open_history(page, old)
    bore, bore_path, bore_proposal, _, _ = ask(DIAMETER)
    expect(bore).to_contain_text("从 8 mm 减少 0.25 mm 至 7.75 mm")
    assert bore_proposal["plan"]["change"] == dict(parameter_id="hole_diameter_mm", operation="decrease",
                                                   current_value=8, operand=0.25, target_value=7.75, unit="mm")
    count = len(calls)
    approval = click_post(page, bore, CONFIRM, bore_path, 201)
    second = approval.json()["attempt_id"]
    with worker(bins, tmp, url) as proc:
        settled(proc, tmp, second)
    bore.locator("button.preview-card").click(timeout=30_000)
    all_versions = snapshots(get, sid)
    assert all_versions[:-1] == after and all_versions[-1][0]["attempt_id"] == second
    verify_diameter(page, tmp, all_versions[-1], old, archives[0])
    assert len(calls) == count and get(bore_path, approval.request.post_data_json) == approval.json()
    assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == [before[0][0], before[1][0], aid, second]

    # Re-saving even the same endpoint invalidates that pending plan. A new
    # configuration cannot grant permission to use the old decision.
    open_history(page, old)
    pending, pending_path, expired, _, _ = ask(CHANGE)
    count = len(calls)
    new_version = configure(page, endpoint + A)
    changed = click_post(page, pending, CONFIRM, pending_path, 409)
    assert changed.json()["error"]["code"] == "proposal_stale"
    rejected(pending_path, changed.request.post_data_json, 409, "provider_changed", headers)
    assert not get("/v1/attempts/" + expired["plan"]["question_id"])["parameter_proposal"]["can_confirm"]
    expect(button(pending, CONFIRM)).to_have_count(0)
    assert get(path, retry, extra=new_version) == accepted and len(calls) == count
    open_history(page, latest)
    _, cleared = composer_send(page, sid, "不要修改")
    wait_attempt(page, assert_dispatch(cleared, latest), "completed", timeout=10)
    expect(card(page, "不要修改").last.locator(".conversation-reply")).to_be_visible()
    open_history(page, old)
    last, last_path, live, _, _ = ask(CHANGE)
    page.route("**/confirm-parameter", lambda route: route.abort(), times=1)
    with page.expect_request(lambda r: r.url.endswith(last_path)) as unsent:
        button(last, CONFIRM).click()
    expect(last.get_by_role("alert")).to_contain_text("未收到确认回执")
    assert snapshots(get, sid) == all_versions
    with storage(tmp) as db:
        for table in ("model_approvals", "slice_jobs", "slice_confirmations", "print_queue", "local_releases"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    print("PASS immutable plan and receipt, database integrity, zero approvals, slices, prints or releases")
    print("PASS replaced configuration rejected both old and new settings, no model request at confirmation")
    assert not errors, errors
    page.close()
    return path, retry, accepted, last_path, unsent.value.post_data_json, live["plan"]["question_id"]


if __name__ == "__main__":
    bins, web, chromium = (Path(arg).resolve() for arg in sys.argv[1:])
    with TemporaryDirectory(prefix="marker-proposal-") as directory, sync_playwright() as pw:
        tmp = Path(directory).resolve()
        browser = pw.chromium.launch(executable_path=chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--disable-background-networking", "--disable-sync"])
        with loopback(tmp, fixture) as (endpoint, calls, _, _):
            with api(bins, web, tmp, endpoint + A) as (_, get, url):
                path, body, saved, last_path, unsent, question = check(browser, bins, tmp, get, url, endpoint, calls)
                before = jobs(tmp), len(calls)
            with api(bins, web, tmp) as (_, get, url):
                assert get(path, body) == saved and (jobs(tmp), len(calls)) == before
                assert not get("/v1/attempts/" + question)["parameter_proposal"]["can_confirm"]
                print("PASS durable receipt after restart without provider settings")
            with api(bins, web, tmp, endpoint + A) as (_, get, url):
                assert get(last_path, unsent, 409)["error"]["code"] == "proposal_stale"
                assert get(path, body) == saved and (jobs(tmp), len(calls)) == before
                print("PASS unconsumed proposal stays expired after provider restart")
        browser.close()

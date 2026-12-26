"""Two independent edits of the same historical washer in production Chromium.

python3 -B tests/worker_parameter_drafts_browser.py target/debug web/dist /usr/bin/chromium
"""
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from first_project_parameters_browser import cad, open_history
from message_source_dialogue_browser import download_archive
from project_sessions_http import snapshots
from single_host_deployment import record_web_crypto, secure_model
from worker_claim_recovery import events, jobs, local_page, lose_exchange, wait, worker
from worker_h2c_browser import button, click_post
from worker_model_job_browser import unlock
from worker_provider_followup import A, loopback
from worker_provider_parameter import COMPLETE, fixture, settled, verify
from worker_provider_recovery import api
from worker_saved_thickness_browser import seed


def check(browser, bins, tmp, get, url, endpoint, calls):
    sid, members = seed(browser, bins, tmp, get, url, endpoint)
    root = "/v1/sessions/" + sid
    path = root + "/parameter-edits"
    frozen = snapshots(get, sid)
    (old, _), (current, _) = frozen
    assert old["parameters"]["hole_diameter_mm"] == 8 and current["parameters"]["hole_diameter_mm"] == 8.8
    assert get(root)["current_preview_id"] == current["id"]
    page = local_page(browser, url)
    record_web_crypto(page.context)
    posts, errors = [], []
    page.on("request", lambda r: posts.append(urlsplit(r.url).path) if r.method == "POST" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto("/?session=" + sid)
    original = download_archive(page, old)
    panel = page.get_by_role("region", name="参数", exact=True)
    editor = panel.locator(".parameter-panel")
    field = panel.get_by_role("textbox", name="thickness_mm")

    def history():
        open_history(page, old)
        if not panel.count():
            cad.choose(page, "添加控件", "参数")
        expect(editor).to_have_attribute("data-parameter-preview", old["id"])
        expect(panel.get_by_text("4.00 mm", exact=True)).to_be_visible()
        expect(field).to_have_count(0)

    def check_model(preview, value, draft=None):
        expect(editor).to_have_attribute("data-parameter-preview", preview["id"], timeout=25_000)
        if draft:
            expect(editor).to_have_attribute("data-draft-id", draft)
        expect(field).to_have_value(str(value))
        expect(panel.get_by_role("textbox", name="hole_diameter_mm")).to_have_value("8")
        expect(panel.get_by_text(f"已应用 {preview['parameters']['thickness_mm']:.2f} mm", exact=True)).to_be_visible()
        glb = next(a for a in preview["snapshot"]["artifacts"] if a["name"] == "model.glb")
        secure_model(page, cad.focused(page), preview["id"], glb["sha256"])
        return editor.get_attribute("data-draft-id")

    def resume(number):
        return panel.get_by_role("button", name=re.compile(f"^继续草稿 {number} ·"))

    def tab(view):
        return page.locator(f'[role="tab"][aria-controls="viewer-{view}"]')

    def withdraw(attempt):
        stop = f"{root}/attempts/{attempt}/stop"
        result = click_post(page, page, "取消排队", stop).json()
        assert result["attempt_id"] == attempt and result["status"] == "cancelled"
        expect(button(page, "取消排队")).to_have_count(0)
        assert get(members)["active_session_id"] is None and snapshots(get, sid) == after
        assert not (tmp / "worker/attempts" / attempt).exists()

    def edit(base, value, action=None):
        revision = get(root)["input_revision"]
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(path)) as received:
            if action:
                action.click()
            else:
                field.fill(str(value))
        response = received.value
        assert response.status == 201, response.text()
        job = response.json()
        assert response.request.post_data_json == dict(submission_id=job["submission_id"],
                                                       expected_input_revision=revision, base_preview_id=base["id"],
                                                       parameter=dict(parameter_id="thickness_mm", value=value))
        assert job["base_preview_id"] == base["id"] and job["input_revision"] == revision + 1
        return job["id"]

    def sole_parent(child, base):
        repo = tmp / "data/model-sources" / (child["model_uid"] + ".git")
        lineage = subprocess.check_output(["git", "-C", repo, "rev-list", "--parents", "-1",
                                           child["source_commit_id"]], text=True).split()
        assert lineage == [child["source_commit_id"], base["source_commit_id"]]

    def build(value, draft, background=None):
        with worker(bins, tmp, url) as proc:
            attempt = edit(old, value)
            if background:
                tab(first).click()
            settled(proc, tmp, attempt)
        child = get(root + "/previews")[-1]
        assert child["attempt_id"] == attempt and get(root)["current_preview_id"] == child["id"]
        if background:
            check_model(background, 5.4, first)
            tab(draft).click()
        check_model(child, value, draft)
        expect(panel.locator(".parameter-source")).to_contain_text("源自修订 1")
        verify(tmp, get, page, old, original[1], child, value)
        sole_parent(child, old)
        assert download_archive(page, old) == original
        print("PASS", value, "mm attempt", attempt, "preview", child["id"], "from", old["id"])
        return child

    history()
    assert posts == [root + "/feedback-actions"]
    posts.clear()
    before = get(root)
    button(panel, "打开参数草稿").click()
    first = check_model(old, 4)
    assert first == "parameters-" + old["id"]
    assert not posts and get(root) == before
    a = build(5.4, first)
    assert posts == [path]
    history()
    expect(resume(1)).to_contain_text("厚 5.4 mm")
    posts.clear()
    before = get(root)
    button(panel, "从修订 1 另开草稿").click()
    second = check_model(old, 4)
    assert second and second != first
    field.fill("4.")
    page.reload()
    check_model(old, "4.", second)
    expect(panel.get_by_role("alert")).to_have_count(0)
    assert not posts and get(root) == before and len(jobs(tmp)) == 3
    b = build(5.6, second, background=a)
    assert posts == [path]
    assert a["source_commit_id"] != b["source_commit_id"]
    assert len(calls) == 1 and len(jobs(tmp)) == 4
    after = snapshots(get, sid)
    assert after[:2] == frozen and [row[0] for row in after[2:]] == [a, b]
    print("PASS two direct children of", old["id"], "in", sid, "and unchanged archive", original[0]["manifest.json"])

    history()
    expect(resume(1)).to_contain_text("厚 5.4 mm")
    expect(resume(2)).to_contain_text("厚 5.6 mm")
    posts.clear()
    resume(1).click()
    check_model(a, 5.4, first)
    assert not posts and get(root)["current_preview_id"] == b["id"]

    # Each input stays with its own draft across reload, even before debounce.
    field.fill("5.45")
    page.reload()
    check_model(a, 5.45, first)
    expect(button(panel, "重试重建")).to_be_enabled()
    tab(second).click()
    check_model(b, 5.6, second)
    field.fill("31")
    expect(field).to_have_attribute("aria-invalid", "true")
    page.reload()
    check_model(b, 31, second)
    expect(field).to_have_attribute("aria-invalid", "true")
    expect(button(panel, "重试重建")).to_have_count(0)
    button(page, "关闭标签 参数草稿 1").click()
    expect(tab(first)).to_have_count(0)
    tab("model-" + old["id"]).click()
    expect(resume(1)).to_contain_text("未应用")
    expect(resume(2)).to_contain_text("未应用")
    resume(1).press("Enter")
    check_model(a, 5.45, first)
    # Hold the preflight read until the user switches away and back. The
    # response must not submit a hidden edit or re-arm its previous timer.
    def hold_retry():
        # Start just after a normal poll to intercept the retry's own read.
        def session_read(r):
            return r.method == "GET" and r.url.endswith(root)

        with page.expect_response(lambda r: session_read(r.request)):
            pass
        held = []
        page.route("**" + root, lambda route: held.append(route), times=1)
        with page.expect_request(session_read):
            button(panel, "重试重建").click()
        route, = held
        return route, route.fetch()

    route, response = hold_retry()
    tab(second).click()
    check_model(b, 31, second)
    tab(first).click()
    expect(panel.get_by_role("alert")).to_contain_text("输入未提交")
    route.fulfill(response=response)
    check_model(a, 5.45, first)
    assert not posts and snapshots(get, sid) == after

    # Restore on A must target A's applied 5.4, even while B is current.
    undo = edit(a, 4, button(panel, "还原 thickness_mm"))
    assert get(members)["active_session_id"] == sid
    expect(button(page, "取消排队")).to_be_enabled(timeout=15_000)
    tab(second).click()
    check_model(b, 31, second)
    field.fill("5.7")
    expect(panel.get_by_role("alert")).to_contain_text("此会话正在处理另一项工作")
    assert posts == [path] and len(jobs(tmp)) == 5
    page.locator('.directory-project button[aria-label$="新建会话"]').click()
    dialog = page.get_by_role("dialog", name="新建会话")
    sibling = click_post(page, dialog, "创建会话", members, 201).json()["session_id"]
    expect(page.get_by_text("暂无对话记录", exact=True)).to_be_visible()
    expect(editor).to_have_count(0)
    unlock(page, tmp)
    page.get_by_role("textbox", name="对话草稿").fill(COMPLETE)
    other = f"/v1/sessions/{sibling}/messages"
    conflict = click_post(page, page, "发送消息", other, 409).json()["error"]
    assert conflict["code"] == "project_busy" and conflict["active_session_id"] == sid
    assert get(other) == [] and len(calls) == 1
    posts.clear()
    page.locator(f'[data-session="{sid}"]').click()
    check_model(b, 5.7, second)
    page.reload()
    check_model(b, 5.7, second)
    expect(button(panel, "重试重建")).to_be_enabled()
    assert not posts and get(root)["current_attempt_id"] == undo
    # A must process its own cancellation while B's preflight is still in
    # flight. Releasing B's stale response cannot send another request.
    route, response = hold_retry()
    assert response.json()["current_attempt_id"] == undo
    withdraw(undo)
    check_model(b, 5.7, second)
    tab(first).click()
    check_model(a, 5.4, first)
    expect(panel.get_by_role("alert")).to_have_count(0)
    route.fulfill(response=response)
    assert posts == [f"{root}/attempts/{undo}/stop"]
    print("PASS unsent inputs, project lock, sibling isolation and withdrawn restore", undo)

    # Fail B after real CAD but before the preview is published. Reconciliation
    # must retain B's input, and neither the error nor a retry may rebind A.
    tab(second).click()
    failed = edit(b, 5.7, button(panel, "重试重建"))
    tab(first).click()
    lose_exchange(bins, tmp, url, f"/v1/attempts/{failed}/previews", before=True)
    with worker(bins, tmp, url) as proc:
        wait(proc, lambda: (failed, "settled") in jobs(tmp))
    assert get("/v1/attempts/" + failed)["state"] == "failed" and snapshots(get, sid) == after
    check_model(a, 5.4, first)
    expect(panel.get_by_role("alert")).to_have_count(0)
    tab(second).click()
    expect(panel.get_by_role("alert")).to_contain_text("CAD 重建失败", timeout=15_000)
    check_model(b, 5.7, second)
    retried = edit(b, 5.7, button(panel, "重试重建"))
    withdraw(retried)
    check_model(b, 5.6, second)
    assert len(calls) == 1 and len(jobs(tmp)) == 7
    assert [event["attempt_id"] for event in events(tmp) if event["event"] == "cad_started"] == [
        old["attempt_id"], current["attempt_id"], a["attempt_id"], b["attempt_id"], failed]
    assert download_archive(page, old) == original
    print("PASS isolated failure and explicit retry with no fallback", failed, retried)

    # Actually apply the restore on A while B stays visible. A gets a new
    # child of 5.4, with the original geometry. Neither old candidate moves.
    tab(first).click()
    check_model(a, 5.4, first)
    posts.clear()
    restore = edit(a, 4, button(panel, "还原 thickness_mm"))
    tab(second).click()
    with worker(bins, tmp, url) as proc:
        settled(proc, tmp, restore)
    check_model(b, 5.6, second)
    restored = get(root + "/previews")[-1]
    assert restored["attempt_id"] == restore and restored["base_preview_id"] == a["id"]
    assert restored["parameters"] == old["parameters"]
    sole_parent(restored, a)
    assert download_archive(page, restored)[1]["model.brep"] == original[1]["model.brep"]
    tab(first).click()
    check_model(restored, 4, first)
    assert posts == [path] and len(calls) == 1 and download_archive(page, old) == original
    updated = snapshots(get, sid)
    assert updated[:-1] == after and updated[-1][0] == restored
    print("PASS 5.4 -> 4 restore with unchanged 5.6 sibling", restored["source_commit_id"])

    # Open two more drafts without editing. Both begin with the archive's own
    # camera and section. Leaving one flipped must not flip the next draft.
    history()
    model = "model-" + old["id"]
    button(cad.focused(page), "适合窗口").click()

    def pose(view):
        return page.evaluate("id => JSON.parse(localStorage.getItem('marker-workbench/views-v1'))[id].pose", view)

    original_pose = pose(model)
    assert original_pose and len(original_pose["position"]) == 3
    cad.choose(page, "剖面", "新建切面")
    coordinates = page.get_by_label("坐标与角度", exact=True)
    button(coordinates, "XY").click()
    cad.field(coordinates, "锚点 Z（mm）", 2)
    button(coordinates, "完成").click()
    section = cad.response_to(page, "section", lambda: cad.choose(page, "剖面", "打开剖面"))
    assert section["identity"] == old["cad_identity"] and section["plane"]["origin"] == [0, 0, 2]
    tab(model).click()
    before = get(root)
    posts.clear()

    def fresh_with_cut():
        button(panel, "从修订 1 另开草稿").click()
        draft = check_model(old, 4)
        assert pose(draft) == original_pose
        drawing = cad.drawing(page)
        expect(drawing).to_have_attribute("data-section-digest", section["brep"]["sha256"], timeout=25_000)
        expect(drawing).to_have_attribute("data-observation-flipped", "false")
        expect(drawing).to_have_attribute("data-preview-id", old["id"])
        return draft, drawing.get_attribute("data-section-id")

    third, cut = fresh_with_cut()
    button(cad.focused(page), "顶视图").click()
    top = pose(third)
    assert top != original_pose
    button(page, "翻转剖面观察方向").click()
    expect(cad.drawing(page)).to_have_attribute("data-observation-flipped", "true")
    tab(model).click()
    fourth, other_cut = fresh_with_cut()
    assert len({first, second, third, fourth}) == 4
    assert len({section["section_id"], cut, other_cut}) == 3
    tab(model).click()
    resume(3).click()
    check_model(old, 4, third)
    expect(cad.drawing(page)).to_have_attribute("data-section-id", cut, timeout=25_000)
    expect(cad.drawing(page)).to_have_attribute("data-observation-flipped", "true")
    assert pose(third) == top and pose(model) == pose(fourth) == original_pose
    assert posts and set(posts) == {f"/v1/previews/{old['id']}/cad-review"}
    assert get(root) == before and snapshots(get, sid) == updated and len(jobs(tmp)) == 8
    print("PASS independent cameras, exact cut owners and directions with only read-only section queries")
    assert not errors, errors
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

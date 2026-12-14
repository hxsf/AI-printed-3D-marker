#!/usr/bin/env python3
"""Real Chromium against an isolated, freshly seeded public A/B stack. Writes test projects."""
import argparse
import hashlib
from datetime import datetime
from importlib import import_module
import json
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright

cad = import_module("check-cad-review")
button = cad.button
sibling_name = "安装孔方案讨论与不同支撑位置的第二组验证"
note = "仅记录这一组会话的装配意见"
original_draft = "原会话的草稿"


def api(page, path, body=None):
    response = page.request.get(path) if body is None else page.request.post(path, data=body)
    assert response.ok, (path, response.status, response.text()[:240])
    return response.json()


def posted(page, path, click, status=201):
    with page.expect_response(lambda r: r.request.method == "POST" and urlsplit(r.url).path == path) as reply:
        click()
    result = reply.value
    assert result.status == status, (path, result.status, result.text()[:240])
    return result.json()


def capture(page, output, name):
    if output:
        page.screenshot(path=output / f"{name}.png")


def row(page, sid):
    return page.locator(f'.directory-session[data-session="{sid}"]')


def select(page, sid, project=None):
    entry = row(page, sid)
    pid = project["project_id"] if project else "unassigned"
    name = project["name"] if project else "未归属会话"
    group = button(page.locator(f'[data-project="{pid}"] .directory-project'), name)
    if group.get_attribute("aria-expanded") == "false":
        group.click()
    entry.click()
    expect(entry).to_have_attribute("aria-current", "page")
    expect(page.get_by_label("对话草稿")).to_be_enabled()
    assert parse_qs(urlsplit(page.url).query)["session"] == [sid]


def chrome_layout(page, sid, a, output):
    toggle = page.locator(".project-header #project-toggle")
    dock = page.locator(".project-dock")
    center = page.locator(".dock-center")
    chat = page.get_by_label("对话草稿")
    expect(page.get_by_role("button", name=re.compile("项目与会话$"))).to_have_count(1)
    expect(toggle).to_be_visible()
    assert toggle.bounding_box()["x"] < page.locator("h1").bounding_box()["x"]
    assert dock.bounding_box()["x"] == page.locator(".rail-left").bounding_box()["width"]
    assert dock.bounding_box()["x"] < chat.bounding_box()["x"] < center.bounding_box()["x"]
    stamp = row(page, sid).locator("time")
    utc = stamp.get_attribute("datetime")
    local = datetime.fromisoformat(utc.replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Shanghai"))
    if local.date() == datetime.now(local.tzinfo).date():
        expect(stamp).to_have_text(local.strftime("%H:%M"))
    expect(stamp).to_have_attribute("title", re.compile(local.strftime("%H:%M:%S")))
    model_id = "model-" + a["id"]
    model = page.locator("#viewer-" + model_id)
    cad.focus_model(page, cad.A)
    button(model, "顶视图").click()
    cut = cad.open_cut(page, 1, "XY", [0, 0, 3], source=cad.A)
    svg = page.get_by_label("精确 CAD 剖面图", exact=True)
    expect(svg).to_have_attribute("data-section-digest", cut["brep"]["sha256"])
    chat.fill(original_draft)
    canvas = model.locator(".model-canvas canvas")
    keep = [(node, node.element_handle()) for node in (canvas, svg, chat)]

    def pose():
        return page.evaluate("id => JSON.parse(localStorage.getItem('marker-workbench/views-v1'))[id].pose", model_id)

    saved = pose()
    assert saved and len(saved["position"]) == 3
    axes = model.locator(".orientation-axes").inner_html()
    wide = center.bounding_box()["width"]
    width = dock.bounding_box()["width"]
    capture(page, output, "01-expanded")
    toggle.click()
    expect(dock).to_have_count(0)
    hidden = center.bounding_box()["width"]
    assert abs(hidden - wide - width) < 1, (wide, hidden, width)
    capture(page, output, "02-hidden")
    toggle.press("Enter")
    expect(dock).to_be_visible()
    handle = dock.get_by_role("separator", name="调整项目栏宽度")
    box = handle.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + 30
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 42, y, steps=5)
    page.mouse.up()
    dragged = dock.bounding_box()["width"]
    assert abs(dragged - width - 42) < 2, (dragged, width)
    handle.press("ArrowLeft")
    assert dock.bounding_box()["width"] == dragged - 16
    page.set_viewport_size({"width": 810, "height": 780})
    expect(dock).to_have_count(0)
    narrow = center.bounding_box()["width"]
    toggle.press("Enter")
    expect(dock).to_be_visible()
    assert center.bounding_box()["width"] == narrow
    assert dock.bounding_box()["x"] == page.locator(".rail-left").bounding_box()["width"]
    capture(page, output, "03-overlay")
    row(page, sid).press("Escape")
    expect(dock).to_have_count(0)
    expect(toggle).to_be_focused()
    page.set_viewport_size({"width": 1440, "height": 900})
    expect(dock).to_be_visible()
    for node, handle in keep:
        assert node.evaluate("(el, old) => el === old", handle), str(node)
    assert pose() == saved and model.locator(".orientation-axes").inner_html() == axes
    expect(svg).to_have_attribute("data-section-digest", cut["brep"]["sha256"])
    expect(chat).to_have_value(original_draft)
    page.reload()
    expect(svg).to_have_attribute("data-section-digest", cut["brep"]["sha256"], timeout=25000)
    assert pose() == saved and dock.bounding_box()["width"] == dragged - 16
    expect(chat).to_have_value(original_draft)
    print("PASS independent dock, live section, camera, draft, keyboard, resize, refresh",
          dict(wide=wide, hidden=hidden, dock=width, dragged=dragged, narrow=narrow, local=stamp.inner_text(),
               section=cut["brep"]["sha256"], pose=saved))


def empty(page, sid):
    path = "/v1/sessions/" + sid
    state = api(page, path)
    assert not state["current_preview_id"] and not state["current_attempt_id"] and state["input_revision"] == 0
    for suffix in ("/previews", "/messages", "/events"):
        assert api(page, path + suffix) == []


def retry_cad(page, path, members, project, sibling, b, edits, panel, output):
    run = posted(page, path + "/parameter-edits", button(panel, "重试重建").click)
    assert run["base_preview_id"] == b["id"] and len(edits) == 2 and edits[0] == edits[1]
    button(page, "项目版本历史").click()
    history = page.get_by_role("region", name="项目版本历史", exact=True)
    button(history, "打开预览 初版 · 沉头孔").click()
    expect(history.locator(".history-item").first).to_be_visible()
    select(page, sibling, project)
    expect(page.get_by_text(note, exact=True).first).to_be_visible()
    expect(history.locator(".history-item")).to_have_count(0)
    assert api(page, members)["active_session_id"] == project["default_session_id"]
    assert api(page, "/v1/attempts/" + run["id"])["state"] == "running"
    print("PASS history open and sibling selected while active", run["id"])
    capture(page, output, "05-switch-running")
    end = time.monotonic() + 150
    while time.monotonic() < end:
        status = api(page, "/v1/attempts/" + run["id"])
        assert status["state"] in ("running", "completed"), status
        if status["state"] == "completed" and api(page, members)["active_session_id"] is None:
            break
        page.wait_for_timeout(250)
    else:
        raise TimeoutError("worker did not settle")
    select(page, project["default_session_id"], project)
    expect(history.locator(".history-item")).to_have_count(3, timeout=20000)
    _, _, c = api(page, path + "/previews")
    assert c["base_preview_id"] == b["id"] and c["attempt_id"] == run["id"]
    assert c["parameters"]["edited_recess_depth_mm"] == 2.4
    version = api(page, f"/v1/previews/{c['id']}/source-version")["source"]
    assert version["parent_commit_id"] == b["source_commit_id"] and len(edits) == 2
    button(page, "项目版本历史").click()
    print("PASS manual retry, history and switch during single real Worker run", run["id"], c["id"], version["source_commit_id"])


def scenario(page, args):
    # Never run the writing phase against an existing workbench.
    projects = api(page, "/v1/projects")
    assert len(projects["items"]) == 1 and projects["next_before"] is None
    project = projects["items"][0]
    assert project["name"] == "风扇座样件" and not api(page, "/v1/unassigned-sessions")["items"]
    pid, sid = project["project_id"], project["default_session_id"]
    path = "/v1/sessions/" + sid
    members = f"/v1/projects/{pid}/sessions"
    a, b = api(page, path + "/previews")
    assert len(api(page, members)["items"]) == 1 and not api(page, path + "/messages")
    assert api(page, "/workbench-sessions.json")["sessions"][0]["id"] == sid
    page.goto("/")
    expect(row(page, sid)).to_have_attribute("aria-current", "page")
    chrome_layout(page, sid, a, args.output)


    chat = page.get_by_label("对话草稿")
    group = button(page.locator(".directory-project"), project["name"])
    group.click()
    expect(row(page, sid)).to_have_count(0)
    create = button(page, f"在「{project['name']}」中新建会话")
    create.press("Enter")
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("会话名称").fill(sibling_name)
    child = posted(page, members, button(dialog, "创建会话").click)
    sibling = child["session_id"]
    assert sibling != sid and child["project_id"] == pid and child["name"] == sibling_name
    expect(row(page, sibling)).to_have_attribute("aria-current", "page")
    expect(row(page, sibling)).to_have_attribute("title", sibling_name)
    expect(chat).to_be_enabled()
    expect(chat).to_have_value("")
    expect(page.locator(".model-canvas")).to_have_count(0)
    empty(page, sibling)
    chat.fill(note)
    posted(page, "/v1/sessions/" + sibling + "/messages", button(page, "发送消息").click)
    changed = api(page, members + "/" + sibling)
    assert changed["last_active_at"] > child["last_active_at"]
    expect(row(page, sibling).locator("time")).to_have_attribute("datetime", changed["last_active_at"], timeout=9000)
    select(page, sid, project)
    expect(chat).to_have_value(original_draft)
    expect(page.get_by_label("精确 CAD 剖面图", exact=True)).to_be_visible(timeout=25000)
    print("PASS keyboard creation, session isolation, persisted message and active time", child, changed)
    edits = []
    page.on("request", lambda r: edits.append(r.post_data_json) if r.url.endswith("/parameter-edits") else None)
    button(page.get_by_role("region", name="对话", exact=True), "打开预览 修订版 · 平底沉孔").click()
    button(page, "添加控件").click()
    button(page, "参数").click()
    panel = page.get_by_role("region", name="参数", exact=True)
    button(panel, "打开参数草稿").click()
    field = panel.get_by_role("textbox", name="孔深")
    expect(field).to_have_value("1.8")
    field.fill("2.2")
    row(page, sibling).click()
    expect(page.get_by_text(note, exact=True).first).to_be_visible()
    select(page, sid, project)
    expect(field).to_have_value("2.2")
    expect(panel.get_by_role("alert")).to_contain_text("输入未提交")
    assert not edits
    # The empty sibling cannot launch a CAD edit. Use a real generic attempt
    # to hold its project lock, then exercise the visible parameter control.
    held = api(page, "/v1/sessions/" + sibling + "/attempts",
               {"expected_input_revision": 0, "base_preview_id": None, "goal": "project admission test"})
    original = api(page, path)
    events = api(page, path + "/events")
    try:
        busy = posted(page, path + "/parameter-edits", lambda: field.fill("2.4"), 409)["error"]
        assert busy["code"] == "project_busy" and busy["active_session_id"] == sibling
        expect(panel.get_by_role("alert")).to_contain_text(sibling_name)
        expect(panel.get_by_role("alert")).to_contain_text("未排队")
        expect(row(page, sibling).get_by_role("status")).to_be_visible(timeout=9000)
        capture(page, args.output, "04-busy")
        select(page, sibling, project)
        expect(page.get_by_text(note, exact=True).first).to_be_visible()
        select(page, sid, project)
        expect(field).to_have_value("2.4")
        assert api(page, path) == original and api(page, path + "/events") == events
    finally:
        api(page, "/v1/attempts/" + held["id"] + "/finish",
            {"input_revision": held["input_revision"], "outcome": "failed"})
    expect(row(page, sibling).get_by_role("status")).to_have_count(0, timeout=9000)
    page.reload()
    expect(field).to_have_value("2.4", timeout=20000)
    expect(panel.get_by_role("alert")).to_contain_text("上次输入尚未应用")
    assert len(edits) == 1 and api(page, path) == original and api(page, path + "/events") == events
    print("PASS switched before debounce, 409 shows owner, input retained, no queue", busy, edits)
    if args.worker:
        retry_cad(page, path, members, project, sibling, b, edits, panel, args.output)
    assert api(page, path + "/previews")[:2] == [a, b]


    frozen = create_project(page, "指定旧版 A", "归档核对", a)
    assert frozen["start"] == {"kind": "archive", "source_project_id": pid, "source_session_id": sid,
                               "source_commit_id": a["source_commit_id"], "preview_id": a["id"],
                               "manifest_sha256": a["snapshot"]["manifest_sha256"]}
    empty(page, frozen["default_session_id"])
    verify_archive(page, a)
    capture(page, args.output, "06-frozen")
    blank = create_project(page, "全新设计", "尺寸讨论")
    assert blank["start"] == {"kind": "blank"}
    assert blank["project_id"] not in (pid, frozen["project_id"])
    empty(page, blank["default_session_id"])
    expect(page.locator(".model-canvas")).to_have_count(0)
    expect(page.get_by_text("此会话暂无模型", exact=True)).to_be_visible()
    expect(chat).to_have_value("")
    capture(page, args.output, "07-blank")
    print("PASS explicit read-only A, independent blank project", frozen, blank)
    legacy = api(page, "/v1/sessions", {})["id"]
    page.reload()
    expect(row(page, blank["default_session_id"])).to_have_attribute("aria-current", "page")
    select(page, legacy)
    assert "project" not in parse_qs(urlsplit(page.url).query)
    page.reload()
    expect(row(page, legacy)).to_have_attribute("aria-current", "page")
    expect(chat).to_be_enabled()
    select(page, sibling, project)
    expect(page.get_by_text(note, exact=True).first).to_be_visible()
    page.goto("/")
    expect(row(page, sibling)).to_have_attribute("aria-current", "page")
    expect(page.get_by_text(note, exact=True).first).to_be_visible()
    select(page, sid, project)
    expect(chat).to_have_value(original_draft)
    saved = dict(project=project, sibling=sibling, blank=blank, frozen=frozen, legacy=legacy,
                 rows=api(page, members), history=api(page, path + "/previews"))
    (args.output / "state.json").write_text(json.dumps(saved, ensure_ascii=False, indent=2))
    print("PASS unassigned legacy, direct reload, remembered selection, original draft", legacy)


def create_project(page, title, name, start=None):
    button(page, "新建项目").click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("项目名称").fill(title)
    dialog.get_by_label("首个会话名称").fill(name)
    if start:
        dialog.get_by_label("项目起点").select_option(start["id"])
        expect(dialog).to_contain_text(start["source_commit_id"][:10])
    project = posted(page, "/v1/projects", button(dialog, "创建项目").click)
    expect(page.locator("h1")).to_have_text(title)
    entry = row(page, project["default_session_id"])
    expect(entry).to_have_attribute("aria-current", "page")
    expect(entry).to_have_attribute("title", name)
    expect(page.get_by_label("对话草稿")).to_be_enabled()
    return project


def verify_archive(page, source):
    view = page.get_by_role("region", name="只读归档起点")
    expect(view).to_contain_text(source["source_commit_id"][:10])
    expect(view.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=20000)
    expect(view.locator(".model-canvas")).to_have_attribute("data-preview-id", source["id"])
    expect(page.locator(".model-mini .model-canvas")).to_have_attribute("data-preview-id", source["id"])
    assert view.locator(".model-canvas canvas").bounding_box()["height"] > 200
    axis = view.locator(".orientation-axes .axis-Z")
    expect(axis).to_have_attribute("opacity", "1")
    button(view, "顶视图").click()
    expect(axis).to_have_attribute("opacity", "0.3")
    expect(button(page, "打开参数草稿")).to_have_count(0)
    glb = next(x for x in source["snapshot"]["artifacts"] if x["name"] == "model.glb")
    data = page.request.get(glb["download_url"]).body()
    assert len(data) == glb["byte_length"] and hashlib.sha256(data).hexdigest() == glb["sha256"]
    print("PASS GLB", source["id"], len(data), glb["sha256"])


def reopen(page, output):
    saved = json.loads((output / "state.json").read_text())
    project, sid = saved["project"], saved["sibling"]
    root = "/v1/projects/" + project["project_id"]
    original = project["default_session_id"]
    page.goto(f"/?project={project['project_id']}&session={sid}")
    expect(row(page, sid)).to_have_attribute("aria-current", "page")
    expect(page.get_by_text(note, exact=True).first).to_be_visible()
    assert api(page, root + "/sessions") == saved["rows"]
    assert api(page, "/v1/sessions/" + original + "/previews") == saved["history"]
    for key in ("blank", "frozen"):
        entry = saved[key]
        assert api(page, "/v1/projects/" + entry["project_id"]) == entry
        select(page, entry["default_session_id"], entry)
        empty(page, entry["default_session_id"])
        if key == "blank":
            expect(page.locator(".model-canvas")).to_have_count(0)
        else:
            verify_archive(page, saved["history"][0])
    select(page, saved["legacy"])
    select(page, original, project)
    expect(page.locator(".viewer .model-stage")).to_have_attribute("data-state", "ready", timeout=20000)
    capture(page, output, "08-reopened")
    page.goto(f"/?session={sid}")
    expect(row(page, sid)).to_have_attribute("aria-current", "page")
    page.goto(f"/?project={saved['blank']['project_id']}&session={sid}")
    expect(page.get_by_text("找不到指定会话", exact=True)).to_be_visible()
    expect(page.locator(".directory-session[aria-current]")).to_have_count(0)
    expect(page.get_by_label("对话草稿")).to_be_disabled()
    print("PASS fresh context, scoped restoration, original history, old URL and wrong owner rejection")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--url", default="http://127.0.0.1:3000")
    cli.add_argument("--chromium", default="/usr/bin/chromium")
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--reopen", action="store_true", help="Read back the same stack after restart")
    cli.add_argument("--worker", action="store_true", help="Retry the denied edit once using the real Worker")
    args = cli.parse_args()
    assert urlsplit(args.url).hostname in {"localhost", "127.0.0.1", "::1"}
    args.output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        page = browser.new_page(base_url=args.url.rstrip("/"), viewport={"width": 1440, "height": 900},
                                timezone_id="Asia/Shanghai", locale="zh-CN")
        page.set_default_timeout(12000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        print("Chromium", browser.version, args.url)
        try:
            if args.reopen:
                reopen(page, args.output)
            else:
                scenario(page, args)
            assert not errors, errors
        except Exception:
            capture(page, args.output, "failure")
            print("ERRORS", errors, page.locator("body").inner_text()[:900])
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main()

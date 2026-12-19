"""Exercise the built composer against an isolated real API. Only the public A/B files are used."""
import argparse
from base64 import b64encode
from hashlib import sha256
from importlib import import_module
from pathlib import Path
import shutil
import sys
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
import http_contract as http
from cad_snapshot_contract import fixture_dir
from message_files_http import check_state

review = import_module("check-review")
button = review.button


def download(page, article, data, name):
    with page.expect_download() as event:
        article.get_by_role("button", name="下载附件 " + name, exact=True).click()
    assert event.value.path().read_bytes() == data
    assert event.value.suggested_filename == name


def check_names(c, page, binaries, previous):
    # Seed a real predecessor, then open only its stopped copy with the new API.
    project = c.request("POST", "/v1/projects", dict(submission_id=str(uuid4()), start={"kind": "blank"}), 201)
    pid, sid = project["project_id"], project["default_session_id"]
    root = f"/v1/sessions/{sid}"
    messages = root + "/messages"
    data = (fixture_dir("v1") / "model.step").read_bytes()
    digest = sha256(data).hexdigest()

    def put(fid, name=None, status=201):
        headers = {"Content-Type": "model/step", "X-Content-SHA256": digest}
        if name is not None:
            headers["X-File-Name-Base64"] = b64encode(name.encode()).decode()
        response = page.request.put(f"{c.url}{root}/message-files/{fid}", data=data, headers=headers)
        assert response.status == status
        return response.json()

    old, pending = put(str(uuid4())), put(str(uuid4()))
    legacy = dict(submission_id=str(uuid4()), text="", attachments=[], files=[old])
    history = [c.request("POST", messages, legacy, 201)]
    c.stop(c.api)
    backup = c.data_dir
    before = check_state(backup, previous)
    c.data_dir = shutil.copytree(backup, backup.parent / "copy")
    http.BIN_DIR = binaries
    c.start_api()
    assert check_state(c.data_dir, 22, migrated=True) == before
    assert c.request("POST", messages, legacy) == history[0]
    assert put(pending["file_id"], "not-retroactive.step", 200) == pending
    print("PASS copied v%d -> v22, original history, replay and pending receipt" % previous)

    page.set_default_timeout(12000)
    path = f"/?project={pid}&session={sid}"
    page.goto(c.url + path)
    names = ["Left hinge.step", "右侧 铰链.stp"]
    for name in names:
        with page.expect_file_chooser() as chooser:
            button(page, "添加文件").click()
        chooser.value.set_files(dict(name=name, buffer=data, mimeType="application/octet-stream"))
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(messages)) as res:
            button(page, "发送消息").click()
        assert res.value.status == 201
        accepted = res.value.json()
        file, = accepted["files"]
        assert file["display_name"] == name and file["sha256"] == digest
        assert put(file["file_id"], "renamed.step", 200) == file
        payload = res.value.request.post_data_json
        assert c.request("POST", messages, payload) == accepted
        c.reject("POST", messages, dict(payload, files=[dict(file, display_name="renamed.step")]),
                 "submission_conflict")
        history.append(accepted)
        expect(button(page, "下载附件 " + name)).to_be_visible()
    page.goto("about:blank")
    c.stop(c.api)
    c.start_api()
    page.goto(c.url + path)
    sent = page.get_by_role("article", name="已发送消息")
    expect(sent).to_have_count(3)
    for i, name in enumerate([f"STEP-{digest[:10]}.step", *names]):
        download(page, sent.nth(i), data, name)
    assert c.request("GET", messages) == history
    assert check_state(backup, previous) == before
    print("PASS restart, old fallback + distinct original downloads", names, len(data), digest)
    for unsafe in ("../x.step", "C:\\x.step", "line\r\n.step", "part\u202e.step", "file.py", "x"*251 + ".step"):
        assert "display_name" not in put(str(uuid4()), unsafe)
    maximum = "x"*250 + ".step"
    staged = put(str(uuid4()), maximum)
    assert staged["display_name"] == maximum and put(staged["file_id"], "new.step", 200) == staged
    c.reject("POST", messages, dict(legacy, submission_id=str(uuid4()), files=[dict(staged, display_name="new.step")]),
             "invalid_reference", 422)
    assert c.request("GET", messages) == history
    print("PASS bounded leaf names, pending replay, forged receipt rejected")


def check(c, page, output, *, session_undo=False):
    project = c.request("POST", "/v1/projects", dict(submission_id=str(uuid4()), name="风扇座",
                        start={"kind": "blank"}), 201)
    pid, sid = project["project_id"], project["default_session_id"]
    second = c.request("POST", f"/v1/projects/{pid}/sessions",
                       dict(submission_id=str(uuid4()), name="安装孔方案"), 201)["session_id"]
    root = f"/v1/sessions/{sid}"
    messages = root + "/messages"
    if not session_undo:
        attempt = c.start(c.request("GET", root), 0)
        preview = c.request("POST", f"/v1/attempts/{attempt['id']}/previews",
                            dict(c.preview_body(attempt), complete=True), 201)
        frozen = c.request("GET", root)
    a, b = [(fixture_dir(version) / "model.step").read_bytes() for version in ("v1", "v2")]
    assert a != b
    posts, puts, errors, held = [], [], [], []
    fault = None

    def watch(route):
        nonlocal fault
        req = route.request
        path = urlsplit(req.url).path
        assert "step-sessions" not in path
        if req.method == "PUT":
            puts.append(path)
            if fault == "hold":
                fault = None
                saved = route.fetch()
                assert saved.status == 201
                held.append((route, saved))
                return
            if fault == "fail":
                fault = None
                route.abort("failed")
                return
        if req.method == "POST" and path.endswith("/messages"):
            assert path == messages, path
            posts.append(req.post_data_json)
            if fault == "drop":
                fault = None
                accepted = route.fetch()
                assert accepted.status == 201
                route.abort("failed")
                return
        route.continue_()

    page.route("**/v1/**", watch)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_default_timeout(12000)
    page.goto(f"{c.url}/?project={pid}&session={sid}")
    text = page.get_by_label("对话草稿", exact=True)
    send = button(page, "发送消息")
    clip = button(page, "添加文件")
    sent = page.get_by_role("article", name="已发送消息")
    chip = page.locator(".compose-file")
    error = page.locator(".conversation-draft [role=alert]")

    def pick(name, data):
        with page.expect_file_chooser() as chooser:
            clip.click()
        chooser.value.set_files([] if not name else dict(name=name, buffer=data, mimeType="application/octet-stream"))

    def checked(name):
        return page.get_by_role("checkbox", name="附带文件 " + name, exact=True)

    def submit(status=201):
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(messages)) as res:
            button(page, "发送消息" if status == 201 else "重试上次发送").click()
        response = res.value
        assert response.status == status, response.text()
        return response.json()

    def switch(target):
        row = page.locator(f'.directory-session[data-session="{target}"]')
        row.click()
        expect(row).to_have_attribute("aria-current", "page")
        expect(text).to_be_enabled()

    if session_undo:
        # Both drafts are empty at the switch, so a reused textarea keeps its native undo stack.
        switch(second)
        pick("mount.step", b)
        text.press_sequentially("mount 3.2 mm")
        text.press("Control+a")
        text.press("Backspace")
        expect(text).to_have_value("")
        text.press("Control+z")
        expect(text).to_have_value("mount 3.2 mm")
        text.press("Control+Shift+z")
        expect(text).to_have_value("")
        switch(sid)
        pick("base.step", a)
        text.press("Control+z")
        expect(text).to_have_value("")
        expect(checked("base.step")).to_be_checked()
        if output:
            page.screenshot(path=output / "undo.png")
        receipt = submit()
        file, = receipt["files"]
        assert receipt["text"] == "" and file["session_id"] == sid and file["sha256"] == sha256(a).hexdigest()
        expect(sent).to_have_count(1)
        text.press("5")
        expect(text).to_have_value("5")
        text.press("Control+z")
        expect(text).to_have_value("")
        switch(second)
        text.press("Control+Shift+z")
        expect(text).to_have_value("")
        expect(checked("mount.step")).to_be_checked()
        assert c.request("GET", messages) == [receipt]
        assert c.request("GET", f"/v1/sessions/{second}/messages") == []
        assert not errors, errors
        print("PASS native undo/redo scoped to session, file-only message and sibling selection", receipt["id"])
        return

    review.model_ready(page)
    expect(send).to_be_disabled()
    pick("", b"")
    expect(chip).to_have_count(0)
    pick("fan-seat.step", a)
    expect(checked("fan-seat.step")).to_be_checked()
    pick("", b"")
    expect(checked("fan-seat.step")).to_be_checked()
    checked("fan-seat.step").uncheck()
    expect(send).to_be_disabled()
    checked("fan-seat.step").check()
    button(page, "移除文件 fan-seat.step").click()
    expect(send).to_be_disabled()
    text.fill("看一下这个文件")
    for name, data, detail in (("wrong.txt", a, "请选择 STEP"), ("large.step", b"x"*(1024*1024 + 1), "1 MiB")):
        pick(name, data)
        expect(error).to_contain_text(detail)
        expect(text).to_have_value("看一下这个文件")
        expect(send).to_be_disabled()
    pick("fan-seat.step", a)
    expect(error).to_have_count(0)
    if output:
        page.screenshot(path=output / "selected.png")
        page.locator(".conversation-draft").screenshot(path=output / "composer.png")
    assert clip.bounding_box()["x"] < send.bounding_box()["x"]
    assert not posts and not puts
    text.fill("")
    expect(send).to_be_enabled()
    one = submit()
    assert one["text"] == "" and one["files"][0]["sha256"] == sha256(a).hexdigest()
    expect(chip).to_have_count(0)
    expect(sent).to_have_count(1)
    download(page, sent.first, a, "fan-seat.step")
    print("PASS picker cancel, toggle/remove, invalid type/size retain text, checked file-only", one["id"])

    button(page, "顶视图").click()
    review.choose(page, "标注", "面")
    review.click_cad(page, 10, 10)
    mark = review.annotate(page, "保留原面")
    text.fill("核对这个面")
    pick("second.stp", b)
    pick("invalid.txt", a)
    expect(error).to_contain_text("未替换原附件")
    expect(checked("second.stp")).to_be_checked()
    expect(send).to_be_disabled()
    pick("second.stp", b)
    fault = "fail"
    send.click()
    expect(error).to_be_visible()
    expect(text).to_have_value("核对这个面")
    expect(checked("second.stp")).to_be_checked()
    assert len(posts) == 1
    two = submit()
    assert two["attachments"][0]["source"]["annotation"]["id"] == mark["id"]
    assert two["attachments"][0]["preview_id"] == preview["id"]
    assert two["files"][0]["sha256"] == sha256(b).hexdigest() and two["text"] == "核对这个面"
    assert puts[-1] == puts[-2] and "source_context" not in posts[-1]
    expect(chip).to_have_count(0)
    print("PASS real CAD face and text + file, transport failure retained checked draft", mark["id"])

    # Hold an actual successful upload response. A -> B -> A is a different selection.
    pick("A.step", a)
    fault = "hold"
    send.click()
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    assert held
    pick("B.step", b)
    pick("A.step", a)
    route, saved = held.pop()
    route.fulfill(response=saved)
    expect(send).to_be_enabled()
    expect(checked("A.step")).to_be_checked()
    assert len(posts) == 2
    switch(second)
    expect(chip).to_have_count(0)
    text.fill("另一会话")
    switch(sid)
    expect(checked("A.step")).to_be_checked()
    expect(text).to_have_value("")
    print("PASS late real PUT discarded after A/B/A, no cross-session selection")

    fault = "drop"
    text.fill("第三条")
    send.click()
    retry = button(page, "重试上次发送")
    expect(retry).to_be_enabled()
    assert len(c.request("GET", messages)) == 3
    prior = posts[-1]
    page.reload()
    expect(retry).to_be_enabled()
    expect(error).to_have_count(0)
    assert prior["files"][0]["sha256"] == sha256(a).hexdigest()
    pick("B.step", b)
    text.fill("下一条")
    count = len(puts)
    third = submit(200)
    assert posts[-1] == prior and len(puts) == count and third["files"] == prior["files"]
    expect(text).to_have_value("下一条")
    expect(checked("B.step")).to_be_checked()
    assert len(c.request("GET", messages)) == 3
    print("PASS accepted POST lost, exact 200 replay preserved B and new line", prior["submission_id"])
    checked("B.step").uncheck()
    plain = submit()
    assert "files" not in plain and plain["text"] == "下一条"
    expect(checked("B.step")).not_to_be_checked()
    checked("B.step").check()
    text.fill("刷新后需要重新选择")
    storage = page.evaluate("localStorage.getItem('marker-workbench/drafts-v1')")
    assert "ISO-10303" not in storage and "B.step" not in storage and len(storage) < len(a)
    page.reload()
    expect(error).to_contain_text("重新选择")
    expect(send).to_be_disabled()
    expect(text).to_have_value("刷新后需要重新选择")
    expect(sent).to_have_count(4)
    download(page, sent.nth(0), a, "fan-seat.step")
    download(page, sent.nth(1), b, "second.stp")
    download(page, sent.nth(2), a, "A.step")
    expect(sent.nth(1).get_by_role("button", name="保留原面", exact=True)).to_be_visible()
    if output:
        page.screenshot(path=output / "history.png")
    assert c.request("GET", root) == frozen
    assert c.request("GET", f"/v1/sessions/{second}/messages") == []
    assert c.request("GET", messages) == [one, two, third, plain]
    assert not errors, errors
    print("PASS history A/B/A downloads identical, no silent fallback, unchanged preview", preview["id"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http.BIN_DIR)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--names-from", type=int, choices=(18, 19), help="only check copied history and filenames")
    mode.add_argument("--session-undo", action="store_true", help="only check undo/redo across sessions with STEP files")
    parser.add_argument("--previous-bin-dir", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    if args.output:
        args.output.mkdir(exist_ok=True, parents=True)
    if bool(args.names_from) != bool(args.previous_bin_dir):
        parser.error("--names-from and --previous-bin-dir must be supplied together")
    http.BIN_DIR = (args.previous_bin_dir or args.bin_dir).resolve()
    c = http.HttpContract(methodName="runTest")
    c.api_args = ("--single-worker", "--web-dir", str(ROOT / "web/dist"), "--cad-python", sys.executable)
    try:
        c.setUp()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=args.chromium, args=[
                "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
            print("Chromium", browser.version)
            page = browser.new_page(viewport=dict(width=1560, height=960), locale="zh-CN")
            try:
                if args.names_from:
                    check_names(c, page, args.bin_dir.resolve(), args.names_from)
                else:
                    check(c, page, args.output, session_undo=args.session_undo)
            finally:
                if args.output:
                    page.screenshot(path=args.output / "last.png")
                browser.close()
    finally:
        c.doCleanups()

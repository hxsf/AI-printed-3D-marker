"""Production Chromium UI with in-process API replies and synthetic CadQuery meshes.

No server, credentials, external requests, upload parser, FreeCAD or model.
The pick helpers can also be used with the integrated local workbench.
"""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from math import dist
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4
from zipfile import ZipFile

import cadquery as cq
from playwright.sync_api import expect

from selected_local import ROOT, archive, chromium
from pcb_browser_journey import button


def choose_file(page, file):
    """Use the ordinary attachment action, including the real file chooser."""
    with page.expect_file_chooser() as picker:
        button(page, "添加文件").click()
    assert not picker.value.is_multiple()
    picker.value.set_files(file)


def send_import(page, *, retry=False):
    with page.expect_request(lambda r: r.method == "PUT" and "/selected-imports/" in r.url) as event:
        button(page, "重试上次发送" if retry else "发送消息").click()
    return event.value


def pick_floor(page, preview_id, length, width, centre):
    """Click in CAD XY from a top view. No DOM mutation or injected selection."""
    focus = page.locator(".editor-pane[data-focused]")
    canvas = focus.locator(".model-canvas")
    expect(canvas).to_have_attribute("data-preview-id", preview_id)
    expect(focus.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=15000)
    button(focus, "顶视图").click()
    button(page.get_by_role("toolbar", name="公共工具栏", exact=True), "标注").click()
    rect = canvas.bounding_box()
    w, h = rect["width"], rect["height"]
    scale = min(w, h) / (max(length, width) * 1.55)
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/annotations")) as event:
        canvas.click(position={"x": w / 2 + (centre[0] - length / 2) * scale,
                               "y": h / 2 - (centre[1] - width / 2) * scale})
    assert event.value.status == 201
    annotation = event.value.json()
    assert annotation["reference"]["preview_id"] == preview_id
    assert annotation["reference"]["kind"] == "face"
    return annotation


def uid():
    return str(uuid4())


def digest(data):
    return sha256(data).hexdigest()


def sample():
    # An opaque byte fixture only. It is never opened as a CAD document.
    blob = BytesIO()
    with ZipFile(blob, "w") as z:
        z.writestr("Document.xml", "<Synthetic>DO_NOT_ECHO</Synthetic>")
    return blob.getvalue()


def geometry(directory, model, depth, version):
    directory.mkdir()
    part = cq.Solid.makeBox(66, 42, 9, cq.Vector(0, 0, -9)).cut(
        cq.Solid.makeBox(19, 12, depth, cq.Vector(27, 17, -depth)))
    assert part.isValid() and len(part.Solids()) == 1
    assert abs(part.Volume() - (66 * 42 * 9 - 228 * depth)) < 1e-4
    part.exportBrep(str(directory / "model.brep"))
    brep = digest((directory / "model.brep").read_bytes())
    identity = dict(model_uid=model, part_id="Body", version=version, geometry_sha256=brep,
                    preview_id="preview-" + digest((version + brep).encode()))
    index = archive.geometry_index(part, directory, identity, parts=["Body"])
    refs = {"Body/" + item["element_id"]: item["reference"] for key in ("faces", "edges") for item in index[key]}
    floors = [f["reference"] for face, f in zip(part.Faces(), index["faces"], strict=True)
              if dist(face.Center().toTuple(), (36.5, 23, -depth)) < 1e-5 and abs(face.Area() - 228) < 1e-5]
    assert len(floors) == 1
    return identity, refs, floors[0]


URL = "http://127.0.0.1:39261"
TOKEN = "synthetic-local-access"
PROVIDER = "https://127.0.0.1:39123/test"
HINT = "按受支持的尺寸重建可编辑副本，不保留原文件其他内容"
QUESTION = "要把这个槽加深多少毫米？"
TEXT = "想把选中的凹槽做得更深些"
ANSWER = "1.5 毫米"


class Fixture:
    def __init__(self, root, web_dir):
        self.web_dir = web_dir.resolve()
        self.sid, self.other, self.project, self.second = uid(), uid(), uid(), uid()
        self.pid, self.aid, self.model, self.version = uid(), uid(), uid(), uid()
        self.projects = [dict(project_id=p, default_session_id=s, name=name, start=dict(kind="blank"))
                         for p, s, name in [(self.project, self.sid, "本机盲槽"), (self.second, self.other, "普通项目")]]
        self.prefix = "/v1/sessions/" + self.sid
        self.other_path = "/v1/sessions/" + self.other
        self.preview = "/v1/previews/" + self.pid
        self.data = sample()
        self.ready = self.stale = self.history = self.configured = False
        self.action, self.held = "drop", None
        self.assets, self.states = {}, {}
        self.uploads, self.posts, self.messages, self.annotations, self.steps = [], [], [], [], []
        self.observed, self.errors = [], []
        model = "local-pocket-" + uid()
        identity, self.refs, self.floor = geometry(root / "root", model, 3.25, "rect-pocket-v1")
        self.child, _, _ = geometry(root / "child", model, 4.75, "rect-pocket-v2")
        self.child_path = root / "child"
        self.root = dict(kind="rect-pocket-v1", input_sha256=digest(self.data), preview_id=self.pid,
                         source_commit_id=digest(b"source")[:40], input_revision=1, manifest_sha256=digest(b"root"),
                         cad_identity=identity, depth_mm=3.25, max_depth_mm=8, floor_area_mm2=228)
        self.base = dict(id=self.pid, session_id=self.sid, model_uid=self.model, attempt_id=self.aid,
                         binding_status="bound", base_preview_id=None, input_revision=1, cad_identity=identity,
                         source_commit_id=self.root["source_commit_id"], parameters=dict(units="mm", pocket_depth_mm=3.25),
                         geometry_refs=[dict(kind="part", entity_id="Body")] +
                         [dict(kind=ref["kind"], entity_id=name) for name, ref in self.refs.items()],
                         snapshot=dict(manifest_sha256=self.root["manifest_sha256"],
                                       artifacts=self.artifacts(root / "root", self.preview)))

    def artifacts(self, directory, base):
        items = []
        for name in ("model.glb", "model.stl", "model.brep", "geometry-index.json"):
            data = (directory / name).read_bytes()
            path = base + "/artifacts/" + name
            self.assets[path] = data
            items.append(dict(name=name, download_url=path, sha256=digest(data), byte_length=len(data)))
        return items

    def status(self, sid):
        row = dict(id=sid, state="idle", input_revision=0, model_uid=self.model, current_preview_id=None,
                   current_attempt_id=None, checkpoint=None)
        if sid == self.sid:
            if not self.history:
                row.update(pcb_trial_available=True, selected_agent_mode="responses-v1")
            if self.ready:
                row.update(selected_root=self.root, input_revision=2 if self.stale else 1, current_preview_id=self.pid,
                           current_attempt_id=self.aid, pcb_trial_history_available=True)
            elif not self.history:
                row.update(selected_import_available=True)
        return row

    def auth(self, r):
        assert self.configured
        assert r.headers["x-workbench-access"] == TOKEN
        assert r.headers["x-provider-version"] == self.version
        assert r.headers["x-selected-agent"] == "responses-v1"

    def upload(self, route, path):
        r = route.request
        assert r.method == "PUT"
        self.auth(r)
        sid = path.rsplit("/", 1)[-1]
        assert str(UUID(sid)) == sid and path == self.prefix + "/selected-imports/" + sid
        assert r.headers["content-type"] == "application/x-extension-fcstd"
        assert r.headers["x-content-sha256"] == digest(r.post_data_buffer)
        assert "x-file-name-base64" not in r.headers and r.post_data_buffer == self.data
        self.uploads.append((path, r.post_data_buffer))
        if self.action in ("unsupported", "busy"):
            busy = self.action == "busy"
            return route.fulfill(status=409 if busy else 422, json={"error": {
                "code": "project_busy" if busy else "unsupported_fcstd", "message": "DO_NOT_ECHO"}})
        receipt = dict(submission_id=sid, project_id=self.project, session_id=self.sid, selected_root=self.root)
        if self.action == "mismatched":
            receipt["selected_root"] = {**self.root, "floor_area_mm2": 229}
        if self.action == "hold":
            self.held = (route, receipt)
            return
        self.ready = True
        if self.action == "drop":
            self.action = "replay"
            return route.abort("connectionreset")
        return route.fulfill(status=200 if self.action == "replay" else 201, json=receipt)

    def submit(self, route):
        r = route.request
        self.auth(r)
        body = r.post_data_json
        assert self.ready and not self.history and not self.stale
        assert set(body) == {"source_context", "pcb_trial", "text", "attachments", "submission_id"}
        assert body["source_context"] == dict(base_preview_id=self.pid, source_commit_id=self.root["source_commit_id"],
                                              expected_input_revision=1)
        self.posts.append(body)
        for row in self.messages:
            if row["submission_id"] == body["submission_id"]:
                assert self.posts[-2] == body
                return route.fulfill(status=200, json=row)
        idx, rid = len(self.messages) + 1, uid()
        state = dict(session_id=self.sid, project_id=self.project, message_id=idx, root_message_id=1, request_id=rid,
                     source_context=body["source_context"], manifest_sha256=self.root["manifest_sha256"],
                     write_supported=False)
        trial = dict(project_id=self.project, manifest_sha256=self.root["manifest_sha256"])
        saved = []
        if idx == 1:
            assert body["text"] == TEXT and len(body["attachments"]) == 1
            item = body["attachments"][0]
            assert item["source"]["annotation_id"] == self.annotations[-1]["id"] == item["id"]
            assert item["preview_id"] == self.pid and abs(item["source"]["view"]["point"][2] + 3.25) < 1e-4
            source = dict(kind="annotation", annotation=self.annotations[-1], view=item["source"]["view"])
            saved.append({**item, "source": source})
            state.update(status="awaiting_input", question=QUESTION, missing=["operand_mm"])
        else:
            assert idx == 2 and body["text"] == ANSWER and body["attachments"] == []
            trial.update(reply_to=self.messages[0]["pcb_trial"]["request_id"])
            candidate = dict(request_id=rid, candidate_id=self.child["preview_id"], identity=self.child,
                             parent=dict(identity=self.root["cad_identity"], manifest_sha256=self.root["manifest_sha256"]),
                             manifest_sha256=digest(b"candidate"), before_mm=3.25, after_mm=4.75,
                             pocket_depth_mm=4.75, floor_z_mm=-4.75, removed_mm3=342,
                             artifacts=self.artifacts(self.child_path, self.prefix + "/pcb-trials/" + rid))
            state.update(status="preview_only", confirmation_required=True, missing=[], candidate=candidate)
        assert body["pcb_trial"] == trial
        row = dict(id=idx, submission_id=body["submission_id"], text=body["text"], attachments=saved,
                   role="user", session_id=self.sid, source_context=body["source_context"],
                   source_dispatch=dict(status="disabled"), pcb_trial=dict(request_id=rid, root_message_id=1))
        self.messages.append(row)
        self.states[rid] = state
        return route.fulfill(status=201, json=row) if idx == 1 else route.abort("connectionreset")


    def forward(self, route):
        r = route.request
        assert r.url.startswith(URL + "/"), "non-loopback request"
        parsed = urlsplit(r.url)
        path, method = parsed.path, r.method
        self.observed.append((method, path))
        if path in self.assets:
            assert method == "GET"
            return route.fulfill(body=self.assets[path], content_type="application/octet-stream")
        if path == "/workbench-sessions.json":
            return route.fulfill(json={"sessions": []})
        if not path.startswith("/v1/"):
            asset = (self.web_dir / (path.lstrip("/") or "index.html")).resolve()
            assert asset.is_relative_to(self.web_dir)
            return route.fulfill(path=asset) if asset.is_file() else route.fulfill(status=404)
        if path == "/v1/provider":
            assert method == "POST" and r.headers["x-workbench-access"] == TOKEN
            body = r.post_data_json
            if body["action"] == "save":
                assert body == dict(action="save", base=PROVIDER, model="demo", key="fixture-only")
                self.configured = True
            else:
                assert body == dict(action="read")
            data = dict(selected_only=True, configured=self.configured)
            if self.configured:
                data.update(base=PROVIDER, model="demo", version=self.version)
            return route.fulfill(json=data)
        if path == "/v1/projects":
            return route.fulfill(json=dict(items=self.projects, next_before=None))
        if path == "/v1/unassigned-sessions":
            return route.fulfill(json=dict(items=[], next_before=None))
        for p in self.projects:
            project, sid = p["project_id"], p["default_session_id"]
            members = "/v1/projects/" + project + "/sessions"
            entry = dict(session_id=sid, project_id=project, name=p["name"] + "会话", last_active_at=None)
            if path == members:
                return route.fulfill(json=dict(items=[entry], project_id=project, next_before=None, active_session_id=None))
            if path == members + "/" + sid:
                return route.fulfill(json=entry)
            prefix = "/v1/sessions/" + sid
            if path == prefix:
                return route.fulfill(json=self.status(sid))
            if path == prefix + "/previews":
                return route.fulfill(json=[self.base] if self.ready and sid == self.sid else [])
            if path == prefix + "/events":
                return route.fulfill(json=[])
            if path == prefix + "/messages" and method == "GET":
                after = int(parse_qs(parsed.query)["after"][0])
                return route.fulfill(json=[m for m in self.messages if m["id"] > after] if sid == self.sid else [])
        if path.startswith(self.prefix + "/selected-imports/"):
            return self.upload(route, path)
        if path == "/v1/attempts/" + self.aid:
            return route.fulfill(json=dict(id=self.aid, session_id=self.sid, input_revision=1, state="completed",
                                           base_preview_id=None, goal="重建盲槽"))
        if path == self.preview + "/source-version":
            return route.fulfill(json=dict(preview_id=self.pid, source=dict(model_uid=self.model, parent_commit_id=None,
                                      source_commit_id=self.root["source_commit_id"], files=[])))
        if path == self.preview + "/resolve":
            ref = r.post_data_json
            return route.fulfill(json=dict(api_reference=ref, cad_reference=self.refs[ref["entity_id"]]))
        if path == self.preview + "/annotations":
            if method == "GET":
                return route.fulfill(json=self.annotations)
            item = dict(id=uid(), **r.post_data_json)
            self.annotations.append(item)
            return route.fulfill(status=201, json=item)
        if path == self.prefix + "/feedback-actions" and method == "POST":
            assert self.annotations and not r.headers.get("x-workbench-access")
            return route.fulfill(status=204)
        if path == self.prefix + "/messages" and method == "POST":
            return self.submit(route)
        if path.startswith(self.prefix + "/pcb-trials/") and method == "GET":
            return route.fulfill(json=self.states[path.rsplit("/", 1)[-1]])
        if path.startswith(self.other_path + "/message-files/") and method == "PUT":
            assert r.headers["content-type"] == "model/step" and not r.headers.get("x-selected-agent")
            assert not r.headers.get("x-provider-version") and not r.headers.get("x-workbench-access")
            data = r.post_data_buffer
            assert data == b"ISO-10303-21;\nEND-ISO-10303-21;" and digest(data) == r.headers["x-content-sha256"]
            receipt = dict(session_id=self.other, file_id=path.rsplit("/", 1)[-1], version=uid(),
                           media_type="model/step", byte_length=len(data), sha256=digest(data))
            self.steps.append(receipt)
            return route.fulfill(status=201, json=receipt)
        if path == self.other_path + "/messages" and method == "POST":
            body = r.post_data_json
            assert body["files"] == self.steps and "pcb_trial" not in body and "source_context" not in body
            assert not r.headers.get("x-workbench-access")
            return route.fulfill(status=201, json=dict(id=1, role="user", session_id=self.other, **body))
        assert method == "GET", (method, path)
        return route.fulfill(status=404, json={"error": {"code": "not_found", "message": "unavailable"}})


def switch(page, project, sid):
    if not page.locator("#project-directory").is_visible():
        page.locator("#project-toggle").click()
    group = page.locator(f'[data-project="{project}"]')
    header = group.locator(".directory-project button[aria-expanded]")
    if header.get_attribute("aria-expanded") != "true":
        header.click()
    group.locator(f'[data-session="{sid}"]').click()
    expect(page.get_by_role("textbox", name="对话草稿")).to_be_enabled()


def settings(page, save=False):
    button(page, "模型设置").click()
    dialog = page.get_by_role("dialog", name="模型设置")
    expect(dialog).to_contain_text("模型文件和标注坐标留在本机")
    dialog.get_by_label("工作台访问口令").fill(TOKEN)
    button(dialog, "解锁").click()
    base = dialog.get_by_label("API Base URL")
    if save:
        base.fill(PROVIDER)
        dialog.get_by_label("模型 ID").fill("demo")
        dialog.get_by_label("API Key").fill("fixture-only")
        button(dialog, "保存设置").click()
    expect(base).to_have_value(PROVIDER)
    expect(button(dialog, "清除 Key")).to_be_enabled()
    expect(dialog.get_by_label("API Key")).to_have_value("")
    button(dialog, "关闭").click()


def file(data, name="same.FCStd"):
    return dict(name=name, mimeType="application/octet-stream", buffer=data)


def start(browser, f):
    page = browser.new_page(viewport={"width": 1580, "height": 970}, service_workers="block")
    page.set_default_timeout(7000)
    page.on("pageerror", lambda e: f.errors.append(str(e)))
    page.route("**/*", f.forward)
    page.goto(URL + "/?project=" + f.project + "&session=" + f.sid)
    expect(page.get_by_text(HINT, exact=False)).to_be_visible()
    return page


def inspect_result(page, f):
    rid = f.messages[-1]["pcb_trial"]["request_id"]
    card = page.locator(f'[data-trial-request="{rid}"]')
    expect(card).to_contain_text("槽深 3.25 → 4.75 mm，槽底 Z -4.75 mm，去料 342.000 mm³")
    expect(card).to_contain_text("仅保存为私有选择")
    expect(card).not_to_contain_text("控制板")
    expect(button(card, "从此候选续改")).to_have_count(0)
    for kind in ("STL", "GLB", "BREP"):
        expect(card.get_by_role("link", name="下载 " + kind)).to_have_attribute(
            "href", f.prefix + "/pcb-trials/" + rid + "/artifacts/model." + kind.lower())
    button(card, "查看此候选").click()
    dialog = page.get_by_role("dialog", name="只读试算候选")
    expect(dialog.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=15000)
    button(dialog, "关闭候选").click()
    expect(page.locator(".editor-pane[data-focused] .model-canvas")).to_have_attribute("data-preview-id", f.pid)
    return card


def journey(page, f):
    body = page.locator("body")
    compose = page.get_by_role("textbox", name="对话草稿")
    send = button(page, "发送消息")
    choose_file(page, file(b"x" * 32769))
    expect(body).to_contain_text("不超过 32 KiB")
    expect(send).to_be_disabled()
    choose_file(page, file(f.data))
    compose.fill("混合文字")
    expect(send).to_be_disabled()
    expect(body).to_contain_text("请单独发送")
    compose.fill("")
    send.click()
    expect(body).to_contain_text("模型设置」中解锁")
    assert not f.uploads and not f.posts and not f.steps
    settings(page, save=True)
    f.action = "unsupported"
    send_import(page)
    expect(body).to_contain_text("不支持此 FCStd 结构")
    expect(body).not_to_contain_text("DO_NOT_ECHO")
    choose_file(page, file(f.data))
    f.action = "busy"
    send_import(page)
    expect(body).to_contain_text("导入正忙")
    f.action = "drop"
    send_import(page, retry=True)
    expect(body).to_contain_text("导入结果未知")
    assert f.uploads[0] != f.uploads[1] == f.uploads[2]
    page.reload()
    expect(body).to_contain_text("文件未保留")
    settings(page)
    choose_file(page, file(b"wrong-same-name"))
    button(page, "重试上次发送").click()
    expect(body).to_contain_text("与原提交的摘要不符")
    assert len(f.uploads) == 3
    choose_file(page, file(f.data))
    send_import(page, retry=True)
    expect(body).to_contain_text("可信重建副本")
    assert f.uploads[3] == f.uploads[2] and not f.posts and not f.annotations
    expect(page.locator(".editor-pane .model-canvas")).to_have_count(1)
    compose.fill(TEXT)
    send.click()
    expect(body).to_contain_text("请在重建副本的根版勾选")
    assert not f.posts
    picked = pick_floor(page, f.pid, 66, 42, (36.5, 23))
    assert picked["reference"]["entity_id"] == "Body/" + f.floor["element_id"]
    send.click()
    expect(body).to_contain_text(QUESTION)
    assert len(f.posts) == 1
    compose.fill(ANSWER)
    send.click()
    expect(body).to_contain_text("结果未知")
    assert len(f.posts) == 2
    switch(page, f.second, f.other)
    expect(page.locator('input[type=file][aria-label="选择 STEP 文件"]')).to_have_attribute("accept", ".step,.stp")
    expect(body).not_to_contain_text("可信重建副本")
    expect(compose).to_have_value("")
    expect(button(page, "重试上次发送")).to_have_count(0)
    choose_file(page, file(f.data))
    expect(body).to_contain_text("此会话不支持导入")
    expect(send).to_be_disabled()
    choose_file(page, file(b"ISO-10303-21;\nEND-ISO-10303-21;", "normal.step"))
    send.click()
    expect(page.locator(".sent-message")).to_have_count(1)
    assert len(f.steps) == 1 and len(f.uploads) == 4
    switch(page, f.project, f.sid)
    expect(body).to_contain_text("可信重建副本")
    expect(compose).to_have_value(ANSWER)
    f.stale = True
    expect(body).to_contain_text("未能核对重建副本", timeout=6500)
    button(page, "重试上次发送").click()
    expect(body).to_contain_text("无法核对可编辑副本")
    assert len(f.posts) == 2
    f.stale = False
    page.reload()
    expect(body).to_contain_text("可信重建副本")
    button(page, "重试上次发送").click()
    expect(compose).to_have_value("")
    inspect_result(page, f)
    assert len(f.posts) == 2 and len(f.states) == 2
    f.history = True
    page.reload()
    expect(body).to_contain_text("当前仅可查看历史")
    card = inspect_result(page, f)
    expect(button(card, "确认此候选")).to_be_disabled()
    compose.fill(TEXT)
    send.click()
    expect(body).to_contain_text("无法核对可编辑副本")
    assert len(f.posts) == 2
    stored = page.evaluate("JSON.stringify([localStorage,sessionStorage])")
    assert all(secret not in stored for secret in (TOKEN, "fixture-only", "DO_NOT_ECHO", "same.FCStd"))
    assert not f.errors, f.errors


def delayed(page, f):
    settings(page, save=True)
    choose_file(page, file(f.data))
    f.action = "hold"
    send_import(page)
    expect(page.locator("body")).to_contain_text("正在按尺寸重建副本")
    switch(page, f.second, f.other)
    expect(page.locator('input[type=file][aria-label="选择 STEP 文件"]')).to_have_attribute("accept", ".step,.stp")
    compose = page.get_by_role("textbox", name="对话草稿")
    compose.fill("另一会话的草稿")
    f.ready = True
    route, receipt = f.held
    with page.expect_response(lambda r: r.url == route.request.url):
        route.fulfill(status=201, json=receipt)
    expect(compose).to_have_value("另一会话的草稿")
    expect(page.locator(".model-canvas")).to_have_count(0)
    expect(page.locator("body")).not_to_contain_text("可信重建副本")
    switch(page, f.project, f.sid)
    expect(page.locator("body")).to_contain_text("可信重建副本")
    expect(page.locator(".editor-pane[data-focused] .model-canvas")).to_have_attribute("data-preview-id", f.pid)
    assert len(f.uploads) == 1 and not f.posts and not f.annotations and not f.errors


def retry_and_missing(page, f):
    """Exercise a real second POST before history can recover its reply."""
    body = page.locator("body")
    compose = page.get_by_role("textbox", name="对话草稿")
    send = button(page, "发送消息")
    settings(page, save=True)
    choose_file(page, file(b"ISO-10303-21;", "prior.step"))
    choose_file(page, file(f.data))
    expect(body).to_contain_text("移除原附件")
    expect(send).to_be_disabled()
    button(page, "移除文件 prior.step").click()
    f.action = "accept"
    choose_file(page, file(f.data))
    assert not f.steps and not f.uploads
    send_import(page)
    expect(body).to_contain_text("可信重建副本")
    pick_floor(page, f.pid, 66, 42, (36.5, 23))
    compose.fill(TEXT)
    send.click()
    expect(body).to_contain_text(QUESTION)
    switch(page, f.second, f.other)
    expect(body).not_to_contain_text(QUESTION)
    expect(compose).to_have_value("")
    switch(page, f.project, f.sid)
    expect(body).to_contain_text(QUESTION)
    compose.fill(ANSWER)
    send.click()
    expect(body).to_contain_text("结果未知")
    assert len(f.posts) == 2 and len(f.messages) == 2
    button(page, "重试上次发送").click()
    inspect_result(page, f)
    assert f.posts[1] == f.posts[2] and len(f.messages) == len(f.states) == 2
    # No capability, selected_root or even preview after a cold reload.
    # A retained native selection must never become an ordinary message.
    compose.fill("保留原目标")
    f.ready, f.history = False, True
    page.reload()
    expect(compose).to_have_value("保留原目标")
    expect(body).to_contain_text("未能核对重建副本")
    send.click()
    expect(body).to_contain_text("无法核对可编辑副本")
    assert len(f.posts) == 3 and not f.steps and not f.errors


def mismatched_receipt(page, f):
    settings(page, save=True)
    choose_file(page, file(f.data))
    f.action = "mismatched"
    send_import(page)
    expect(page.locator("body")).to_contain_text("导入回执与当前根版不符")
    expect(page.locator(".model-canvas")).to_have_count(0)
    expect(button(page, "重试上次发送")).to_be_disabled()
    assert len(f.uploads) == 1 and not f.annotations and not f.posts and not f.errors


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--web-dir", type=Path, default=ROOT / "web/dist")
    web_dir = args.parse_args().web_dir
    assert (web_dir / "index.html").is_file(), "build web first"
    with chromium() as browser:
        for case in (journey, delayed, retry_and_missing, mismatched_receipt):
            with TemporaryDirectory() as tmp:
                fixture = Fixture(Path(tmp), web_dir)
                page = start(browser, fixture)
                try:
                    case(page, fixture)
                except Exception:
                    print("Page errors", fixture.errors, "recent routes", fixture.observed[-12:])
                    print(page.locator("body").inner_text()[-800:])
                    raise
                finally:
                    page.close()
                print(json.dumps(dict(case=case.__name__, imports=len(fixture.uploads), steps=len(fixture.steps),
                                      posts=len(fixture.posts), controlled=True), ensure_ascii=False))


if __name__ == "__main__":
    main()

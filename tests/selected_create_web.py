"""Production Chromium, local synthetic API replies and opaque native bytes.

Each project starts empty. Meshes for the real picker are made by CadQuery only
when the corresponding message is accepted. No uploads, database seed, model
service, FreeCAD, private files or real credentials are used here.
"""
import argparse
from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from math import dist
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID

import cadquery as cq
from playwright.sync_api import expect

import selected_import_web as shared
from selected_import_web import (
    ANSWER, QUESTION, ROOT, TEXT, TOKEN, URL, archive, button, chromium, digest, pick_floor, settings, switch, uid,
)
from selected_native_web import card, descriptor, no_credentials, verify_download
from selected_continuation_web import Fixture, choose, compose, select_private, send

PARTIAL = "做一块长84毫米、宽54毫米、厚13毫米的板，顶面居中开一个长26毫米、宽18毫米的矩形盲槽。"
ALPHA = PARTIAL[:-1] + "，槽深4毫米。"
BETA = "做一块板，板长72.5毫米，板宽43.5毫米，板厚9.5毫米，顶面居中开一个矩形盲槽，槽长20.5毫米，槽宽13.5毫米，槽深2.75毫米。"
SHORT = BETA.replace("板厚9.5毫米，", "")
DEPTH = "请补充槽深（毫米）。"
THICKNESS = "请补充板厚（毫米）。"
DOWNLOAD = "下载根件 FCStd"
A = (8400, 5400, 1300, 2900, 1800, 2600, 1800, 400)
B = (7250, 4350, 950, 2600, 1500, 2050, 1350, 275)
BASE = dict(base_preview_id=None, source_commit_id=None, expected_input_revision=0)


class Blank(Fixture):
    def __init__(self, work, web_dir):
        # Reuse the ordinary session, settings, annotation and candidate
        # routes, without constructing the import fixture's input or root.
        self.work, self.web_dir = work, web_dir.resolve()
        self.sid, self.other, self.project, self.second = uid(), uid(), uid(), uid()
        self.model, self.version = uid(), uid()
        self.projects = [dict(project_id=p, default_session_id=s, name=name, start=dict(kind="blank"))
                         for p, s, name in [(self.project, self.sid, "空白盲槽"), (self.second, self.other, "普通项目")]]
        self.prefix, self.other_path = "/v1/sessions/" + self.sid, "/v1/sessions/" + self.other
        self.pid = self.aid = self.preview = ""
        self.data = None
        self.ready = self.stale = self.history = self.configured = False
        self.enabled, self.available, self.capability = True, True, "live-v1"
        self.assets, self.states, self.native, self.receipts = {}, {}, {}, {}
        self.posts, self.messages, self.annotations, self.observed, self.errors = [], [], [], [], []
        self.confirmations, self.requests, self.saved, self.settings = [], [], [], []
        self.mode, self.held = "normal", None
        self.effect, self.transfer = "ok", "ok"
        self.loopback = False
        self.wire, self.bodies, self.built, self.gets = [], {}, [], []
        self.expected = None

    def page(self, browser, empty=True):
        page = browser.new_page(viewport={"width": 1580, "height": 970}, service_workers="block")
        page.set_default_timeout(8500)
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on("download", lambda item: self.saved.append(item.suggested_filename))
        page.route("**/*", self.forward)
        page.goto(URL + "/?project=" + self.project + "&session=" + self.sid)
        expect(compose(page)).to_be_enabled()
        if empty:
            expect(page.locator(".conversation-flow")).to_contain_text("暂无对话记录")
            assert not self.ready and not self.messages and not self.assets and not self.annotations and not self.built
        return page

    def status(self, sid):
        row = super().status(sid)
        row.pop("selected_import_available", None)
        if sid == self.sid and not self.ready and not self.history and self.available:
            row["selected_create_available"] = True
        return row

    def mesh(self, directory, model, depth, version):
        length, width, thickness, x, y, dx, dy, _ = [n / 100 for n in self.dims]
        assert (length - dx, width - dy) == (2 * x, 2 * y)
        directory.mkdir()
        shape = cq.Solid.makeBox(length, width, thickness, cq.Vector(0, 0, -thickness)).cut(
            cq.Solid.makeBox(dx, dy, depth, cq.Vector(x, y, -depth)))
        assert shape.isValid() and len(shape.Solids()) == 1
        assert abs(shape.Volume() - (length * width * thickness - dx * dy * depth)) < 1e-5
        shape.exportBrep(str(directory / "model.brep"))
        brep = digest((directory / "model.brep").read_bytes())
        identity = dict(model_uid=model, part_id="Body", version=version, geometry_sha256=brep,
                        preview_id="preview-" + digest((version + brep).encode()))
        index = archive.geometry_index(shape, directory, identity, parts=["Body"])
        refs = {"Body/" + face["element_id"]: face["reference"] for k in ("faces", "edges") for face in index[k]}
        floor, = [item["reference"] for face, item in zip(shape.Faces(), index["faces"], strict=True)
                  if dist(face.Center().toTuple(), (length / 2, width / 2, -depth)) < 1e-5 and
                  abs(face.Area() - dx * dy) < 1e-5]
        return identity, refs, floor

    def register_root(self, request, dims):
        assert not self.ready and not self.built and not self.assets
        self.dims = dims
        self.pid, self.aid = uid(), uid()
        self.preview = "/v1/previews/" + self.pid
        depth = dims[-1] / 100
        directory = self.work / "root"
        identity, self.refs, self.floor = self.mesh(directory, "local-pocket-" + request, depth, "rect-pocket-v1")
        sha = digest(json.dumps(["rect-pocket-create-v1", dims], separators=(",", ":")).encode())
        self.root = dict(kind="rect-pocket-v1", input_sha256=sha, preview_id=self.pid,
                         source_commit_id=digest(("source" + request).encode())[:40], input_revision=1,
                         manifest_sha256=digest(("manifest" + request).encode()), cad_identity=identity,
                         depth_mm=depth, max_depth_mm=dims[2] / 100 - 1, floor_area_mm2=dims[5] * dims[6] / 10000)
        self.data = ("opaque root test bytes " + request).encode()
        self.path = self.preview + "/artifacts/model.FCStd"
        artifacts = self.artifacts(directory, self.preview) + [dict(**descriptor(self.data), download_url=self.path)]
        self.base = dict(id=self.pid, session_id=self.sid, model_uid=self.model, attempt_id=self.aid,
                         binding_status="bound", base_preview_id=None, input_revision=1, cad_identity=identity,
                         source_commit_id=self.root["source_commit_id"], parameters=dict(units="mm", pocket_depth_mm=depth),
                         geometry_refs=[dict(kind="part", entity_id="Body")] +
                         [dict(kind=ref["kind"], entity_id=name) for name, ref in self.refs.items()],
                         snapshot=dict(manifest_sha256=self.root["manifest_sha256"], artifacts=artifacts))
        self.ready = True
        self.built.append(request)

    def forward(self, route):
        r = route.request
        path = urlsplit(r.url).path
        assert r.url.startswith(URL + "/") and TOKEN not in r.url and r.method != "PUT"
        if self.loopback and ((r.method == "POST" and path == self.prefix + "/messages") or
                              (self.ready and path == self.path)):
            return route.continue_()
        if path.endswith(".FCStd"):
            assert self.ready and r.url == URL + self.path and r.method == "GET"
            assert not any(h in r.headers for h in ("x-workbench-access", "x-provider-version", "x-selected-agent"))
            self.gets.append(path)
            if self.transfer == "hold":
                self.held = route
                return
            if self.transfer == "redirect":
                return route.fulfill(status=302, headers={"Location": URL + "/wrong-target"})
            data = {"wrong": b"X" + self.data[1:], "short": self.data[:-1]}.get(self.transfer, self.data)
            return route.fulfill(body=data, content_type="application/octet-stream")
        return super().forward(route)

    def submit(self, route):
        r = route.request
        self.auth(r)
        assert r.method == "POST" and r.url == URL + self.prefix + "/messages" and not self.history
        assert r.headers["origin"] == URL and r.frame.url.startswith(URL + "/")
        assert r.headers["content-type"] == "application/json" and TOKEN not in r.post_data
        body = r.post_data_json
        if "pocket_create" not in body:
            assert str(UUID(body["submission_id"])) == body["submission_id"]
            return self.edit(route, body)
        status, row = self.accept(body, r.post_data_buffer)
        if status != 201:
            return route.fulfill(status=status, json=row)
        if self.effect == "drop":
            return route.abort("connectionreset")
        if self.effect == "unbound":
            self.ready = False
        if self.effect == "hold":
            self.held = route, row
            return
        if self.effect in ("wrong", "wrong-attempt"):
            row = deepcopy(row)
            row["source_dispatch"]["project_id" if self.effect == "wrong" else "attempt_id"] = uid()
        return route.fulfill(status=201, json=row)

    def accept(self, body, wire):
        submission = str(UUID(body["submission_id"]))
        self.wire.append(wire)
        if submission in self.bodies:
            assert self.wire[-1] == self.bodies[submission]
            row, = [m for m in self.messages if m["submission_id"] == submission]
            return 200, row
        assert self.expected and not self.ready and self.available
        text, response, reply = self.expected
        if self.effect == "busy":
            self.effect = "ok"
            return 409, {"error": {"code": "project_busy", "message": "DO_NOT_ECHO"}}
        self.expected = None
        target = dict(project_id=self.project)
        if reply:
            target["reply_to"] = self.messages[-1]["source_dispatch"]["request_id"]
        assert body == dict(text=text, submission_id=submission, attachments=[], pocket_create=target, source_context=BASE)
        if self.effect == "reject":
            return 422, {"error": {"code": "unsupported_selected_request", "message": "DO_NOT_ECHO"}}
        self.bodies[submission] = wire
        rid = uid()
        dispatch = dict(status="pocket_create", project_id=self.project, request_id=rid, reply_to=target.get("reply_to"))
        if response in (DEPTH, THICKNESS):
            field = "pocket_depth_mm" if response == DEPTH else "stock_thickness_mm"
            dispatch.update(action="ask", missing=[field], question=response)
        else:
            self.register_root(rid, response)
            dispatch.update(action="ready", attempt_id=self.aid, selected_root=deepcopy(self.root))
        row = dict(id=len(self.messages) + 1, session_id=self.sid, role="user", text=text, submission_id=submission,
                   attachments=[], source_dispatch=dispatch, source_context=BASE)
        self.messages.append(row)
        return 201, row

    def edit(self, route, body):
        assert self.ready and self.dims == A and set(body) == {
            "submission_id", "text", "attachments", "source_context", "pcb_trial"}
        assert body["source_context"] == self.context()
        self.posts.append(body)
        target = dict(project_id=self.project, manifest_sha256=self.root["manifest_sha256"])
        if len(self.posts) == 1:
            assert body["text"] == TEXT and body["pcb_trial"] == target
            item, = body["attachments"]
            note, = self.annotations
            assert note["reference"]["entity_id"] == "Body/" + self.floor["element_id"]
            assert item["id"] == item["source"]["annotation_id"] == note["id"] and item["preview_id"] == self.pid
            assert abs(item["source"]["view"]["point"][2] + 4) < 1e-5
            idx, self.ask = len(self.messages) + 1, uid()
            saved = dict(item, source=dict(kind="annotation", annotation=note, view=item["source"]["view"]))
            self.messages.append(dict(id=idx, submission_id=body["submission_id"], role="user", session_id=self.sid,
                                      text=TEXT, attachments=[saved], source_context=self.context(),
                                      source_dispatch=dict(status="disabled"), pcb_trial=dict(
                                          request_id=self.ask, root_message_id=idx)))
            self.states[self.ask] = dict(session_id=self.sid, project_id=self.project, message_id=idx, root_message_id=idx,
                                         request_id=self.ask, source_context=self.context(), write_supported=False,
                                         manifest_sha256=self.root["manifest_sha256"], status="awaiting_input",
                                         question=QUESTION, missing=["operand_mm"])
        elif len(self.posts) == 2:
            assert body["text"] == ANSWER and body["pcb_trial"] == dict(target, reply_to=self.ask)
            assert not body["attachments"]
            self.first = self.add_result(body["submission_id"], ANSWER, 5.5, question=self.ask)
        else:
            assert len(self.posts) == 3 and self.first in self.receipts and body["text"] == "再深0.5mm"
            assert body["pcb_trial"] == dict(target, origin=self.origin(self.first)) and not body["attachments"]
            self.second_child = self.add_result(body["submission_id"], body["text"], 6, parent=self.first)
        return route.fulfill(status=201, json=self.messages[-1])

    def describe(self, page, text, response, *, reply=False, effect="ok"):
        self.expected, self.effect = (text, response, reply), effect
        with page.expect_request(lambda r: r.method == "POST" and r.url == URL + self.prefix + "/messages"):
            send(page, text)

    def verify(self, page):
        no_credentials(page, self)
        assert not self.expected and not any(m == "PUT" or "/selected-imports/" in p or "/message-files/" in p
                                             for m, p in self.observed)
        assert len(self.built) <= 1
        page.close()


def opened(page, f, draft=""):
    expect(compose(page)).to_have_value(draft)
    focus = page.locator(".editor-pane[data-focused]")
    expect(focus.locator(".model-canvas")).to_have_attribute("data-preview-id", f.pid)
    expect(focus.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=15000)
    expect(button(page, DOWNLOAD)).to_be_enabled()
    expect(page.locator(".sent-message").filter(has=button(page, DOWNLOAD)).locator(".preview-card")).to_have_count(1)
    expect(page.locator(".conversation")).not_to_contain_text("原文件未改")
    assert len(f.built) == 1 and f.root["cad_identity"]["model_uid"] == "local-pocket-" + f.built[0]


def download(page, f):
    with page.expect_download() as saved:
        button(page, DOWNLOAD).click()
    item = saved.value
    assert item.suggested_filename == "root-" + f.pid + ".FCStd" and item.url.startswith("blob:" + URL + "/")
    path = f.work / item.suggested_filename
    item.save_as(path)
    assert path.read_bytes() == f.data and f.gets[-1] == f.path
    return digest(path.read_bytes())


def alpha_chain(browser, f):
    page = f.page(browser)
    send(page, PARTIAL)
    expect(page.locator(".compose-status.error-text")).to_contain_text("解锁")
    expect(compose(page)).to_have_value(PARTIAL)
    assert not f.wire
    settings(page, save=True)
    f.describe(page, PARTIAL, DEPTH)
    expect(page.locator(".sent-message")).to_contain_text(DEPTH)
    expect(compose(page)).to_have_value("")
    assert len(f.wire) == 1 and not f.built and not f.states and not f.assets
    f.describe(page, "4 毫米", A, reply=True, effect="drop")
    expect(page.locator("body")).to_contain_text("结果未知")
    expect(compose(page)).to_have_value("4 毫米")
    # Let the periodic read observe that the create capability has disappeared.
    with page.expect_response(lambda r: r.url == URL + f.prefix and r.request.method == "GET") as current:
        pass
    assert current.value.json()["selected_root"]["preview_id"] == f.pid
    expect(button(page, DOWNLOAD)).to_have_count(0)
    expect(page.locator(".model-canvas")).to_have_count(0)
    button(page, "重试上次发送").click()
    opened(page, f)
    assert f.wire[1] == f.wire[2] and len(f.bodies) == len(f.messages) == 2
    assert f.root["input_sha256"] == "8f2a2f8e3031ec5cd00f1a3d4b40109d93d4b6e275f7ff67cdc45fcc35b58fd9"
    root = download(page, f)
    pick_floor(page, f.pid, 84, 54, (42, 27))
    send(page, TEXT)
    expect(page.locator(".conversation")).to_contain_text(QUESTION)
    send(page, ANSWER)
    expect(compose(page)).to_have_value("")
    expect(card(page, f.first)).to_contain_text("槽深 4 → 5.5 mm，槽底 Z -5.5 mm，去料 702.000 mm³")
    select_private(page, f.first)
    first = verify_download(page, f, f.first)
    choose(page, f, f.first)
    send(page, "再深0.5mm")
    expect(compose(page)).to_have_value("")
    expect(card(page, f.second_child)).to_contain_text("槽深 5.5 → 6 mm，槽底 Z -6 mm，去料 234.000 mm³")
    select_private(page, f.second_child)
    second = verify_download(page, f, f.second_child)
    assert len({root, first, second}) == 3 and len(f.gets) == 1 and len(f.wire) == 3
    assert f.settings == ["read", "save"]
    page.reload()
    expect(button(page, DOWNLOAD)).to_be_enabled()
    assert download(page, f) == root
    settings(page)
    assert verify_download(page, f, f.first) == first
    assert verify_download(page, f, f.second_child) == second
    f.verify(page)


@contextmanager
def loopback(f):
    """Read the actual browser headers at the socket, with synthetic responses."""
    observed = []
    auth = {"X-Workbench-Access": TOKEN, "X-Provider-Version": f.version, "X-Selected-Agent": "responses-v1"}

    class Wire(BaseHTTPRequestHandler):
        def respond(self, status, media, content):
            observed.append((self.command, self.path))
            self.send_response(status)
            self.send_header("Content-Type", media)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_POST(self):
            size = int(self.headers.get("Content-Length", "0"))
            if (self.path != f.prefix + "/messages" or not f.configured or not 0 < size < 2048 or
                    self.headers.get("Origin") != URL or self.headers.get("Sec-Fetch-Site") != "same-origin" or
                    self.headers.get("Content-Type") != "application/json" or
                    any(self.headers.get_all(k) != [v] for k, v in auth.items())):
                return self.send_error(403)
            wire = self.rfile.read(size)
            status, row = f.accept(json.loads(wire), wire)
            self.respond(status, "application/json", json.dumps(row).encode())

        def do_GET(self):
            if (not f.ready or self.path != f.path or any(k in self.headers for k in auth) or
                    self.headers.get("Sec-Fetch-Site") != "same-origin"):
                return self.send_error(403)
            f.gets.append(self.path)
            self.respond(200, "application/octet-stream", f.data)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Wire) as server:
        origin = "http://127.0.0.1:" + str(server.server_port)
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        f.loopback = True
        try:
            with patch.object(shared, "URL", origin), patch.object(sys.modules[__name__], "URL", origin):
                yield observed
        finally:
            server.shutdown()
            thread.join()
            f.loopback = False


def beta_full(browser, f):
    with loopback(f) as observed:
        page = f.page(browser)
        settings(page, save=True)
        f.describe(page, BETA, B)
        opened(page, f)
        expect(page.locator(".conversation")).not_to_contain_text(DEPTH)
        assert len(f.messages) == len(f.wire) == 1
        assert f.root["input_sha256"] == "f758a79f0db96ea3ba0c4b48eb36ad89c756ad17293b66f8e08855a6d677a727"
        download(page, f)
        assert observed == [("POST", f.prefix + "/messages"), ("GET", f.path)]
        f.verify(page)


def denied(page, f, text, error, *, retry=False):
    count = len(f.wire)
    compose(page).fill(text)
    button(page, "重试上次发送" if retry else "发送消息").click()
    expect(page.locator(".compose-status.error-text")).to_contain_text(error)
    expect(compose(page)).to_have_value(text)
    assert len(f.wire) == count


def missing_thickness(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, SHORT, THICKNESS, effect="drop")
    expect(page.locator("body")).to_contain_text("结果未知")
    expect(compose(page)).to_have_value(SHORT)
    page.reload()
    expect(page.locator(".sent-message")).to_contain_text(THICKNESS)
    denied(page, f, SHORT, "解锁", retry=True)
    settings(page)
    button(page, "重试上次发送").click()
    expect(compose(page)).to_have_value("")
    assert len(f.wire) == 1 and not f.assets
    expect(page.locator(".sent-message")).not_to_contain_text(DEPTH)
    compose(page).fill("9.5mm")
    switch(page, f.second, f.other)
    expect(page.locator(".sent-message")).to_have_count(0)
    expect(compose(page)).to_have_value("")
    switch(page, f.project, f.sid)
    expect(page.locator(".sent-message")).to_contain_text(THICKNESS)
    expect(compose(page)).to_have_value("9.5mm")
    denied(page, f, "9.5mm", "解锁")
    settings(page)
    f.describe(page, "9.5mm", B, reply=True)
    opened(page, f)
    assert len(f.bodies) == 2
    f.verify(page)


def new_intent(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, PARTIAL, DEPTH)
    expect(page.locator(".sent-message")).to_contain_text(DEPTH)
    compose(page).fill("4 毫米")
    button(page, "模型设置").click()
    dialog = page.get_by_role("dialog", name="模型设置")
    button(dialog, "清除 Key").click()
    expect(dialog.get_by_label("API Base URL")).to_have_value("")
    button(dialog, "关闭").click()
    denied(page, f, "4 毫米", "解锁")
    f.version = uid()
    settings(page, save=True)
    denied(page, f, "4 毫米", "无法核对原追问")
    button(page, "重新描述").click()
    denied(page, f, "4 毫米", "未找到匹配的建根追问")
    f.describe(page, BETA, B)
    opened(page, f)
    assert f.dims == B and f.messages[-1]["source_dispatch"]["reply_to"] is None
    f.verify(page)


def changed_history(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, PARTIAL, DEPTH)
    expect(page.locator(".sent-message")).to_contain_text(DEPTH)
    compose(page).fill("4 毫米")
    switch(page, f.second, f.other)
    f.messages[0]["submission_id"] = uid()
    switch(page, f.project, f.sid)
    expect(page.locator(".sent-message")).to_contain_text(DEPTH)
    settings(page)
    denied(page, f, "4 毫米", "无法核对原追问")
    assert not f.built
    page.close()
    # A clean tab has no acknowledged generation, even with a valid GET.
    page = f.page(browser, empty=False)
    settings(page)
    denied(page, f, "4 毫米", "无法核对原追问")
    button(page, "重新描述").click()
    f.describe(page, ALPHA, A)
    opened(page, f)
    f.verify(page)


def expired_question(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, PARTIAL, DEPTH)
    expect(page.locator(".sent-message")).to_contain_text(DEPTH)
    compose(page).fill("4 毫米")
    switch(page, f.second, f.other)
    f.messages.clear()
    switch(page, f.project, f.sid)
    expect(compose(page)).to_have_value("4 毫米")
    settings(page)
    denied(page, f, "4 毫米", "无法核对原追问")
    button(page, "重新描述").click()
    f.describe(page, BETA, B)
    opened(page, f)
    assert f.messages[0]["source_dispatch"]["reply_to"] is None
    f.verify(page)


def mismatched_root(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, ALPHA, A)
    opened(page, f)
    # A new browser context must not treat a different attempt as this
    # message's result, even when the same, otherwise valid root is listed.
    page.close()
    f.messages[0]["source_dispatch"]["attempt_id"] = uid()
    page = f.page(browser, empty=False)
    expect(page.locator(".sent-message")).to_contain_text("尚未核对建根回执")
    expect(button(page, DOWNLOAD)).to_have_count(0)
    expect(page.locator(".preview-card")).to_have_count(0)
    expect(page.locator(".model-canvas")).to_have_count(0)
    settings(page)
    denied(page, f, TEXT, "无法核对新建根件")
    assert not f.posts and not f.gets
    f.verify(page)


def late_session(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, ALPHA, A, effect="hold")
    expect(page.locator(".conversation-draft")).to_contain_text("正在发送")
    switch(page, f.second, f.other)
    compose(page).fill("保留另一个项目的草稿")
    route, row = f.held
    route.fulfill(status=201, json=row)
    expect(compose(page)).to_have_value("保留另一个项目的草稿")
    expect(button(page, DOWNLOAD)).to_have_count(0)
    expect(page.locator(".model-canvas")).to_have_count(0)
    switch(page, f.project, f.sid)
    expect(compose(page)).to_have_value(ALPHA)
    expect(button(page, "重试上次发送")).to_be_enabled()
    denied(page, f, ALPHA, "解锁", retry=True)
    settings(page)
    button(page, "重试上次发送").click()
    opened(page, f)
    assert len(f.wire) == 1 and not f.gets
    switch(page, f.second, f.other)
    expect(compose(page)).to_have_value("保留另一个项目的草稿")
    f.verify(page)


def wrong_ack(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, ALPHA, A, effect="wrong")
    expect(page.locator("body")).to_contain_text("结果未知")
    expect(compose(page)).to_have_value(ALPHA)
    expect(button(page, DOWNLOAD)).to_have_count(0)
    expect(page.locator(".model-canvas")).to_have_count(0)
    compose(page).fill("这条新草稿不应覆盖重试，也不能被清除")
    button(page, "重试上次发送").click()
    opened(page, f, "这条新草稿不应覆盖重试，也不能被清除")
    assert len(f.wire) == 2 and f.wire[0] == f.wire[1] and len(f.built) == 1
    f.verify(page)


def provisional_ack(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, ALPHA, A, effect="wrong-attempt")
    expect(page.locator(".conversation-draft")).to_contain_text("尚未核对根件和源版本")
    expect(compose(page)).to_have_value(ALPHA)
    expect(button(page, DOWNLOAD)).to_have_count(0)
    expect(page.locator(".model-canvas")).to_have_count(0)
    # A syntactically valid but unverified POST must not count as an
    # independent history read and satisfy its own retry.
    button(page, "重试上次发送").click()
    opened(page, f)
    assert len(f.wire) == 2 and f.wire[0] == f.wire[1] and len(f.bodies) == 1
    f.verify(page)


def busy_registration(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, BETA, B, effect="busy")
    expect(page.locator(".compose-status.error-text")).to_contain_text("重试将沿用原提交")
    assert not f.messages and not f.assets and not f.built
    compose(page).fill("暂存下一条要求")
    expect(button(page, "重试上次发送")).to_be_enabled()
    button(page, "重试上次发送").click()
    opened(page, f, "暂存下一条要求")
    assert len(f.wire) == 2 and f.wire[0] == f.wire[1] and len(f.bodies) == 1
    f.verify(page)


def awaiting_root(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, BETA, B, effect="unbound")
    expect(page.locator(".conversation-draft")).to_contain_text("尚未核对根件和源版本")
    expect(compose(page)).to_have_value(BETA)
    expect(page.locator(".conversation")).not_to_contain_text("已创建可编辑")
    expect(button(page, DOWNLOAD)).to_have_count(0)
    expect(page.locator(".model-canvas")).to_have_count(0)
    expect(page.locator(".preview-card")).to_have_count(0)
    # The selected CAD identity alone is insufficient if revision has moved.
    f.ready, f.stale = True, True
    with page.expect_response(lambda r: r.url == URL + f.preview + "/source-version"):
        pass
    expect(button(page, DOWNLOAD)).to_have_count(0)
    expect(compose(page)).to_have_value(BETA)
    expect(page.locator(".model-canvas")).to_have_count(0)
    f.stale = False
    opened(page, f)
    assert len(f.wire) == 1 and not f.gets
    f.verify(page)


def cold_receipt(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, PARTIAL, DEPTH)
    expect(page.locator(".sent-message")).to_contain_text(DEPTH)
    f.describe(page, "4 毫米", A, reply=True, effect="drop")
    expect(page.locator("body")).to_contain_text("结果未知")
    compose(page).fill("保留这条草稿")
    # The host is gone. A matching archived receipt is still readable,
    # without retrying the model, overwriting the draft or granting access.
    f.history, f.configured = True, False
    page.reload()
    expect(button(page, DOWNLOAD)).to_be_enabled()
    expect(button(page, "重试上次发送")).to_be_disabled()
    expect(compose(page)).to_have_value("保留这条草稿")
    download(page, f)
    assert len(f.wire) == 2 and len(f.built) == 1 and f.settings == ["read", "save"]
    f.messages[-1]["text"] = "4.5 毫米"
    page.reload()
    expect(page.locator(".sent-message")).to_have_count(2)
    expect(button(page, DOWNLOAD)).to_have_count(0)
    expect(compose(page)).to_have_value("保留这条草稿")
    f.verify(page)


def root_assets(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.describe(page, BETA, B)
    opened(page, f)
    for f.transfer in ("short", "wrong", "redirect"):
        with page.expect_request(URL + f.path):
            button(page, DOWNLOAD).click()
        expect(page.locator(".sent-message")).to_contain_text("未下载")
        expect(button(page, DOWNLOAD)).to_be_enabled()
        assert not f.saved and not f.requests
    f.transfer = "hold"
    with page.expect_request(URL + f.path):
        button(page, DOWNLOAD).click()
    switch(page, f.second, f.other)
    expect(button(page, DOWNLOAD)).to_have_count(0)
    f.held.fulfill(body=f.data, content_type="application/octet-stream")
    f.transfer, f.history, f.configured = "ok", True, False
    switch(page, f.project, f.sid)
    expect(page.locator(".conversation-draft")).to_contain_text("当前仅可查看历史")
    assert not f.saved and len(f.gets) == 4
    download(page, f)
    assert len(f.saved) == 1 and len(f.wire) == 1 and not f.requests
    f.verify(page)


def guards(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    expect(button(page, "添加文件")).to_be_disabled()
    denied(page, f, "4 毫米", "未找到匹配的建根追问")
    denied(page, f, "长" * 171, "512 字节")
    compose(page).fill(ALPHA)
    f.available = False
    expect(page.locator(".conversation-draft")).not_to_contain_text("无需上传文件")
    denied(page, f, ALPHA, "无法核对新建请求")
    f.available = True
    expect(page.locator(".conversation-draft")).to_contain_text("无需上传文件")
    denied(page, f, ALPHA, "解锁")
    settings(page)
    f.describe(page, "居中开两个孔", None, effect="reject")
    expect(page.locator(".conversation-draft")).to_contain_text("未能新建根件")
    expect(compose(page)).to_have_value("居中开两个孔")
    assert not f.built and not f.messages and not f.assets
    # A third description is sent verbatim, without numbers assembled by UI.
    f.describe(page, BETA.replace("2.75", "3.25"), (*B[:-1], 325))
    opened(page, f)
    expect(page.locator(".sent-message")).to_contain_text("槽深 3.25 mm")
    f.verify(page)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-dir", type=Path, default=ROOT / "web/dist")
    web_dir = parser.parse_args().web_dir
    assert (web_dir / "index.html").is_file()
    with chromium() as browser:
        for case in (beta_full, alpha_chain, missing_thickness, new_intent, changed_history, expired_question,
                     mismatched_root, late_session, wrong_ack, provisional_ack, busy_registration, awaiting_root,
                     cold_receipt, root_assets, guards):
            with TemporaryDirectory() as directory:
                f = Blank(Path(directory), web_dir)
                try:
                    case(browser, f)
                except Exception:
                    print(case.__name__, "errors", f.errors, "history", len(f.messages), "POSTs", len(f.wire),
                          "builds", len(f.built), "trial messages", len(f.posts), "downloads", len(f.saved))
                    raise
                print(case.__name__, "accepted", len(f.bodies), "POSTs", len(f.wire), "builds", len(f.built),
                      "trial messages", len(f.posts), "downloads", len(f.saved))


if __name__ == "__main__":
    main()

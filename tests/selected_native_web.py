"""Real Chromium controls and downloads, with in-process API replies.

All native bytes here are distinct opaque test data, not FreeCAD documents.
The integrated native producer, database and reopen checks run separately.
"""
import argparse
import json
from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import UUID

from playwright.sync_api import expect

import selected_import_web as shared
from selected_import_web import (
    ANSWER, QUESTION, ROOT, TEXT, TOKEN, Fixture, button, choose_file, chromium,
    digest, file, geometry, pick_floor, send_import, settings, start, switch, uid,
)

MEDIA = "application/octet-stream"
ROOT_BYTES = b"opaque root for different-archive checks"


def descriptor(data):
    return dict(name="model.FCStd", media_type=MEDIA, byte_length=len(data), sha256=digest(data))


def native_headers(rid, data):
    name = "candidate-" + rid + ".FCStd"
    return {"Content-Type": MEDIA, "Content-Disposition": 'attachment; filename="' + name + '"',
            "ETag": '"' + digest(data) + '"', "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}


@contextmanager
def loopback_downloads(f, legacy, ids):
    # Chromium's native download manager can bypass page.route for <a download>.
    # Serve the three old links and inspect the two sibling POSTs on the wire.
    prefix = f.prefix + "/pcb-trials/"
    links = {prefix + legacy + "/artifacts/model." + ext for ext in ("glb", "stl", "brep")}
    paths = {prefix + rid + "/native-download": rid for rid in ids}
    received = []

    class Asset(BaseHTTPRequestHandler):
        def send_file(self, data, headers):
            self.send_response(200)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path not in links or "X-Workbench-Access" in self.headers:
                return self.send_error(404)
            self.send_file(f.assets[self.path], {"Content-Type": MEDIA})

        def do_POST(self):
            rid = paths.get(self.path)
            h = self.headers
            size = int(h.get("Content-Length", "0"))
            if (not rid or rid not in f.receipts or not 0 < size <= 2048
                    or h.get_all("X-Workbench-Access") != [TOKEN] or "X-Provider-Version" in h or "X-Selected-Agent" in h
                    or h.get("Origin") != shared.URL or h.get("Sec-Fetch-Site") != "same-origin"
                    or h.get("Content-Type") != "application/json"):
                return self.send_error(403)
            incoming = json.loads(self.rfile.read(size))
            expected = {key: f.receipts[rid][key] for key in
                        ("project_id", "candidate_id", "manifest_sha256", "confirmation_id")}
            if incoming != dict(**expected, native_sha256=digest(f.native[rid])):
                return self.send_error(409)
            received.append((rid, incoming))
            self.send_file(f.native[rid], native_headers(rid, f.native[rid]))

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Asset) as server:
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            with patch.object(shared, "URL", "http://127.0.0.1:" + str(server.server_port)):
                yield received
        finally:
            server.shutdown()
            thread.join()


class NativeFixture(Fixture):
    def __init__(self, root, web_dir):
        super().__init__(root, web_dir)
        self.work = root
        self.native, self.receipts = {}, {}
        self.confirmations, self.requests, self.saved, self.settings = [], [], [], []
        self.mode = "normal"
        self.enabled = True
        self.base["snapshot"]["artifacts"].append({
            **descriptor(ROOT_BYTES), "download_url": self.preview + "/artifacts/model.FCStd"})

    def status(self, sid):
        data = super().status(sid)
        if sid == self.sid and self.ready and self.enabled:
            data["selected_native_available"] = True
        return data

    def register(self, rid):
        data = ("opaque native test bytes " + rid).encode()
        self.native[rid] = data
        self.states[rid]["candidate"]["native_file"] = descriptor(data)

    def submit(self, route):
        super().submit(route)
        if len(self.messages) == 2 and not self.native:
            self.register(self.messages[-1]["pcb_trial"]["request_id"])

    def record(self, after, *, legacy=False):
        """Independent immutable root messages, not candidate continuations."""
        idx, rid = len(self.messages) + 1, uid()
        directory, child = self.child_path, self.child
        if after != 4.75:
            directory = self.work / ("mesh-" + str(idx))
            child, _, _ = geometry(directory, self.root["cad_identity"]["model_uid"], after, "rect-pocket-v2")
        context = dict(base_preview_id=self.pid, expected_input_revision=1, source_commit_id=self.root["source_commit_id"])
        annotation = dict(id=uid(), text="合成槽底", reference=dict(preview_id=self.pid, kind="face",
                                                              entity_id="Body/" + self.floor["element_id"]))
        self.annotations.append(annotation)
        selected = dict(id=annotation["id"], preview_id=self.pid, source=dict(
            kind="annotation", annotation=annotation, view=dict(point=[36.5, 23, -3.25])))
        self.messages.append(dict(id=idx, submission_id=uid(), role="user", session_id=self.sid, text=f"加深 {after-3.25} 毫米",
                                  source_context=context, source_dispatch=dict(status="disabled"), attachments=[selected],
                                  pcb_trial=dict(request_id=rid, root_message_id=idx)))
        candidate = dict(request_id=rid, candidate_id=child["preview_id"], identity=child,
                         parent=dict(identity=self.root["cad_identity"], manifest_sha256=self.root["manifest_sha256"]),
                         manifest_sha256=digest(("manifest-" + rid).encode()), before_mm=3.25, after_mm=after,
                         pocket_depth_mm=after, floor_z_mm=-after, removed_mm3=228*(after-3.25),
                         artifacts=self.artifacts(directory, self.prefix + "/pcb-trials/" + rid))
        self.states[rid] = dict(session_id=self.sid, project_id=self.project, message_id=idx, root_message_id=idx,
                                request_id=rid, source_context=context, manifest_sha256=self.root["manifest_sha256"],
                                write_supported=False, status="preview_only", confirmation_required=True,
                                missing=[], candidate=candidate)
        if not legacy:
            self.register(rid)
        return rid

    def forward(self, route):
        r = route.request
        assert r.url.startswith(shared.URL + "/")
        path = urlsplit(r.url).path
        assert "model.FCStd" not in path and TOKEN not in r.url
        if path == "/v1/provider":
            action = r.post_data_json["action"]
            self.settings.append(action)
            if r.headers.get("x-workbench-access") != TOKEN:
                return route.fulfill(status=403, json={"error": {"code": "provider_locked"}})
            if self.history:
                assert action == "read" and not self.configured
            if self.mode == "hold-settings":
                assert action == "read" and not self.configured
                self.held, self.mode = route, "normal"
                return
            if action == "clear":
                self.configured = False
                return route.fulfill(json={"configured": False, "selected_only": True})
        if path.endswith(("/confirm", "/native-download")):
            rid, operation = path.split("/")[-2:]
            assert self.enabled and not self.stale and rid in self.native
            assert path == self.prefix + "/pcb-trials/" + rid + "/" + operation
            assert r.method == "POST" and r.url == shared.URL + path
            assert r.headers["content-type"] == "application/json" and r.headers["x-workbench-access"] == TOKEN
            assert "x-provider-version" not in r.headers and "x-selected-agent" not in r.headers
            assert len(r.post_data_buffer) <= 2048 and TOKEN not in r.post_data
            body = r.post_data_json
            c = self.states[rid]["candidate"]
            expected = dict(project_id=self.project, candidate_id=c["candidate_id"], manifest_sha256=c["manifest_sha256"])
            assert expected["manifest_sha256"] != self.root["manifest_sha256"]
            if operation == "confirm":
                submission = body["submission_id"]
                assert body == dict(**expected, submission_id=submission) and str(UUID(submission)) == submission
                self.confirmations.append((rid, body))
                if self.mode == "wrong-confirm":
                    return route.fulfill(status=201, json=dict(**body, status="confirmed", session_id=self.sid,
                                         request_id=uid(), confirmation_id=uid(), write_supported=False))
                replay = rid in self.receipts
                if not replay:
                    receipt = dict(**body, status="confirmed", confirmation_id=uid(), session_id=self.sid,
                                   request_id=rid, write_supported=False)
                    self.receipts[rid] = receipt
                    self.states[rid].update(confirmation_required=False, confirmation=receipt)
                receipt = self.receipts[rid]
                assert receipt["submission_id"] == submission
                if self.mode == "lost-confirm":
                    return route.abort("connectionreset")
                if self.mode == "hold-confirm":
                    self.held, self.mode = (route, receipt), "normal"
                    return
                return route.fulfill(status=200 if replay else 201, json=receipt)
            receipt = self.receipts[rid]
            assert body == dict(**expected, confirmation_id=receipt["confirmation_id"], native_sha256=digest(self.native[rid]))
            assert body["confirmation_id"] != receipt["submission_id"]
            self.requests.append((rid, body))
            if self.mode == "wire":
                return route.continue_()
            if self.mode == "hold":
                self.held = route, rid
                self.mode = "normal"
                return
            return self.respond(route, rid, self.mode)
        return super().forward(route)

    def respond(self, route, rid, mode="normal"):
        data = self.native[rid]
        headers = native_headers(rid, data)
        if mode == "html":
            headers["Content-Type"] = "text/html"
            data = b"<html>DO_NOT_ECHO</html>"
        elif mode == "wrong-id":
            headers["Content-Disposition"] = 'attachment; filename="candidate-' + uid() + '.FCStd"'
        elif mode == "wrong-digest":
            data = data[:-1] + bytes([data[-1] ^ 1])
        elif mode == "sibling":
            data = next(value for key, value in self.native.items() if key != rid)
        elif mode == "root":
            data = ROOT_BYTES
        elif mode == "etag":
            headers["ETag"] = '"' + digest(b"wrong") + '"'
        elif mode == "redirect":
            return route.fulfill(status=302, headers={"Location": shared.URL + "/wrong-target"})
        elif mode in ("denied", "stale"):
            return route.fulfill(status=403 if mode == "denied" else 409,
                                 json={"error": {"code": "invalid", "message": "DO_NOT_ECHO"}})
        return route.fulfill(status=200, headers=headers, body=data)

    def page(self, browser, context=None):
        if self.ready:
            page = context.new_page() if context else browser.new_page(
                viewport={"width": 1580, "height": 970}, service_workers="block")
            page.set_default_timeout(8000)
            page.on("pageerror", lambda e: self.errors.append(str(e)))
            page.route("**/*", self.forward)
            page.goto(shared.URL + "/?project=" + self.project + "&session=" + self.sid)
        else:
            page = start(browser, self)
        page.on("download", lambda d: self.saved.append(d.suggested_filename))
        return page


def card(page, rid):
    return page.locator(f'[data-trial-request="{rid}"]')


def unlock_history(page, *, wrong=False):
    button(page, "模型设置").click()
    dialog = page.get_by_role("dialog", name="模型设置")
    expect(dialog).to_contain_text("本机取件")
    dialog.get_by_label("工作台访问口令").fill("synthetic-wrong" if wrong else TOKEN)
    button(dialog, "解锁").click()
    expect(dialog).to_contain_text("访问口令无效" if wrong else "已解锁本会话")
    expect(dialog.get_by_label("API Key")).to_have_count(0)
    expect(button(dialog, "保存设置")).to_have_count(0)
    button(dialog, "关闭").click()


def verify_download(page, f, rid):
    row = card(page, rid)
    before = len(f.requests)
    with page.expect_download() as event:
        button(row, "下载 FCStd").click()
    item = event.value
    assert item.suggested_filename == "candidate-" + rid + ".FCStd"
    assert len(f.requests) == before + 1 and f.requests[-1][0] == rid
    assert item.url.startswith("blob:" + shared.URL + "/")
    saved = f.work / item.suggested_filename
    item.save_as(saved)
    assert saved.read_bytes() == f.native[rid] and saved.read_bytes() not in (ROOT_BYTES, f.data)
    return digest(saved.read_bytes())


def no_credentials(page, f):
    stored = page.evaluate("JSON.stringify([localStorage, sessionStorage])")
    assert TOKEN not in stored and "fixture-only" not in stored
    assert all(r["confirmation_id"] not in stored for r in f.receipts.values())
    assert not f.errors and not any(p == "/wrong-target" for _, p in f.observed)
    expect(page.locator("body")).not_to_contain_text("DO_NOT_ECHO")


def live_and_cold(browser, f):
    """Unlock first, import, pick, answer, confirm and explicitly download."""
    page = f.page(browser)
    settings(page, save=True)
    f.action = "accept"
    choose_file(page, file(f.data))
    send_import(page)
    expect(page.locator("body")).to_contain_text("可信重建副本")
    pick_floor(page, f.pid, 66, 42, (36.5, 23))
    compose = page.get_by_role("textbox", name="对话草稿")
    compose.fill(TEXT)
    button(page, "发送消息").click()
    expect(page.locator("body")).to_contain_text(QUESTION)
    compose.fill(ANSWER)
    button(page, "发送消息").click()
    expect(page.locator("body")).to_contain_text("结果未知")
    button(page, "重试上次发送").click()
    rid = f.messages[-1]["pcb_trial"]["request_id"]
    row = card(page, rid)
    expect(button(row, "确认此候选")).to_be_enabled()
    expect(row).to_contain_text("选定后可下载此候选的 FCStd 重建副本")
    expect(button(row, "从此候选续改")).to_have_count(0)
    expect(button(row, "下载 FCStd")).to_have_count(0)
    assert not f.confirmations and not f.requests and not f.saved
    f.mode = "lost-confirm"
    button(row, "确认此候选").click()
    expect(row).to_contain_text("未核实选定结果")
    expect(button(row, "下载 FCStd")).to_have_count(0)
    f.mode = "normal"
    button(row, "确认此候选").click()
    expect(button(row, "已选定（私有）")).to_be_disabled()
    assert len(f.confirmations) == 2 and f.confirmations[0] == f.confirmations[1]
    assert len(f.receipts) == 1 and not f.requests and not f.saved
    expected = verify_download(page, f, rid)
    assert len(f.posts) == 3 and len(f.uploads) == 1
    expect(page.locator(".editor-pane[data-focused] .model-canvas")).to_have_attribute("data-preview-id", f.pid)
    no_credentials(page, f)

    button(page, "模型设置").click()
    dialog = page.get_by_role("dialog", name="模型设置")
    button(dialog, "清除 Key").click()
    expect(dialog.get_by_label("API Base URL")).to_have_value("")
    button(dialog, "关闭").click()
    expect(button(row, "下载 FCStd")).to_be_disabled()
    assert f.settings[-1] == "clear" and not f.configured
    page.close()

    f.history = True
    page = f.page(browser)
    row = card(page, rid)
    expect(button(row, "已选定（私有）")).to_be_disabled()
    expect(button(row, "下载 FCStd")).to_be_disabled()
    expect(row).to_contain_text("私有选定和下载无需模型 Key")
    unlock_history(page)
    assert verify_download(page, f, rid) == expected
    expect(page.locator('input[type=file][aria-label="选择 STEP 文件"]')).to_have_attribute("accept", ".step,.stp")
    page.get_by_role("textbox", name="对话草稿").fill(TEXT)
    button(page, "发送消息").click()
    expect(page.locator("body")).to_contain_text("无法核对可编辑副本")
    assert len(f.confirmations) == 2 and len(f.requests) == len(f.saved) == 2
    assert len(f.posts) == 3 and len(f.uploads) == 1 and f.settings[-1] == "read"
    no_credentials(page, f)
    page.close()


def history_and_siblings(browser, f):
    f.ready = f.history = True
    a, b = f.record(4.75), f.record(5.25)
    legacy = f.record(4.75, legacy=True)
    foreign = f.record(4.75)
    f.states[foreign]["candidate"]["native_file"]["download_url"] = "/wrong-target"
    root = f.record(4.75)
    f.states[root]["candidate"]["native_file"] = descriptor(ROOT_BYTES)
    with loopback_downloads(f, legacy, (a, b)) as received:
        with browser.new_context(viewport={"width": 1580, "height": 970}, service_workers="block") as context:
            check_history(browser, context, f, a, b, legacy, foreign, root)
        assert received == f.requests[:4] and [rid for rid, _ in received] == [a, b, a, b]


def check_history(browser, context, f, a, b, legacy, foreign, root):
    page = f.page(browser, context)
    first, second = card(page, a), card(page, b)
    for rid in (a, b, legacy, foreign, root):
        row = card(page, rid)
        expect(button(row, "确认此候选")).to_be_disabled()
        expect(button(row, "下载 FCStd")).to_have_count(0)
        expect(button(row, "从此候选续改")).to_have_count(0)
        expect(row.locator('a[download]')).to_have_count(3)
    for ext in ("glb", "stl", "brep"):
        with page.expect_download() as ordinary:
            card(page, legacy).get_by_role("link", name="下载 " + ext.upper()).click()
        saved = f.work / ("ordinary." + ext)
        ordinary.value.save_as(saved)
        assert saved.read_bytes() == (f.child_path / ("model." + ext)).read_bytes()
    button(card(page, legacy), "查看此候选").click()
    dialog = page.get_by_role("dialog", name="只读试算候选")
    expect(dialog.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=15000)
    for name in ("geometry-index.json", "model.glb"):
        assert ("GET", f.prefix + "/pcb-trials/" + legacy + "/artifacts/" + name) in f.observed
    button(dialog, "关闭候选").click()
    assert not f.requests and not f.confirmations

    unlock_history(page, wrong=True)
    expect(button(first, "确认此候选")).to_be_disabled()
    unlock_history(page)
    for rid in (legacy, foreign, root):
        expect(button(card(page, rid), "确认此候选")).to_be_disabled()
    f.mode = "wrong-confirm"
    button(first, "确认此候选").click()
    expect(first).to_contain_text("未核实选定结果")
    expect(button(first, "下载 FCStd")).to_have_count(0)
    f.mode = "hold-confirm"
    with page.expect_request(lambda r: r.url.endswith("/confirm")):
        button(second, "确认此候选").click()
    expect(button(second, "正在确认…")).to_be_disabled()
    page.get_by_role("navigation", name="用户消息刻度").get_by_role("button").first.click()
    expect(second).to_contain_text("未核实选定结果")
    route, receipt = f.held
    route.fulfill(status=201, json=receipt)
    expect(button(second, "下载 FCStd")).to_have_count(0)
    button(second, "确认此候选").click()
    expect(button(second, "下载 FCStd")).to_be_enabled()
    expect(button(first, "下载 FCStd")).to_have_count(0)
    button(first, "确认此候选").click()
    expect(button(first, "下载 FCStd")).to_be_enabled()
    assert not f.requests and len(f.receipts) == 2
    assert f.confirmations[0] == f.confirmations[3] and f.confirmations[1][0] == b
    assert f.confirmations[1] == f.confirmations[2]
    f.mode = "wire"
    first_digest = verify_download(page, f, a)
    second_digest = verify_download(page, f, b)
    assert first_digest != second_digest and first_digest == verify_download(page, f, a)
    assert [rid for rid, _ in f.requests] == [a, b, a]

    # Share cookies and localStorage, but never the tab's workbench grant.
    sibling = f.page(browser, page.context)
    expect(button(card(sibling, a), "已选定（私有）")).to_be_disabled()
    expect(button(card(sibling, a), "下载 FCStd")).to_be_disabled()
    no_credentials(sibling, f)
    sibling.close()
    expect(button(first, "下载 FCStd")).to_be_enabled()
    assert len(f.requests) == 3

    page.reload()
    expect(button(first, "下载 FCStd")).to_be_disabled()
    expect(button(second, "下载 FCStd")).to_be_disabled()
    unlock_history(page)
    assert second_digest == verify_download(page, f, b)
    assert len(f.confirmations) == 4 and len(f.receipts) == 2
    good = len(f.saved)
    for mode in ("wrong-id", "wrong-digest", "sibling", "root", "html", "etag", "stale", "redirect", "denied"):
        f.mode = mode
        with page.expect_request(lambda r: r.url.endswith("/native-download")):
            button(first, "下载 FCStd").click()
        expect(first).to_contain_text("未下载")
        assert len(f.saved) == good, mode
    expect(button(second, "下载 FCStd")).to_be_disabled()
    unlock_history(page)
    expect(button(second, "下载 FCStd")).to_be_enabled()
    unlock_history(page, wrong=True)
    expect(button(first, "下载 FCStd")).to_be_disabled()
    f.mode = "normal"

    # A private receipt from a different request does not recover this row.
    f.states[a]["confirmation"] = deepcopy(f.receipts[b])
    page.reload()
    expect(page.locator("body")).to_contain_text("无法核对试算状态")
    expect(first).to_have_count(0)
    expect(button(second, "下载 FCStd")).to_be_disabled()
    assert not f.posts and not f.uploads and len(f.saved) == good
    no_credentials(page, f)
    page.close()


def live_without_model(browser, f):
    """A late local settings read cannot reactivate an invalidated root."""
    f.ready = True
    rid = f.record(4.75)
    page = f.page(browser)
    row = card(page, rid)
    expect(button(row, "确认此候选")).to_be_disabled()
    f.mode = "hold-settings"
    button(page, "模型设置").click()
    dialog = page.get_by_role("dialog", name="模型设置")
    dialog.get_by_label("工作台访问口令").fill(TOKEN)
    with page.expect_request(lambda r: r.url.endswith("/v1/provider")):
        button(dialog, "解锁").click()
    f.stale = True
    expect(page.locator("body")).to_contain_text("未能核对重建副本")
    expect(dialog).not_to_be_visible()
    f.held.fulfill(json={"configured": False, "selected_only": True})
    f.stale = False
    expect(button(row, "确认此候选")).to_be_disabled()
    assert not f.confirmations and not f.requests

    button(page, "模型设置").click()
    dialog.get_by_label("工作台访问口令").fill(TOKEN)
    button(dialog, "解锁").click()
    expect(dialog.get_by_label("API Base URL")).to_have_value("")
    expect(button(dialog, "清除 Key")).to_be_disabled()
    button(dialog, "关闭").click()
    button(row, "确认此候选").click()
    expect(button(row, "下载 FCStd")).to_be_enabled()
    assert not f.requests and not f.saved
    verify_download(page, f, rid)
    assert f.settings == ["read", "read"] and not f.configured
    assert not f.posts and not f.uploads
    no_credentials(page, f)
    page.close()


def hold_download(page, f, rid):
    f.mode, f.held = "hold", None
    with page.expect_request(lambda r: r.url.endswith("/native-download")):
        button(card(page, rid), "下载 FCStd").click()
    expect(button(card(page, rid), "正在核对 FCStd…")).to_be_disabled()


def release(f):
    route, rid = f.held
    f.respond(route, rid)
    f.held = None


def late_responses(browser, f):
    f.ready = f.history = True
    a, b = f.record(4.75), f.record(5.25)
    page = f.page(browser)
    expect(card(page, a)).to_be_visible()
    unlock_history(page)
    for rid in (a, b):
        button(card(page, rid), "确认此候选").click()
        expect(button(card(page, rid), "下载 FCStd")).to_be_enabled()
    hold_download(page, f, a)
    verify_download(page, f, b)
    release(f)
    expect(button(card(page, a), "下载 FCStd")).to_be_enabled()
    assert f.saved == ["candidate-" + b + ".FCStd"]

    hold_download(page, f, a)
    page.get_by_role("navigation", name="用户消息刻度").get_by_role("button").last.click()
    expect(button(card(page, a), "下载 FCStd")).to_be_enabled()
    release(f)
    hold_download(page, f, a)
    switch(page, f.second, f.other)
    expect(card(page, a)).to_have_count(0)
    release(f)
    switch(page, f.project, f.sid)
    expect(button(card(page, a), "下载 FCStd")).to_be_disabled()
    assert len(f.saved) == 1
    unlock_history(page)
    hold_download(page, f, b)
    f.stale = True
    expect(page.locator("body")).to_contain_text("未能核对重建副本")
    release(f)
    expect(card(page, b)).to_have_count(0)
    f.stale = False
    expect(button(card(page, b), "下载 FCStd")).to_be_disabled()
    unlock_history(page)
    f.enabled = False
    expect(button(card(page, a), "下载 FCStd")).to_have_count(0)
    expect(card(page, a).locator("a[download]")).to_have_count(3)
    f.enabled = True
    expect(button(card(page, a), "下载 FCStd")).to_be_disabled()
    assert len(f.requests) == 5 and len(f.saved) == 1
    no_credentials(page, f)
    page.close()


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--web-dir", type=Path, default=ROOT / "web/dist")
    web_dir = args.parse_args().web_dir
    assert (web_dir / "index.html").is_file(), "build web first"
    with chromium() as browser:
        for case in (live_and_cold, history_and_siblings, live_without_model, late_responses):
            with TemporaryDirectory() as directory:
                fixture = NativeFixture(Path(directory), web_dir)
                try:
                    case(browser, fixture)
                except Exception:
                    print(case.__name__, "errors", fixture.errors, "mode", fixture.mode,
                          "settings", fixture.settings, "confirm/requests/saved", len(fixture.confirmations),
                          len(fixture.requests), len(fixture.saved))
                    raise
                print(case.__name__, "controlled confirmations", len(fixture.receipts),
                      "native POSTs", len(fixture.requests), "FCStd saves",
                      sum(name.endswith(".FCStd") for name in fixture.saved))


if __name__ == "__main__":
    main()

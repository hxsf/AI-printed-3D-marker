"""Real Chromium and synthetic local message, selection and file responses.

Meshes and face references are generated with CadQuery for the viewer. No API
database, producer, model service, FreeCAD execution or user files are used.
"""
import argparse
from copy import deepcopy
from math import dist
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import cadquery as cq
from playwright.sync_api import expect

from selected_import_web import (
    ANSWER, QUESTION, ROOT, TEXT, URL, archive, button, choose_file, chromium, digest,
    file, geometry, pick_floor, send_import, settings, switch, uid,
)
from selected_native_web import NativeFixture, card, no_credentials, unlock_history, verify_download

COMMAND = "再深1mm"
CHOOSE = "从此候选续改"


def alpha_mesh(directory, model, depth, version):
    directory.mkdir()
    part = cq.Solid.makeBox(80, 50, 12, cq.Vector(0, 0, -12)).cut(
        cq.Solid.makeBox(25, 16, depth, cq.Vector(11, 8, -depth)))
    assert part.isValid() and len(part.Solids()) == 1
    assert abs(part.Volume() - (48000 - 400 * depth)) < 1e-4
    part.exportBrep(str(directory / "model.brep"))
    brep = digest((directory / "model.brep").read_bytes())
    identity = dict(model_uid=model, part_id="Body", version=version, geometry_sha256=brep,
                    preview_id="preview-" + digest((version + brep).encode()))
    index = archive.geometry_index(part, directory, identity, parts=["Body"])
    refs = {"Body/" + item["element_id"]: item["reference"] for key in ("faces", "edges") for item in index[key]}
    floors = [item["reference"] for face, item in zip(part.Faces(), index["faces"], strict=True)
              if dist(face.Center().toTuple(), (23.5, 16, -depth)) < 1e-5 and abs(face.Area() - 400) < 1e-5]
    assert len(floors) == 1
    return identity, refs, floors[0]


class Fixture(NativeFixture):
    def __init__(self, directory, web_dir):
        super().__init__(directory, web_dir)
        self.capability = "live-v1"
        self.mesh = geometry
        self.expected = None
        self.effect = "ok"
        self.wire, self.generated = [], []
        self.hold = None

    def status(self, sid):
        data = super().status(sid)
        if self.ready and self.capability and not self.history and sid == self.sid:
            data["selected_pocket_continuation"] = self.capability
        return data

    def alpha(self):
        self.mesh = alpha_mesh
        self.ready = True
        self.capability = "resume-v1"
        directory = self.work / "alpha"
        ident, self.refs, self.floor = alpha_mesh(
            directory, self.root["cad_identity"]["model_uid"], 4, "rect-pocket-v1")
        self.root.update(cad_identity=ident, depth_mm=4, max_depth_mm=11, floor_area_mm2=400)
        self.base.update(cad_identity=ident, parameters={"units": "mm", "pocket_depth_mm": 4},
                         geometry_refs=[dict(kind="part", entity_id="Body")] +
                         [dict(kind=ref["kind"], entity_id=name) for name, ref in self.refs.items()])
        self.base["snapshot"]["artifacts"] = (self.artifacts(directory, self.preview)
                                             + self.base["snapshot"]["artifacts"][-1:])

    def origin(self, rid):
        c = self.states[rid]["candidate"]
        return dict(kind="candidate", request_id=rid, candidate_id=c["candidate_id"],
                    manifest_sha256=c["manifest_sha256"])

    def context(self):
        return dict(base_preview_id=self.pid, expected_input_revision=1, source_commit_id=self.root["source_commit_id"])

    def add_parent(self, after):
        """A previous root question and its direct answer, as restored by GET."""
        idx, question = len(self.messages) + 1, uid()
        annotation = dict(id=uid(), text="合成槽底", reference=dict(preview_id=self.pid, kind="face",
                                                              entity_id="Body/" + self.floor["element_id"]))
        self.annotations.append(annotation)
        pick = dict(id=annotation["id"], preview_id=self.pid, source=dict(
            kind="annotation", annotation=annotation, view=dict(point=[23.5, 16, -4])))
        self.messages.append(dict(id=idx, submission_id=uid(), role="user", session_id=self.sid, text=TEXT,
                                  source_context=self.context(), source_dispatch=dict(status="disabled"), attachments=[pick],
                                  pcb_trial=dict(request_id=question, root_message_id=idx)))
        self.states[question] = dict(session_id=self.sid, project_id=self.project, message_id=idx, root_message_id=idx,
                                     request_id=question, source_context=self.context(), manifest_sha256=self.root["manifest_sha256"],
                                     write_supported=False, status="rejected", reason="stale_selection", missing=[])
        return self.add_result(uid(), f"{after - 4} 毫米", after, question=question)

    def add_result(self, submission, text, after, *, question=None, parent=None):
        idx, rid = len(self.messages) + 1, uid()
        previous = self.states[parent or question]
        start = previous["root_message_id"]
        directory = self.work / rid
        ident, _, _ = self.mesh(directory, self.root["cad_identity"]["model_uid"], after, "rect-pocket-v2")
        prior = previous["candidate"] if parent else None
        before = prior["after_mm"] if prior else self.root["depth_mm"]
        parent_id = prior["candidate_id"] if prior else self.pid
        ancestor = dict(identity=prior["identity"] if prior else self.root["cad_identity"],
                        manifest_sha256=prior["manifest_sha256"] if prior else self.root["manifest_sha256"])
        edge = dict(root_id=self.pid, parent_id=parent_id, before_mm=before, step_mm=after-before, after_mm=after,
                    total_mm=after-self.root["depth_mm"])
        child = dict(request_id=rid, candidate_id=ident["preview_id"], identity=ident, parent=ancestor,
                     manifest_sha256=digest(("manifest-" + rid).encode()), before_mm=before, after_mm=after,
                     pocket_depth_mm=after, floor_z_mm=-after, removed_mm3=self.root["floor_area_mm2"]*(after-before),
                     artifacts=self.artifacts(directory, self.prefix + "/pcb-trials/" + rid))
        extra = dict(origin=self.origin(parent)) if parent else {}
        self.messages.append(dict(id=idx, submission_id=submission, role="user", session_id=self.sid, text=text,
                                  source_context=self.context(), source_dispatch=dict(status="disabled"), attachments=[],
                                  pcb_trial=dict(request_id=rid, root_message_id=start, **extra)))
        self.states[rid] = dict(session_id=self.sid, project_id=self.project, message_id=idx, root_message_id=start,
                                request_id=rid, source_context=self.context(), manifest_sha256=self.root["manifest_sha256"],
                                write_supported=False, status="preview_only", confirmation_required=True, lineage=edge,
                                missing=[], candidate=child, reply_to=question, **extra)
        self.register(rid)
        return rid

    def submit(self, route):
        r = route.request
        if not self.expected:
            assert self.capability == "live-v1" and not self.history
            return super().submit(route)
        self.auth(r)
        assert self.ready and self.enabled and not self.history and not self.stale
        assert self.capability in ("live-v1", "resume-v1")
        p = self.expected
        assert self.states[p]["candidate"]["before_mm"] == self.root["depth_mm"] and p in self.receipts
        body = r.post_data_json
        submission = str(UUID(body["submission_id"]))
        assert body == dict(submission_id=submission, text=body["text"], attachments=[], source_context=self.context(),
                            pcb_trial=dict(project_id=self.project, manifest_sha256=self.root["manifest_sha256"],
                                           origin=self.origin(p)))
        assert self.receipts[p]["confirmation_id"] not in r.post_data
        assert self.states[p]["candidate"]["native_file"]["sha256"] not in r.post_data
        self.wire.append(r.post_data_buffer)
        for row in self.messages:
            if row["submission_id"] == submission:
                assert self.wire[-1] == self.wire[-2]
                if self.effect == "collide":
                    row = deepcopy(row)
                    row["pcb_trial"]["request_id"] = self.messages[0]["pcb_trial"]["request_id"]
                return route.fulfill(status=200, json=row)
        if self.effect == "range":
            assert body["text"] == "再加深 5.01 毫米"
            return route.fulfill(status=422, json={"error": {"code": "outside_driver_range", "message": "DO_NOT_ECHO"}})
        assert body["text"] == COMMAND
        after = self.states[p]["candidate"]["after_mm"] + 1
        rid = self.add_result(submission, COMMAND, after, parent=p)
        self.generated.append(rid)
        row = deepcopy(self.messages[-1])
        if self.effect == "hold":
            self.hold = route, row
            return
        if self.effect == "drop":
            return route.abort("connectionreset")
        if self.effect == "wrong":
            row["pcb_trial"]["origin"]["request_id"] = uid()
        return route.fulfill(status=201, json=row)


def compose(page):
    return page.get_by_role("textbox", name="对话草稿")


def send(page, text=COMMAND):
    compose(page).fill(text)
    button(page, "发送消息").click()


def select_private(page, rid):
    row = card(page, rid)
    expect(button(row, CHOOSE)).to_have_count(0)
    expect(button(row, "下载 FCStd")).to_have_count(0)
    button(row, "确认此候选").click()
    expect(button(row, "下载 FCStd")).to_be_enabled()


def choose(page, f, rid):
    button(card(page, rid), CHOOSE).click()
    depth = f.states[rid]["candidate"]["after_mm"]
    hint = page.locator("[data-trial-origin]")
    expect(hint).to_have_attribute("data-trial-origin", rid)
    expect(hint).to_contain_text(f"续改来源 · 候选槽深 {depth:g} mm · {rid[:8]}")


def finish(page, f, parent):
    assert len(f.generated) == 1
    rid = f.generated[0]
    row = card(page, rid)
    p = f.states[parent]["candidate"]["after_mm"]
    expect(row).to_contain_text(f"槽深 {p} → {p+1} mm")
    expect(row).to_contain_text(f"去料 {f.root['floor_area_mm2']:.3f} mm³")
    expect(row.locator("..")).to_contain_text(f"续改来源 · 候选槽深 {p} mm · {parent[:8]}")
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    expect(compose(page)).to_have_value("")
    expect(page.locator(".editor-pane[data-focused] .model-canvas")).to_have_attribute("data-preview-id", f.pid)
    assert rid not in f.receipts
    button(row, "查看此候选").click()
    dialog = page.get_by_role("dialog", name="只读试算候选")
    expect(dialog.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=15000)
    button(dialog, "关闭候选").click()
    select_private(page, rid)
    expect(button(row, CHOOSE)).to_be_enabled()
    expect(button(row, CHOOSE)).to_have_attribute("aria-pressed", "false")
    assert f.receipts[parent]["confirmation_id"] != f.receipts[rid]["confirmation_id"]
    assert verify_download(page, f, rid) != verify_download(page, f, parent)
    assert [k for k, _ in f.requests[-2:]] == [rid, parent]
    assert len(f.generated) == 1
    no_credentials(page, f)
    return rid


def live_beta(browser, f):
    page = f.page(browser)
    settings(page, save=True)
    f.action = "accept"
    choose_file(page, file(f.data))
    send_import(page)
    expect(page.locator("body")).to_contain_text("可信重建副本")
    pick_floor(page, f.pid, 66, 42, (36.5, 23))
    send(page, TEXT)
    expect(page.locator("body")).to_contain_text(QUESTION)
    send(page, ANSWER)
    expect(page.locator("body")).to_contain_text("结果未知")
    button(page, "重试上次发送").click()
    parent = f.messages[-1]["pcb_trial"]["request_id"]
    select_private(page, parent)
    assert f.posts[1] == f.posts[2] and f.posts[1]["pcb_trial"]["reply_to"] == f.messages[0]["pcb_trial"]["request_id"]
    assert "origin" not in f.posts[1]["pcb_trial"]
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    choose(page, f, parent)
    f.expected = parent
    stage = "queued"

    def progress(route):
        if not f.generated or not route.request.url.endswith("/" + f.generated[0]) or stage == "preview_only":
            return route.fallback()
        assert route.request.method == "GET"
        state = dict(f.states[f.generated[0]], status=stage)
        del state["candidate"], state["confirmation_required"]
        return route.fulfill(json=state)

    page.route(URL + f.prefix + "/pcb-trials/*", progress)
    send(page)
    expect(compose(page)).to_have_value("")
    expect(page.locator("body")).to_contain_text("本地试算已排队")
    expect(card(page, f.generated[0])).to_have_count(0)
    stage = "running"
    expect(page.locator("body")).to_contain_text("正在本地试算")
    expect(card(page, f.generated[0])).to_have_count(0)
    stage = "preview_only"
    q = finish(page, f, parent)
    assert f.states[q]["lineage"]["total_mm"] == 2.5 and f.states[q]["candidate"]["removed_mm3"] == 228
    assert len(f.wire) == 1 and len(f.uploads) == 1
    page.close()


def cold_alpha(browser, f):
    f.alpha()
    a = f.add_parent(6)
    b = f.add_parent(5.5)
    f.history = True
    page = f.page(browser)
    expect(button(card(page, a), "确认此候选")).to_be_disabled()
    unlock_history(page)
    for rid in (a, b):
        select_private(page, rid)
        expect(button(card(page, rid), CHOOSE)).to_have_count(0)
    before = verify_download(page, f, a)
    page.close()

    # Same immutable rows. A new browser context and unconfigured live service.
    f.history = False
    f.version = uid()
    page = f.page(browser)
    first, sibling = card(page, a), card(page, b)
    expect(button(first, CHOOSE)).to_be_disabled()
    settings(page, save=True)
    expect(button(first, CHOOSE)).to_be_enabled()
    expect(button(sibling, CHOOSE)).to_be_enabled()
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    assert not f.posts and not f.uploads and not f.wire
    f.expected = a
    send(page)
    expect(page.locator("body")).to_contain_text("恢复模式仅支持从已私有选定的盲槽候选续改")
    choose(page, f, b)
    button(page, "取消续改").click()
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    expect(compose(page)).to_have_value(COMMAND)
    choose(page, f, a)
    page.reload()
    expect(page.locator("[data-trial-origin]")).to_have_attribute("data-trial-origin", a)
    expect(button(first, CHOOSE)).to_be_disabled()
    assert not f.wire
    settings(page)
    expect(button(first, CHOOSE)).to_be_enabled()
    f.effect = "range"
    send(page, "再加深 5.01 毫米")
    expect(page.locator("body")).to_contain_text("加深量超出可调范围")
    expect(compose(page)).to_have_value("再加深 5.01 毫米")
    assert not f.generated
    f.effect = "drop"
    send(page)
    expect(page.locator("body")).to_contain_text("结果未知")
    expect(button(sibling, CHOOSE)).to_be_disabled()
    expect(page.locator("[data-trial-origin]")).to_have_attribute("data-trial-origin", a)
    button(page, "重试上次发送").click()
    expect(compose(page)).to_have_value("")
    q = finish(page, f, a)
    assert len(f.wire) == 3 and f.wire[1] == f.wire[2]
    assert f.states[q]["lineage"] == dict(root_id=f.pid, parent_id=f.origin(a)["candidate_id"],
                                          before_mm=6, step_mm=1, after_mm=7, total_mm=3)
    assert f.states[q]["candidate"]["removed_mm3"] == 400
    page.close()

    f.history, f.configured = True, False
    page = f.page(browser)
    expect(button(card(page, q), "下载 FCStd")).to_be_disabled()
    unlock_history(page)
    expect(button(page, CHOOSE)).to_have_count(0)
    assert verify_download(page, f, a) == before
    assert verify_download(page, f, q) == digest(f.native[q])
    assert len(f.receipts) == 3 and len(f.generated) == 1 and len(f.wire) == 3
    assert not f.posts and not f.uploads
    no_credentials(page, f)
    page.close()


def ready_alpha(browser, f):
    f.alpha()
    parent = f.add_parent(6)
    f.expected = parent
    page = f.page(browser)
    expect(button(card(page, parent), "确认此候选")).to_be_disabled()
    settings(page, save=True)
    select_private(page, parent)
    choose(page, f, parent)
    return page, parent


def late_session(browser, f):
    page, p = ready_alpha(browser, f)
    f.effect = "hold"
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/messages")):
        send(page)
    expect(page.locator(".conversation-draft")).to_contain_text("正在发送")
    switch(page, f.second, f.other)
    expect(card(page, p)).to_have_count(0)
    compose(page).fill("普通项目本地文字")
    route, saved = f.hold
    route.fulfill(status=201, json=saved)
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    expect(compose(page)).to_have_value("普通项目本地文字")
    assert not f.requests and len(f.wire) == 1

    # The accepted result is now in history. Reconcile by submission after
    # reauthorization, with no second POST and no automatic confirmation.
    switch(page, f.project, f.sid)
    expect(button(page, "重试上次发送")).to_be_enabled()
    expect(page.locator("[data-trial-origin]")).to_have_attribute("data-trial-origin", p)
    expect(compose(page)).to_have_value(COMMAND)
    expect(button(card(page, p), "下载 FCStd")).to_be_disabled()
    button(page, "重试上次发送").click()
    expect(page.locator("body")).to_contain_text("续改来源或授权已变化")
    settings(page)
    button(page, "重试上次发送").click()
    expect(compose(page)).to_have_value("")
    finish(page, f, p)
    assert len(f.wire) == 1
    switch(page, f.second, f.other)
    expect(compose(page)).to_have_value("普通项目本地文字")
    page.close()


def guards(browser, f):
    page, p = ready_alpha(browser, f)
    draft = page.locator(".conversation-draft")
    row = card(page, p)
    choose_file(page, file(b"ISO-10303-21;END-ISO-10303-21;", "bad.step"))
    send(page)
    expect(draft.get_by_role("alert")).to_contain_text("请先取消指定回复、附件或新选区")
    button(page, "移除文件 bad.step").click()
    pick_floor(page, f.pid, 80, 50, (23.5, 16))
    expect(draft.get_by_role("checkbox")).to_be_checked()
    send(page)
    expect(draft.get_by_role("alert")).to_contain_text("请先取消指定回复、附件或新选区")
    draft.get_by_role("checkbox").uncheck()
    assert not f.wire and not f.uploads
    f.capability = None
    expect(button(row, CHOOSE)).to_have_count(0, timeout=9000)
    send(page)
    expect(draft.get_by_role("alert")).to_contain_text("续改来源或授权已变化")
    expect(compose(page)).to_have_value(COMMAND)
    f.capability = "resume-v1"
    expect(button(row, CHOOSE)).to_be_disabled(timeout=9000)
    settings(page)
    expect(button(row, CHOOSE)).to_be_enabled()
    f.stale = True
    expect(draft).to_contain_text("未能核对重建副本", timeout=9000)
    send(page)
    expect(draft.get_by_role("alert")).to_contain_text("无法核对可编辑副本")
    expect(compose(page)).to_have_value(COMMAND)
    assert not f.wire and not f.uploads and not f.generated and not f.posts
    no_credentials(page, f)
    page.close()


def wrong_ack(browser, f):
    page, p = ready_alpha(browser, f)
    f.effect = "wrong"
    send(page)
    expect(page.locator("body")).to_contain_text("结果未知")
    expect(page.locator("[data-trial-origin]")).to_have_attribute("data-trial-origin", p)
    expect(compose(page)).to_have_value(COMMAND)
    f.effect = "collide"
    with page.expect_response(lambda r: r.url.endswith("/messages") and r.request.method == "POST"):
        button(page, "重试上次发送").click()
    expect(page.locator(".conversation-draft")).to_contain_text("结果未知")
    expect(compose(page)).to_have_value(COMMAND)
    f.effect = "ok"
    button(page, "重试上次发送").click()
    expect(compose(page)).to_have_value("")
    assert len(f.wire) == 3 and f.wire[0] == f.wire[1] == f.wire[2]
    q = finish(page, f, p)
    # A superficially plausible history row with the wrong parent depth
    # must lose all Q actions. P still has its own four assets and download.
    f.states[q]["candidate"]["before_mm"] = f.root["depth_mm"]
    page.reload()
    expect(button(card(page, p), "下载 FCStd")).to_be_disabled()
    expect(page.locator("body")).to_contain_text("暂时无法核对试算状态")
    expect(card(page, q)).to_have_count(0)
    settings(page)
    verify_download(page, f, p)
    assert len(f.wire) == 3
    no_credentials(page, f)
    page.close()


def changed_source(browser, f):
    page, p = ready_alpha(browser, f)
    draft = page.locator(".conversation-draft")
    row = card(page, p)
    compose(page).fill(COMMAND)
    # All public origin fields and the depth are unchanged. The private
    # selection receipt has changed since the explicit action.
    f.receipts[p]["confirmation_id"] = uid()
    page.reload()
    expect(button(row, CHOOSE)).to_be_disabled()
    settings(page)
    expect(button(row, CHOOSE)).to_be_enabled()
    expect(button(row, CHOOSE)).to_have_attribute("aria-pressed", "false")
    expect(page.locator("[data-trial-origin]")).to_contain_text("尚未核对指定候选")
    expect(draft).to_contain_text("请核对来源和模型授权")
    button(page, "发送消息").click()
    expect(draft.get_by_role("alert")).to_contain_text("续改来源或授权已变化")
    assert not f.wire
    choose(page, f, p)
    expect(button(row, CHOOSE)).to_have_attribute("aria-pressed", "true")
    expect(draft).to_contain_text("请说明要再加深多少毫米")
    f.effect = "drop"
    button(page, "发送消息").click()
    expect(draft).to_contain_text("结果未知")
    assert len(f.wire) == 1
    # Even a successful history lookup cannot silently replace the file of
    # the pending request, which may have already been accepted.
    f.states[p]["candidate"]["native_file"]["sha256"] = digest(b"another file")
    page.reload()
    expect(button(row, "下载 FCStd")).to_be_disabled()
    settings(page)
    button(page, "重试上次发送").click()
    expect(draft.get_by_role("alert")).to_contain_text("续改来源或授权已变化")
    expect(compose(page)).to_have_value(COMMAND)
    assert len(f.wire) == 1 and len(f.generated) == 1 and not f.requests
    no_credentials(page, f)
    page.close()


def closed_view(browser, f):
    page, p = ready_alpha(browser, f)
    row = card(page, p)
    page.locator('.editor-pane[data-focused] .tab[data-active] [aria-label^="关闭标签 "]').click()
    expect(page.locator(".editor-pane .model-canvas")).to_have_count(0)
    expect(button(row, CHOOSE)).to_be_disabled()
    send(page)
    expect(page.locator(".conversation-draft").get_by_role("alert")).to_contain_text("请返回原会话的重建根版")
    expect(compose(page)).to_have_value(COMMAND)
    expect(page.locator("[data-trial-origin]")).to_have_attribute("data-trial-origin", p)
    assert not f.posts and not f.wire
    no_credentials(page, f)
    page.close()


def cleared_model(browser, f):
    page, p = ready_alpha(browser, f)
    f.effect = "hold"
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/messages")):
        send(page)
    draft = page.locator(".conversation-draft")
    expect(draft).to_contain_text("正在发送")
    button(page, "模型设置").click()
    dialog = page.get_by_role("dialog", name="模型设置")
    button(dialog, "清除 Key").click()
    expect(dialog.get_by_label("API Base URL")).to_have_value("")
    button(dialog, "关闭").click()
    expect(draft).to_contain_text("结果未知")
    expect(button(card(page, p), "下载 FCStd")).to_be_disabled()
    assert not f.configured
    route, saved = f.hold
    route.fulfill(status=201, json=saved)
    button(page, "重试上次发送").click()
    expect(draft).to_contain_text("续改来源或授权已变化")
    f.version = uid()
    settings(page, save=True)
    expect(button(card(page, p), CHOOSE)).to_be_disabled()
    button(page, "重试上次发送").click()
    expect(draft).to_contain_text("请编辑正文并重新选择候选")
    expect(compose(page)).to_have_value(COMMAND)
    compose(page).fill("再加深 0.5 毫米")
    expect(button(page, "发送消息")).to_be_enabled()
    expect(button(card(page, p), "下载 FCStd")).to_be_enabled()
    expect(draft).to_contain_text("请核对来源和模型授权")
    assert len(f.wire) == 1 and not f.requests
    no_credentials(page, f)
    page.close()


def late_sibling(browser, f):
    f.alpha()
    p, s = f.add_parent(6), f.add_parent(5.5)
    f.expected = p
    page = f.page(browser)
    expect(button(card(page, p), "确认此候选")).to_be_disabled()
    settings(page, save=True)
    select_private(page, p)
    select_private(page, s)
    held = []
    page.route("**/pcb-trials/" + s, lambda route: held.append(route))
    page.reload()
    expect(button(card(page, p), CHOOSE)).to_be_disabled()
    settings(page)
    choose(page, f, p)
    f.effect = "hold"
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/messages")):
        send(page)
    expect(page.locator(".conversation-draft")).to_contain_text("正在发送")
    # A later confirmed sibling can finish loading during the send. It must
    # neither replace the chosen parent nor invalidate its unchanged proof.
    assert len(held) == 1
    held[0].fulfill(json=f.states[s])
    expect(button(card(page, s), CHOOSE)).to_be_disabled()
    expect(page.locator("[data-trial-origin]")).to_have_attribute("data-trial-origin", p)
    route, saved = f.hold
    route.fulfill(status=201, json=saved)
    expect(compose(page)).to_have_value("")
    assert len(f.wire) == len(f.generated) == 1
    expect(card(page, f.generated[0])).to_contain_text("槽深 6 → 7 mm")
    no_credentials(page, f)
    page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-dir", type=Path, default=ROOT / "web/dist")
    web_dir = parser.parse_args().web_dir
    assert (web_dir / "index.html").is_file(), "build web first"
    with chromium() as browser:
        for case in (live_beta, cold_alpha, late_session, guards, wrong_ack, changed_source, closed_view,
                     cleared_model, late_sibling):
            with TemporaryDirectory() as tmp:
                f = Fixture(Path(tmp), web_dir)
                try:
                    case(browser, f)
                except Exception:
                    print(case.__name__, "errors", f.errors, "messages", len(f.messages),
                          "settings", f.settings, "requests", len(f.wire))
                    raise
                print(case.__name__, "controlled continuation attempts", len(f.wire),
                      "generated rows", len(f.generated), "confirmed rows", len(f.receipts),
                      "native saves", len(f.saved))


if __name__ == "__main__":
    main()

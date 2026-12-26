"""Production Web in Chromium with synthetic local receipts and CadQuery meshes.

No provider, API database, CAD host, real FCStd file, device or credentials.
"""
import argparse
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from playwright.sync_api import expect

from selected_continuation_web import (
    CHOOSE, COMMAND, ROOT, URL, Fixture, button, card, choose, choose_file, chromium,
    compose, file, finish, no_credentials, pick_floor, select_private, send, settings,
    switch, uid, unlock_history, verify_download,
)

ASK = "再深一点"
ANSWER = "1 mm"
QUESTION = "请补充槽的加深量（毫米）。"
RESELECT = "这条追问针对 6 mm 候选，请选回该候选再补答"


class Questions(Fixture):
    asks = (ASK,)
    answers = {ANSWER: 1, "5.00 毫米": 5}
    commands = {COMMAND: 1}

    def __init__(self, directory, web_dir):
        super().__init__(directory, web_dir)
        self.alpha()
        self.p = self.add_parent(6)
        self.s = self.add_parent(5.5)
        self.questions = []
        self.bodies = {}
        self.expected = None

    def ask(self, submission, p, text):
        idx, rid = len(self.messages) + 1, uid()
        root = self.states[p]["root_message_id"]
        before = self.states[p]["candidate"]["after_mm"]
        link = dict(request_id=rid, root_message_id=root, origin=self.origin(p))
        self.messages.append(dict(id=idx, session_id=self.sid, role="user", submission_id=submission, text=text,
                                  attachments=[], source_context=self.context(), source_dispatch=dict(status="disabled"),
                                  pcb_trial=deepcopy(link)))
        self.states[rid] = dict(**link, session_id=self.sid, project_id=self.project, message_id=idx, reply_to=None,
                                source_context=self.context(), manifest_sha256=self.root["manifest_sha256"],
                                status="awaiting_input", question=QUESTION, write_supported=False, missing=["operand_mm"],
                                decision=dict(kind="ask", missing=["operand_mm"]),
                                lineage=dict(root_id=self.pid, parent_id=self.origin(p)["candidate_id"],
                                             before_mm=before, step_mm=None, after_mm=None, total_mm=None))
        self.questions.append(rid)

    def submit(self, route):
        r = route.request
        self.wire.append(r.post_data_buffer)
        assert self.expected is not None, "the composer must stop this send locally"
        self.auth(r)
        assert self.ready and self.enabled and not self.stale and not self.history
        assert self.capability in ("resume-v1", "live-v1")
        text, p, reply = self.expected
        assert (p in (self.p, self.s) or p in self.generated) and p in self.receipts
        submission = str(UUID(r.post_data_json["submission_id"]))
        target = dict(project_id=self.project, manifest_sha256=self.root["manifest_sha256"], origin=self.origin(p))
        if reply:
            target.update(reply_to=reply)
        assert r.post_data_json == dict(submission_id=submission, text=text, attachments=[], pcb_trial=target,
                                        source_context=self.context())
        self.expected = None
        if self.effect == "outside":
            assert not reply and submission not in self.bodies
            assert self.states[p]["candidate"]["after_mm"] + self.commands[text] > self.root["max_depth_mm"]
            return route.fulfill(status=422, json={"error": {"code": "outside_driver_range", "message": "DO_NOT_ECHO"}})
        if submission in self.bodies:
            assert self.bodies[submission] == self.wire[-1]
            row, = [item for item in self.messages if item["submission_id"] == submission]
            if self.effect == "hold":
                self.hold = route, row
                return
            return route.fulfill(status=200, json=row)
        self.bodies[submission] = self.wire[-1]
        if reply:
            assert text in self.answers and self.questions[-1] == reply
            assert self.messages[-1]["pcb_trial"]["request_id"] == reply
            assert self.states[reply]["origin"] == self.origin(p)
            assert self.states[reply]["status"] == "awaiting_input"
        for previous in self.questions:
            self.states[previous].update(status="rejected", reason="stale_selection", missing=[])
            self.states[previous].pop("question", None)
        if text in self.asks:
            assert not reply
            self.ask(submission, p, text)
        else:
            assert reply or text in self.commands
            before = self.states[p]["candidate"]["after_mm"]
            step = self.answers[text] if reply else self.commands[text]
            q = self.add_result(submission, text, before + step, parent=p)
            self.states[q].update(decision=dict(kind="edit", selection_id=uid(), driver_id="Pocket.Length",
                                                op="add", operand_mm=step))
            if reply:
                self.states[q]["reply_to"] = reply
                self.messages[-1]["pcb_trial"]["reply_to"] = reply
            self.generated.append(q)
        row = deepcopy(self.messages[-1])
        effect, self.effect = self.effect, "ok"
        if effect == "hold":
            self.hold = route, row
            return
        if effect == "drop":
            return route.abort("connectionreset")
        if effect == "wrong-reply":
            row["pcb_trial"]["reply_to"] = self.s
        return route.fulfill(status=201, json=row)


def initial(browser, f):
    page = f.page(browser)
    expect(button(card(page, f.p), "确认此候选")).to_be_disabled()
    settings(page, save=True)
    select_private(page, f.p)
    select_private(page, f.s)
    choose(page, f, f.p)
    assert not f.wire and not f.requests
    return page


def post(page, f, text, *, p=None, reply=None, effect="ok", retry=False, retained=""):
    f.expected = text, p or f.p, reply
    f.effect = effect
    before = len(f.wire)
    with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/messages")):
        if retry:
            button(page, "重试上次发送").click()
        else:
            send(page, text)
    draft = page.locator(".conversation-draft")
    if effect in ("drop", "wrong-reply"):
        expect(draft.get_by_role("alert")).to_contain_text("结果未知")
        expect(compose(page)).to_have_value(text)
    elif effect == "hold":
        expect(draft).to_contain_text("正在发送")
    elif effect == "outside":
        expect(draft.get_by_role("alert")).to_contain_text("加深量超出可调范围")
        expect(compose(page)).to_have_value(text)
    else:
        expect(compose(page)).to_have_value(retained)
    assert f.expected is None and len(f.wire) == before + 1


def blocked(page, f, text, explanation):
    assert f.expected is None
    before = len(f.wire), len(f.messages), len(f.generated)
    send(page, text)
    expect(page.locator(".conversation-draft").get_by_role("alert")).to_contain_text(explanation)
    expect(compose(page)).to_have_value(text)
    assert before == (len(f.wire), len(f.messages), len(f.generated))


def answering(page, f):
    row = page.locator(".sent-message").last
    expect(row).to_contain_text(QUESTION)
    expect(row).to_contain_text(f"续改来源 · 候选槽深 6 mm · {f.p[:8]}")
    expect(row.locator("[data-trial-request]")).to_have_count(0)
    expect(button(row, "确认此候选")).to_have_count(0)
    expect(button(row, "下载 FCStd")).to_have_count(0)
    expect(button(row, "补答此试算")).to_be_enabled()
    hint = page.locator("[data-trial-origin]")
    expect(hint).to_have_attribute("data-trial-origin", f.p)
    expect(hint).to_contain_text(f"正在补答 · 槽深 6 mm · {f.p[:8]}")
    expect(page.locator(".conversation-draft").get_by_role("alert")).to_have_count(0)
    expect(button(card(page, f.s), CHOOSE)).to_be_enabled()
    assert not f.generated and not f.requests


def ask_parent(browser, f):
    page = initial(browser, f)
    post(page, f, ASK)
    answering(page, f)
    return page, f.questions[0]


def two_turns(browser, f):
    page, h = ask_parent(browser, f)
    post(page, f, ANSWER, reply=h)
    q = finish(page, f, f.p)
    assert len(f.bodies) == len(f.wire) == 2
    assert f.states[q]["lineage"] == dict(root_id=f.pid, parent_id=f.origin(f.p)["candidate_id"],
                                          before_mm=6, step_mm=1, after_mm=7, total_mm=3)
    assert f.states[q]["candidate"]["removed_mm3"] == 400
    page.close()

    # H is now stale but its original immutable decision still anchors Q.
    f.history, f.configured = True, False
    page = f.page(browser)
    expect(button(card(page, q), "下载 FCStd")).to_be_disabled()
    unlock_history(page)
    expect(button(page, CHOOSE)).to_have_count(0)
    expect(button(page, "补答此试算")).to_have_count(0)
    expect(card(page, q)).to_contain_text("槽深 6 → 7 mm")
    assert len({verify_download(page, f, k) for k in (f.p, f.s, q)}) == 3
    assert len(f.wire) == 2
    no_credentials(page, f)
    page.close()


def inspect(page, rid):
    button(card(page, rid), "查看此候选").click()
    dialog = page.get_by_role("dialog", name="只读试算候选")
    expect(dialog.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=15000)
    button(dialog, "关闭候选").click()


def view_sibling(browser, f):
    page, h = ask_parent(browser, f)
    compose(page).fill(ANSWER)
    inspect(page, f.p)
    answering(page, f)
    inspect(page, f.s)
    expect(compose(page)).to_have_value(ANSWER)
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    expect(page.locator("[data-pocket-question]")).to_contain_text(RESELECT)
    blocked(page, f, ANSWER, RESELECT)
    assert len(f.wire) == 1
    page.reload()
    expect(button(card(page, f.p), CHOOSE)).to_be_disabled()
    settings(page)
    expect(page.locator("[data-pocket-question]")).to_contain_text(RESELECT)
    expect(compose(page)).to_have_value(ANSWER)
    blocked(page, f, ANSWER, RESELECT)
    button(page, "补答此试算").click()
    answering(page, f)
    expect(compose(page)).to_have_value(ANSWER)
    post(page, f, ANSWER, reply=h)
    finish(page, f, f.p)
    assert len(f.wire) == 2
    page.close()


def choose_sibling(browser, f):
    page, h = ask_parent(browser, f)
    compose(page).fill(ANSWER)
    choose(page, f, f.s)
    expect(compose(page)).to_have_value(ANSWER)
    expect(page.locator("[data-pocket-question]")).to_contain_text(RESELECT)
    blocked(page, f, ANSWER, RESELECT)
    button(card(page, f.p), CHOOSE).click()
    answering(page, f)
    expect(compose(page)).to_have_value(ANSWER)
    post(page, f, ANSWER, reply=h)
    finish(page, f, f.p)
    assert len(f.wire) == 2
    page.close()


def sibling_branch(browser, f):
    page, h = ask_parent(browser, f)
    choose(page, f, f.s)
    blocked(page, f, ANSWER, RESELECT)
    post(page, f, COMMAND, p=f.s)
    q = finish(page, f, f.s)
    assert len(f.wire) == 2 and f.states[h]["reason"] == "stale_selection"
    assert f.states[q]["lineage"]["after_mm"] == 6.5 and "reply_to" not in f.messages[-1]["pcb_trial"]
    expect(button(page, "补答此试算")).to_have_count(0)
    choose(page, f, f.p)
    blocked(page, f, ANSWER, "未找到匹配的候选追问")
    assert len(f.wire) == 2
    page.close()


def replay(browser, f):
    page = initial(browser, f)
    post(page, f, ASK, effect="drop")
    post(page, f, ASK, retry=True)
    answering(page, f)
    h, = f.questions
    post(page, f, ANSWER, reply=h, effect="drop")
    expect(button(card(page, f.s), CHOOSE)).to_be_disabled()
    compose(page).fill("2 mm")
    inspect(page, f.s)
    expect(page.locator(".conversation-draft").get_by_role("alert")).to_contain_text("结果未知")
    post(page, f, ANSWER, reply=h, retry=True, retained="2 mm")
    compose(page).fill("")
    finish(page, f, f.p)
    a, b, c, d = f.wire
    assert a == b and c == d and a != c and len(f.bodies) == 2
    assert len(f.questions) == 1 and len(f.generated) == 1
    page.close()


def refresh(browser, f):
    page, h = ask_parent(browser, f)
    compose(page).fill(ANSWER)
    page.reload()
    expect(button(card(page, f.p), CHOOSE)).to_be_disabled()
    expect(button(page, "补答此试算")).to_be_disabled()
    expect(compose(page)).to_have_value(ANSWER)
    blocked(page, f, ANSWER, "续改来源或授权已变化")
    settings(page)
    answering(page, f)
    post(page, f, ANSWER, reply=h, effect="drop")
    page.reload()
    expect(button(card(page, f.p), "下载 FCStd")).to_be_disabled()
    settings(page)
    expect(card(page, f.generated[0])).to_contain_text("槽深 6 → 7 mm")
    button(page, "重试上次发送").click()
    expect(compose(page)).to_have_value("")
    assert len(f.wire) == 2  # Reconciled from immutable history, no second POST.
    finish(page, f, f.p)
    page.close()


def change_model(browser, f):
    page, h = ask_parent(browser, f)
    compose(page).fill(ANSWER)
    button(page, "模型设置").click()
    dialog = page.get_by_role("dialog", name="模型设置")
    button(dialog, "清除 Key").click()
    expect(dialog.get_by_label("API Base URL")).to_have_value("")
    button(dialog, "关闭").click()
    expect(button(page, "补答此试算")).to_be_disabled()
    blocked(page, f, ANSWER, "续改来源或授权已变化")
    f.version = uid()
    settings(page, save=True)
    expect(button(page, "补答此试算")).to_be_disabled()
    blocked(page, f, ANSWER, "续改来源或授权已变化")
    choose(page, f, f.p)
    blocked(page, f, ANSWER, "无法核对追问时")
    assert len(f.wire) == 1
    post(page, f, ASK)
    answering(page, f)
    assert len(f.questions) == 2 and f.questions[-1] != h
    post(page, f, ANSWER, reply=f.questions[-1])
    finish(page, f, f.p)
    page.close()


def wrong_confirmation(browser, f):
    page, h = ask_parent(browser, f)
    compose(page).fill(ANSWER)
    f.receipts[f.p]["confirmation_id"] = uid()
    page.reload()
    expect(button(card(page, f.p), CHOOSE)).to_be_disabled()
    settings(page)
    expect(button(page, "补答此试算")).to_be_disabled()
    expect(compose(page)).to_have_value(ANSWER)
    blocked(page, f, ANSWER, "续改来源或授权已变化")
    choose(page, f, f.p)
    blocked(page, f, ANSWER, "无法核对追问时")
    assert len(f.wire) == 1 and f.questions == [h] and not f.generated
    no_credentials(page, f)
    page.close()


def lost_context(browser, f):
    page, h = ask_parent(browser, f)
    page.close()
    page = f.page(browser)
    expect(button(card(page, f.p), CHOOSE)).to_be_disabled()
    settings(page)
    expect(button(page, "补答此试算")).to_be_disabled()
    blocked(page, f, ANSWER, "无法核对追问时")
    choose(page, f, f.p)
    blocked(page, f, ANSWER, "无法核对追问时")
    assert len(f.wire) == 1 and f.questions == [h] and not f.generated
    no_credentials(page, f)
    page.close()


def invalid_answers(browser, f):
    page = initial(browser, f)
    blocked(page, f, ANSWER, "未找到匹配的候选追问")
    post(page, f, ASK)
    answering(page, f)
    for text in ("取消", "改成7mm", "再深1mm", "0", "1.001 mm", "1 和 2 mm", "-1", "+1", "1e0", "1 cm"):
        blocked(page, f, text, "请只补充一个正的加深量")
    for text in ("5.01 mm", "6毫米"):
        blocked(page, f, text, "加深量超出可调范围")
    choose_file(page, file(b"ISO-10303-21;\nEND-ISO-10303-21;", "other.step"))
    blocked(page, f, ANSWER, "请先取消指定回复、附件或新选区")
    button(page, "移除文件 other.step").click()
    answering(page, f)
    assert not f.steps and not f.uploads and len(f.wire) == 1
    post(page, f, ANSWER, reply=f.questions[-1])
    finish(page, f, f.p)
    page.close()


def late_question(browser, f):
    page = initial(browser, f)
    post(page, f, ASK, effect="hold")
    switch(page, f.second, f.other)
    expect(card(page, f.p)).to_have_count(0)
    compose(page).fill("另一个会话的草稿")
    route, row = f.hold
    route.fulfill(status=201, json=row)
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    expect(button(page, "补答此试算")).to_have_count(0)
    expect(compose(page)).to_have_value("另一个会话的草稿")
    switch(page, f.project, f.sid)
    expect(button(page, "重试上次发送")).to_be_enabled()
    expect(button(card(page, f.p), "下载 FCStd")).to_be_disabled()
    settings(page)
    button(page, "重试上次发送").click()
    answering(page, f)
    assert len(f.wire) == 1
    post(page, f, ANSWER, reply=f.questions[0])
    finish(page, f, f.p)
    switch(page, f.second, f.other)
    expect(compose(page)).to_have_value("另一个会话的草稿")
    page.close()


def pending_view(browser, f):
    page = initial(browser, f)
    post(page, f, ASK, effect="hold")
    inspect(page, f.s)
    route, row = f.hold
    route.fulfill(status=201, json=row)
    expect(page.locator("[data-pocket-question]")).to_contain_text(RESELECT)
    blocked(page, f, ANSWER, RESELECT)
    button(card(page, f.p), CHOOSE).click()
    answering(page, f)
    post(page, f, ANSWER, reply=f.questions[0])
    finish(page, f, f.p)
    page.close()


def uncertain_view(browser, f):
    page = initial(browser, f)
    # The original connection drops. A same-id retry can see the in-flight
    # provider reservation before a later read recovers the accepted message.
    post(page, f, ASK, effect="drop")
    post(page, f, ASK, effect="hold", retry=True)
    inspect(page, f.s)
    route, _ = f.hold
    route.fulfill(status=409, json={"error": {"code": "selected_provider_uncertain", "message": "DO_NOT_ECHO"}})
    expect(page.locator(".conversation-draft").get_by_role("alert")).to_contain_text("模型请求已尝试")
    post(page, f, ASK, retry=True)
    a, b, c = f.wire
    assert a == b == c and len(f.questions) == 1
    expect(page.locator("[data-pocket-question]")).to_contain_text(RESELECT)
    blocked(page, f, ANSWER, RESELECT)
    button(page, "补答此试算").click()
    answering(page, f)
    post(page, f, ANSWER, reply=f.questions[0])
    finish(page, f, f.p)
    page.close()


def wrong_link(browser, f):
    page, h = ask_parent(browser, f)
    post(page, f, ANSWER, reply=h, effect="wrong-reply")
    expect(button(card(page, f.s), CHOOSE)).to_be_disabled()
    expect(compose(page)).to_have_value(ANSWER)
    post(page, f, ANSWER, reply=h, retry=True)
    assert len(f.wire) == 3 and f.wire[1] == f.wire[2]
    q = finish(page, f, f.p)
    f.states[h]["lineage"]["before_mm"] = 5.5
    page.reload()
    expect(button(card(page, f.p), CHOOSE)).to_be_disabled()
    expect(page.locator(".sent-message").last).to_contain_text("暂时无法核对试算状态")
    expect(card(page, q)).to_have_count(0)
    settings(page)
    verify_download(page, f, f.p)
    assert len(f.wire) == 3
    no_credentials(page, f)
    page.close()


def live_limit(browser, f):
    f.capability = "live-v1"
    page, h = ask_parent(browser, f)
    pick_floor(page, f.pid, 80, 50, (23.5, 16))
    mark = page.locator(".conversation-draft").get_by_role("checkbox")
    expect(mark).to_be_checked()
    blocked(page, f, ANSWER, "请先取消指定回复、附件或新选区")
    mark.uncheck()
    answering(page, f)
    blocked(page, f, "5.01mm", "加深量超出可调范围")
    post(page, f, "5.00 毫米", reply=h)
    q, = f.generated
    expect(card(page, q)).to_contain_text("槽深 6 → 11 mm")
    expect(card(page, q)).to_contain_text("去料 2000.000 mm³")
    expect(button(card(page, q), "确认此候选")).to_be_enabled()
    assert len(f.wire) == 2 and q not in f.receipts and not f.requests
    page.close()


def polling(browser, f):
    page, h = ask_parent(browser, f)
    stage = "queued"

    def progress(route):
        if not f.generated or not route.request.url.endswith("/" + f.generated[0]) or stage == "preview_only":
            return route.fallback()
        assert route.request.method == "GET"
        state = dict(f.states[f.generated[0]], status=stage)
        del state["candidate"], state["confirmation_required"]
        return route.fulfill(json=state)

    page.route(URL + f.prefix + "/pcb-trials/*", progress)
    post(page, f, ANSWER, reply=h)
    for stage, caption in (("queued", "本地试算已排队"), ("running", "正在本地试算")):
        expect(page.locator(".sent-message").last).to_contain_text(caption)
        expect(button(page, "补答此试算")).to_have_count(0)
        expect(card(page, f.generated[0])).to_have_count(0)
        expect(page.locator("[data-trial-origin]")).to_have_count(0)
        assert len(f.wire) == 2
    stage = "preview_only"
    finish(page, f, f.p)
    page.close()


def waiting_for_status(browser, f):
    page = initial(browser, f)
    post(page, f, ASK, effect="hold")
    h, = f.questions
    held = []
    page.route("**/pcb-trials/" + h, lambda route: held.append(route))
    route, row = f.hold
    with page.expect_request(lambda r: r.method == "GET" and r.url.endswith("/pcb-trials/" + h)):
        route.fulfill(status=201, json=row)
    expect(compose(page)).to_have_value("")
    expect(page.locator(".sent-message").last).to_contain_text("正在核对试算状态")
    blocked(page, f, ANSWER, "尚未核对原候选的试算状态")
    return page, h, held[0]


def early_answer(browser, f):
    page, h, held = waiting_for_status(browser, f)
    held.fulfill(json=f.states[h])
    answering(page, f)
    expect(compose(page)).to_have_value(ANSWER)
    assert len(f.wire) == 1
    post(page, f, ANSWER, reply=h)
    finish(page, f, f.p)
    page.close()


def late_status(browser, f):
    page, h, held = waiting_for_status(browser, f)
    inspect(page, f.s)
    switch(page, f.second, f.other)
    expect(card(page, f.p)).to_have_count(0)
    compose(page).fill("保留另一个项目的草稿")
    page.unroute("**/pcb-trials/" + h)
    held.fulfill(json=f.states[h])
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    expect(compose(page)).to_have_value("保留另一个项目的草稿")
    switch(page, f.project, f.sid)
    expect(button(card(page, f.p), CHOOSE)).to_be_disabled()
    settings(page)
    expect(page.locator("[data-pocket-question]")).to_contain_text(RESELECT)
    expect(compose(page)).to_have_value(ANSWER)
    blocked(page, f, ANSWER, RESELECT)
    button(card(page, f.p), CHOOSE).click()
    answering(page, f)
    post(page, f, ANSWER, reply=h)
    finish(page, f, f.p)
    assert len(f.wire) == 2
    page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-dir", type=Path, default=ROOT / "web/dist")
    web_dir = parser.parse_args().web_dir
    assert (web_dir / "index.html").is_file(), "build Web first"
    with chromium() as browser:
        for case in (two_turns, view_sibling, choose_sibling, sibling_branch, replay, refresh, change_model,
                     wrong_confirmation, lost_context, invalid_answers, late_question, pending_view, wrong_link,
                     live_limit, polling, early_answer, late_status, uncertain_view):
            with TemporaryDirectory() as tmp:
                f = Questions(Path(tmp), web_dir)
                case(browser, f)
                assert not f.errors and not f.steps and not f.uploads and f.expected is None
                print(case.__name__, "controlled POSTs", len(f.wire), "questions", len(f.questions),
                      "new rows", len(f.generated), "native saves", len(f.saved))


if __name__ == "__main__":
    main()

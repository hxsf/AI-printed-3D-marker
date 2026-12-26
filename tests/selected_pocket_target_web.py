"""Production Web in Chromium with controlled local trial and file responses.

Real user controls, browser POSTs and CadQuery meshes. No API database,
FreeCAD, live model or genuine native documents are used.
"""
import argparse
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from playwright.sync_api import expect

import selected_create_web as create
import selected_import_web as shared
from selected_continuation_web import (
    CHOOSE, COMMAND, ROOT, URL, button, card, choose, chromium, compose, no_credentials,
    pick_floor, select_private, send, settings, switch, uid, unlock_history, verify_download,
)
from selected_pocket_question_web import (
    ASK, QUESTION, Questions, blocked, initial, inspect, post,
)

TO_SIX = "把槽深改到6毫米"
ALTERNATE = "槽深改为 6 mm"
PRECISE = "  槽深改为 6.01 mm。 "
RESELECT = "要指定最终槽深，请在已确认的候选上点击"
CHANGED = "续改来源或授权已变化"
UNCHECKED = "暂时无法核对试算状态"


class Targets(Questions):
    """Retain an unrelated 6 mm result as well as 5.5 and the latest 6.5."""

    def __init__(self, work, web_dir):
        super().__init__(work, web_dir)
        self.twin, self.p, self.s = self.p, self.s, self.add_parent(6.5)
        # Expected server-side deltas are deliberately independent of the UI.
        self.commands = {COMMAND: 1, TO_SIX: .5, ALTERNATE: .5, PRECISE: .51,
                         "槽深改为 7 mm": .5, "把槽深改到11毫米": 5.5}

    def add_result(self, *args, **kwargs):
        rid = super().add_result(*args, **kwargs)
        edge = self.states[rid]["lineage"]
        # Match the API's integer-hundredths serialization, including 6.01.
        for key in ("before_mm", "step_mm", "after_mm", "total_mm"):
            edge[key] = round(edge[key], 2)
        return rid


def review(page, f, rid, parent, text, before, step, after, total):
    """Follow the actual receipt link for numeric fields outside the card."""
    row = card(page, rid)
    expect(row).to_contain_text(f"槽深 {before:g} → {after:g} mm，槽底 Z -{after:g} mm")
    expect(row).to_contain_text(f"去料 {step * f.root['floor_area_mm2']:.3f} mm³")
    turn = row.locator("../..")
    assert turn.locator(".conversation-user").text_content() == text
    expect(turn).to_contain_text(f"续改来源 · 候选槽深 {before:g} mm · {parent[:8]}")
    link = turn.get_by_role("link", name="查看此试算回执")
    path = f.prefix + "/pcb-trials/" + rid
    expect(link).to_have_attribute("href", path)

    # A popup's initial navigation uses the context's route, not the page's.
    def read(route):
        req = route.request
        assert req.method == "GET" and req.url == shared.URL + path
        assert not any(key in req.headers for key in ("x-selected-agent", "x-provider-version", "x-workbench-access"))
        route.fulfill(json=f.states[rid])

    page.context.route(shared.URL + path, read)
    try:
        with page.expect_popup() as opened:
            link.click()
        receipt = opened.value
        view = json.loads(receipt.locator("pre").inner_text())
        receipt.close()
    finally:
        page.context.unroute(shared.URL + path, read)
    assert view["origin"] == f.origin(parent)
    assert view["root_message_id"] == f.states[parent]["root_message_id"]
    assert view["request_id"] == rid and view["source_context"] == f.context() and not view.get("reply_to")
    assert view["lineage"] == dict(root_id=f.pid, parent_id=f.origin(parent)["candidate_id"],
                                    before_mm=before, step_mm=step, after_mm=after, total_mm=total)
    decision = view["decision"]
    assert (decision["driver_id"], decision["op"], decision["operand_mm"]) == ("Pocket.Length", "add", step)
    source = f.states[parent]["candidate"]
    assert view["candidate"]["parent"] == dict(identity=source["identity"], manifest_sha256=source["manifest_sha256"])
    assert view["candidate"]["request_id"] == rid
    assert not f.errors


class Created(create.Blank):
    """Exercise the real loopback socket for creation and both branches."""

    def forward(self, route):
        r = route.request
        if r.method == "POST" and r.url.endswith("/messages"):
            trial = r.post_data_json.get("pcb_trial")
            if trial and "origin" not in trial:
                # Keep the existing controlled root face pick and its answer.
                return self.submit(route)
        return super().forward(route)

    def accept(self, body, wire):
        if "pocket_create" in body:
            return super().accept(body, wire)
        assert self.first in self.receipts and len(self.posts) in (2, 3)
        text, after, step = (COMMAND, 6.5, 1) if len(self.posts) == 2 else (TO_SIX, 6, .5)
        submission = str(UUID(body["submission_id"]))
        assert body == dict(submission_id=submission, text=text, attachments=[], source_context=self.context(),
                            pcb_trial=dict(project_id=self.project, manifest_sha256=self.root["manifest_sha256"],
                                           origin=self.origin(self.first)))
        self.posts.append(body)
        rid = self.add_result(submission, text, after, parent=self.first)
        self.states[rid]["decision"] = dict(kind="edit", selection_id=shared.digest(wire),
                                             driver_id="Pocket.Length", op="add", operand_mm=step)
        return 201, self.messages[-1]


def created_branches(browser, f):
    with create.loopback(f) as observed:
        page = f.page(browser)
        settings(page, save=True)
        f.describe(page, create.ALPHA, create.A)
        create.opened(page, f)
        pick_floor(page, f.pid, 84, 54, (42, 27))
        send(page, create.TEXT)
        expect(page.locator(".conversation")).to_contain_text(create.QUESTION)
        send(page, create.ANSWER)
        expect(compose(page)).to_have_value("")
        select_private(page, f.first)
        saved = {f.first: verify_download(page, f, f.first)}
        for text, step, after, total in ((COMMAND, 1, 6.5, 2.5), (TO_SIX, .5, 6, 2)):
            choose(page, f, f.first)
            send(page, text)
            expect(compose(page)).to_have_value("")
            rid = f.messages[-1]["pcb_trial"]["request_id"]
            review(page, f, rid, f.first, text, 5.5, step, after, total)
            select_private(page, rid)
            saved[rid] = verify_download(page, f, rid)
        assert f.states[rid]["candidate"]["removed_mm3"] == 234
        assert len(set(saved.values())) == 3
        assert observed == [("POST", f.prefix + "/messages")] * 3
        page.reload()
        expect(button(card(page, rid), "下载 FCStd")).to_be_disabled()
        settings(page)
        for key in reversed(saved):
            assert verify_download(page, f, key) == saved[key]
        assert len(observed) == 3 and len(f.posts) == 4 and len(f.messages) == 5
        f.verify(page)


def old_parent(browser, f):
    page = initial(browser, f)
    select_private(page, f.twin)
    choose(page, f, f.s)
    blocked(page, f, TO_SIX, "最终槽深须大于所选候选的 6.5 mm")
    choose(page, f, f.p)
    expect(compose(page)).to_have_value(TO_SIX)
    page.reload()
    expect(button(card(page, f.p), CHOOSE)).to_be_disabled()
    settings(page)
    expect(button(card(page, f.p), CHOOSE)).to_have_attribute("aria-pressed", "true")
    expect(compose(page)).to_have_value(TO_SIX)
    post(page, f, TO_SIX, effect="drop")
    expect(button(card(page, f.s), CHOOSE)).to_be_disabled()
    compose(page).fill("槽深改为 7 mm")
    post(page, f, TO_SIX, retry=True, retained="槽深改为 7 mm")
    rid, = f.generated
    assert len(f.bodies) == 1 and len(f.wire) == 2 and f.wire[0] == f.wire[1]
    posted = json.loads(f.wire[0])
    assert posted["text"] == TO_SIX and posted["source_context"] == f.context()
    assert posted["pcb_trial"] == dict(project_id=f.project, manifest_sha256=f.root["manifest_sha256"],
                                       origin=f.origin(f.p))
    assert not posted["attachments"] and not f.questions
    assert f.states[f.p]["message_id"] < f.states[f.s]["message_id"]
    assert f.states[f.twin]["candidate"]["after_mm"] == f.states[rid]["candidate"]["after_mm"]
    review(page, f, rid, f.p, TO_SIX, 5.5, .5, 6, 2)
    inspect(page, rid)
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    assert rid not in f.receipts and not f.requests
    select_private(page, rid)
    saved = {key: verify_download(page, f, key) for key in [f.s, f.twin, f.p, rid]}
    assert len(set(saved.values())) == 4
    no_credentials(page, f)
    page.close()

    # No previous tab, provider settings or active host. Check each receipt.
    f.history, f.configured, f.capability = True, False, None
    page = f.page(browser)
    expect(button(card(page, rid), "下载 FCStd")).to_be_disabled()
    unlock_history(page)
    expect(button(page, CHOOSE)).to_have_count(0)
    review(page, f, rid, f.p, TO_SIX, 5.5, .5, 6, 2)
    for key in reversed(saved):
        assert verify_download(page, f, key) == saved[key]
    assert len(f.wire) == 2 and len(f.confirmations) == 4
    no_credentials(page, f)
    page.close()


def live_guards(browser, f):
    f.capability = "live-v1"
    page = initial(browser, f)
    button(page, "取消续改").click()
    blocked(page, f, ALTERNATE, RESELECT)
    # An actual newly checked root annotation must never take over the edit.
    pick_floor(page, f.pid, 80, 50, (23.5, 16))
    mark = page.locator(".conversation-draft").get_by_role("checkbox")
    expect(mark).to_be_checked()
    blocked(page, f, TO_SIX, RESELECT)
    for text in ("把槽深改到6.001毫米", "把槽宽改到6毫米", "把槽深改到6毫米，偏移1毫米", "槽深改为0mm"):
        blocked(page, f, text, "请只指定一个最终槽深")
    mark.uncheck()
    choose(page, f, f.p)
    for text in ("把槽深改到5.50毫米", "槽深改为4mm", "把槽深改到11.01毫米"):
        blocked(page, f, text, "最终槽深须大于所选候选的 5.5 mm")
    for text in ("把槽宽改到6毫米", "把槽深改到6毫米，偏移1毫米", "把槽深改到6",
                 "槽深改为 -6mm", "槽深改为 6.001 mm", "把槽深改到6或7毫米"):
        blocked(page, f, text, "请只指定一个最终槽深")
    for text in ("改到6毫米", "6 mm"):
        blocked(page, f, text, "未找到匹配的候选追问")
    assert not f.wire
    post(page, f, PRECISE)
    rid, = f.generated
    review(page, f, rid, f.p, PRECISE, 5.5, .51, 6.01, 2.01)
    no_credentials(page, f)
    page.close()


def separate_question(browser, f):
    page = initial(browser, f)
    post(page, f, ASK)
    h, = f.questions
    expect(page.locator(".sent-message").last).to_contain_text(QUESTION)
    blocked(page, f, TO_SIX, RESELECT)
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    choose(page, f, f.p)
    post(page, f, TO_SIX)
    rid, = f.generated
    assert f.states[h]["status"] == "rejected"
    assert "reply_to" not in json.loads(f.wire[-1])["pcb_trial"]
    review(page, f, rid, f.p, TO_SIX, 5.5, .5, 6, 2)
    # The next relative edit still points to this exact result.
    select_private(page, rid)
    choose(page, f, rid)
    post(page, f, COMMAND, p=rid)
    review(page, f, f.generated[-1], rid, COMMAND, 6, 1, 7, 3)
    no_credentials(page, f)
    page.close()


def stale_selection(browser, f):
    page = initial(browser, f)
    compose(page).fill(TO_SIX)
    f.receipts[f.p]["confirmation_id"] = uid()
    page.reload()
    expect(button(card(page, f.p), CHOOSE)).to_be_disabled()
    settings(page)
    blocked(page, f, TO_SIX, CHANGED)
    choose(page, f, f.p)
    f.version = uid()
    page.reload()
    expect(button(card(page, f.p), CHOOSE)).to_be_disabled()
    settings(page)
    blocked(page, f, TO_SIX, CHANGED)
    choose(page, f, f.p)
    assert not f.wire
    post(page, f, TO_SIX, effect="drop")
    f.states[f.p]["candidate"]["native_file"]["sha256"] = "c" * 64
    page.reload()
    expect(button(card(page, f.p), CHOOSE)).to_be_disabled()
    settings(page)
    button(page, "重试上次发送").click()
    expect(page.locator(".conversation-draft").get_by_role("alert")).to_contain_text(CHANGED)
    expect(compose(page)).to_have_value(TO_SIX)
    assert len(f.wire) == len(f.generated) == 1
    no_credentials(page, f)
    page.close()


def wrong_receipts(browser, f):
    page = initial(browser, f)
    post(page, f, ALTERNATE, effect="hold")
    route, row = f.hold
    row["pcb_trial"]["origin"] = f.origin(f.s)
    route.fulfill(status=201, json=row)
    expect(page.locator(".conversation-draft").get_by_role("alert")).to_contain_text("结果未知")
    expect(compose(page)).to_have_value(ALTERNATE)
    expect(button(card(page, f.s), CHOOSE)).to_be_disabled()
    post(page, f, ALTERNATE, retry=True)
    rid, = f.generated
    assert len(f.wire) == 2 and f.wire[0] == f.wire[1]
    review(page, f, rid, f.p, ALTERNATE, 5.5, .5, 6, 2)
    select_private(page, rid)
    saved = verify_download(page, f, rid)
    good = f.states[rid]
    sibling = f.states[f.s]["candidate"]
    for obj, field, value in (
        ("origin", "request_id", f.s),
        ("decision", "operand_mm", 6),
        ("lineage", "step_mm", 2),
        ("lineage", "total_mm", .5),
        ("candidate", "parent", dict(identity=sibling["identity"], manifest_sha256=sibling["manifest_sha256"])),
        ("message", "text", "把槽深改到7毫米"),
        ("message", "text", "再深6mm"),
    ):
        f.states[rid] = deepcopy(good)
        if obj == "message":
            f.messages[-1][field] = value
        else:
            f.states[rid][obj][field] = value
        page.reload()
        last = page.locator(".sent-message").last
        expect(last).to_contain_text(UNCHECKED)
        expect(card(page, rid)).to_have_count(0)
        expect(last.get_by_role("link", name="查看此试算回执")).to_have_count(0)
        expect(button(last, "下载 FCStd")).to_have_count(0)
        expect(button(card(page, f.s), "下载 FCStd")).to_be_disabled()
        f.messages[-1]["text"] = ALTERNATE
    settings(page)
    assert verify_download(page, f, f.p) != saved
    f.states[rid] = good
    page.reload()
    expect(button(card(page, rid), "下载 FCStd")).to_be_disabled()
    settings(page)
    assert verify_download(page, f, rid) == saved
    assert len(f.wire) == 2
    no_credentials(page, f)
    page.close()


def late_session(browser, f):
    page = initial(browser, f)
    post(page, f, TO_SIX, effect="hold")
    switch(page, f.second, f.other)
    expect(card(page, f.p)).to_have_count(0)
    compose(page).fill("另一个会话的草稿")
    route, row = f.hold
    route.fulfill(status=201, json=row)
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    expect(compose(page)).to_have_value("另一个会话的草稿")
    switch(page, f.project, f.sid)
    expect(button(page, "重试上次发送")).to_be_enabled()
    expect(button(card(page, f.p), "下载 FCStd")).to_be_disabled()
    expect(compose(page)).to_have_value(TO_SIX)
    page.reload()
    expect(button(page, "重试上次发送")).to_be_enabled()
    settings(page)
    expect(page.locator("[data-trial-origin]")).to_have_attribute("data-trial-origin", f.p)
    # The exact accepted row is already present, so retry only reconciles it.
    button(page, "重试上次发送").click()
    expect(compose(page)).to_have_value("")
    rid, = f.generated
    review(page, f, rid, f.p, TO_SIX, 5.5, .5, 6, 2)
    assert len(f.wire) == 1 and rid not in f.receipts
    switch(page, f.second, f.other)
    expect(compose(page)).to_have_value("另一个会话的草稿")
    no_credentials(page, f)
    page.close()


def polling(browser, f):
    page = initial(browser, f)
    choose(page, f, f.s)
    stage = "queued"

    def progress(route):
        if not f.generated or not route.request.url.endswith("/" + f.generated[0]) or stage == "preview_only":
            return route.fallback()
        current = dict(f.states[f.generated[0]], status=stage)
        del current["candidate"], current["confirmation_required"]
        route.fulfill(json=current)

    page.route(URL + f.prefix + "/pcb-trials/*", progress)
    post(page, f, "槽深改为 7 mm", p=f.s)
    rid, = f.generated
    for stage, label in (("queued", "本地试算已排队"), ("running", "正在本地试算")):
        expect(page.locator(".sent-message").last).to_contain_text(label)
        expect(card(page, rid)).to_have_count(0)
    stage = "preview_only"
    review(page, f, rid, f.s, "槽深改为 7 mm", 6.5, .5, 7, 3)
    assert len(f.wire) == 1
    no_credentials(page, f)
    page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-dir", type=Path, default=ROOT / "web/dist")
    web_dir = parser.parse_args().web_dir
    assert (web_dir / "index.html").is_file(), "build Web first"
    with chromium() as browser:
        with TemporaryDirectory() as tmp:
            created_branches(browser, Created(Path(tmp), web_dir))
            print("created_branches loopback POSTs 3, controlled face turns 2, native saves 6")
        for case in (old_parent, live_guards, separate_question, stale_selection, wrong_receipts, late_session, polling):
            with TemporaryDirectory() as tmp:
                f = Targets(Path(tmp), web_dir)
                case(browser, f)
                assert not f.errors and not f.steps and not f.uploads and f.expected is None
                print(case.__name__, "controlled POSTs", len(f.wire), "unique", len(f.bodies),
                      "results", len(f.generated), "native saves", len(f.saved))


if __name__ == "__main__":
    main()

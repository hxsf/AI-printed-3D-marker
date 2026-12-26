"""Real Chromium, production Web, synthetic history and loopback route fixtures.

CadQuery makes the viewer meshes. The host, provider, private receipts and
download bodies are controlled fixtures. No genuine FCStd files are opened.
"""
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect

from selected_continuation_web import (
    CHOOSE, COMMAND, ROOT, button, card, choose, chromium, compose, digest, finish, no_credentials,
    select_private, settings, switch, uid, unlock_history, verify_download,
)
from selected_native_web import loopback_downloads
from selected_pocket_question_web import (
    ANSWER, QUESTION, Questions, ask_parent, blocked, initial, inspect, post,
)

MORE = "再深一些"
POLITE = "请把这个槽再加深一些。"
HALF = "0.5 mm"
DIRECT = "再加深 0.5 毫米"
BACK = "这条追问针对 7 mm 候选，请选回该候选再补答"


class Chain(Questions):
    asks = (*Questions.asks, MORE, POLITE)
    answers = {**Questions.answers, HALF: 0.5}
    commands = {**Questions.commands, DIRECT: 0.5, "再深4.01mm": 4.01, "再深5mm": 5}


def confirm(page, f, parent, before, step, *, last=False):
    rid = f.generated[-1]
    state = f.states[rid]
    assert state["origin"] == f.origin(parent)
    assert state["lineage"] == dict(root_id=f.pid, parent_id=f.origin(parent)["candidate_id"],
                                    before_mm=before, step_mm=step, after_mm=before + step,
                                    total_mm=before + step - 4)
    assert state["candidate"]["removed_mm3"] == step * 400
    row = card(page, rid)
    expect(row).to_contain_text(f"槽深 {before:g} → {before + step:g} mm")
    expect(row).to_contain_text(f"去料 {400 * step:.3f} mm³")
    expect(row.locator("..")).to_contain_text(f"续改来源 · 候选槽深 {before:g} mm · {parent[:8]}")
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    assert rid not in f.receipts and not any(k == rid for k, _ in f.requests)
    select_private(page, rid)
    expect(button(row, "已选定（私有）")).to_be_disabled()
    assert f.receipts[rid]["confirmation_id"] != f.receipts[parent]["confirmation_id"]
    if last:
        expect(row).to_contain_text("此分支已达 8 代上限")
        expect(button(row, CHOOSE)).to_have_count(0)
    else:
        expect(button(row, CHOOSE)).to_be_enabled()
        expect(button(row, CHOOSE)).to_have_attribute("aria-pressed", "false")
    return rid


def through_q(browser, f):
    page, h = ask_parent(browser, f)
    post(page, f, ANSWER, reply=h)
    q = finish(page, f, f.p)
    assert f.states[q]["reply_to"] == h and f.states[q]["origin"] == f.origin(f.p)
    return page, q


def awaiting(page, q):
    row = page.locator(".sent-message").last
    expect(row).to_contain_text(QUESTION)
    expect(row).to_contain_text(f"续改来源 · 候选槽深 7 mm · {q[:8]}")
    expect(row.locator("[data-trial-request]")).to_have_count(0)
    expect(button(row, "补答此试算")).to_be_enabled()
    hint = page.locator("[data-trial-origin]")
    expect(hint).to_have_attribute("data-trial-origin", q)
    expect(hint).to_contain_text(f"正在补答 · 槽深 7 mm · {q[:8]}")


def review_assets(page, f, rid):
    row = card(page, rid)
    path = f.prefix + "/pcb-trials/" + rid
    expect(row.locator("..").get_by_role("link", name="查看此试算回执")).to_have_attribute("href", path)
    assets = {a["name"]: a for a in f.states[rid]["candidate"]["artifacts"]}
    assert set(assets) == {"model.glb", "model.stl", "model.brep", "geometry-index.json"}
    for name, value in assets.items():
        expected = path + "/artifacts/" + name
        assert value["download_url"] == expected and digest(f.assets[expected]) == value["sha256"]
        if name == "geometry-index.json":
            continue
        link = row.get_by_role("link", name="下载 " + name.split(".")[-1].upper())
        expect(link).to_have_attribute("href", expected)
        with page.expect_download() as item:
            link.click()
        assert item.value.suggested_filename == rid + "-" + name
        saved = f.work / item.value.suggested_filename
        item.value.save_as(saved)
        assert saved.read_bytes() == f.assets[expected]
    start = len(f.observed)
    inspect(page, rid)
    for name in ("geometry-index.json", "model.glb"):
        assert ("GET", path + "/artifacts/" + name) in f.observed[start:]


def restored_branch(browser, f):
    page, q = through_q(browser, f)
    choose(page, f, f.s)
    post(page, f, COMMAND, p=f.s)
    other = confirm(page, f, f.s, 5.5, 1)
    previous = {rid: verify_download(page, f, rid) for rid in (f.p, q, f.s, other)}
    page.close()

    # Fresh browser storage and model generation. The fixture retains only
    # historical responses as far as the new browser context is concerned.
    f.version, f.configured, f.capability = uid(), False, "resume-v1"
    page = f.page(browser)
    expect(button(card(page, q), "下载 FCStd")).to_be_disabled()
    settings(page, save=True)
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    assert verify_download(page, f, q) == previous[q]
    blocked(page, f, HALF, "未找到匹配的加深量追问")
    choose(page, f, q)
    for text in (HALF, "取消", "改成7mm", "再深1mm或2mm", "再深一些，改为减浅"):
        blocked(page, f, text, "未找到匹配的候选追问")
    post(page, f, MORE, p=q)
    awaiting(page, q)
    h = f.questions[-1]
    assert f.states[h]["missing"] == ["operand_mm"] and f.generated == [q, other]
    assert f.states[h]["origin"] == f.origin(q) and f.states[h]["reply_to"] is None
    assert f.states[h]["lineage"]["before_mm"] == 7
    for text in ("4.01 mm", "5 mm"):
        blocked(page, f, text, "加深量超出可调范围")
    compose(page).fill(HALF)
    inspect(page, f.s)
    expect(compose(page)).to_have_value(HALF)
    blocked(page, f, HALF, BACK)
    choose(page, f, f.s)
    blocked(page, f, HALF, BACK)
    page.reload()
    expect(button(card(page, q), CHOOSE)).to_be_disabled()
    settings(page)
    expect(compose(page)).to_have_value(HALF)
    blocked(page, f, HALF, BACK)
    button(card(page, q), CHOOSE).click()
    awaiting(page, q)
    expect(compose(page)).to_have_value(HALF)
    post(page, f, HALF, p=q, reply=h, effect="drop")
    expect(button(card(page, other), CHOOSE)).to_be_disabled()
    post(page, f, HALF, p=q, reply=h, retry=True)
    assert len(f.bodies) == 5 and len(f.wire) == 6 and f.wire[-1] == f.wire[-2]
    assert len(f.generated) == 3 and len(f.questions) == 2
    t = confirm(page, f, q, 7, 0.5)
    assert f.states[t]["reply_to"] == h
    inspect(page, t)
    previous[t] = verify_download(page, f, t)
    assert len(set(previous.values())) == 5
    choose(page, f, t)
    expect(page.locator(".editor-pane[data-focused] .model-canvas")).to_have_attribute("data-preview-id", f.pid)
    no_credentials(page, f)
    page.close()

    f.history, f.configured, f.capability = True, False, None
    page = f.page(browser)
    expect(button(card(page, t), "下载 FCStd")).to_be_disabled()
    unlock_history(page)
    expect(button(page, CHOOSE)).to_have_count(0)
    expect(button(page, "补答此试算")).to_have_count(0)
    good = len(f.saved)
    f.mode = "sibling"
    button(card(page, t), "下载 FCStd").click()
    expect(card(page, t)).to_contain_text("未下载")
    assert len(f.saved) == good
    f.mode = "normal"
    for rid in (q, other, t, f.s, f.p):
        assert verify_download(page, f, rid) == previous[rid]
    assert len(f.wire) == 6 and len(f.confirmations) == 5
    # Even when a conflicting copy precedes the valid row, deduplication for
    # display must not grant access to Q or to its descendants.
    i = next(i for i, row in enumerate(f.messages) if row["pcb_trial"]["request_id"] == q)
    f.messages.insert(i, {**f.messages[i], "text": "3 mm"})
    page.reload()
    expect(page.locator(".sent-message").last).to_contain_text("暂时无法核对试算状态")
    expect(card(page, q)).to_have_count(0)
    expect(card(page, t)).to_have_count(0)
    unlock_history(page)
    assert verify_download(page, f, other) == previous[other]
    assert verify_download(page, f, f.p) == previous[f.p]
    no_credentials(page, f)
    page.close()
    f.messages.pop(i)
    # Chromium can bypass Playwright routing for ordinary downloads. Use the
    # existing loopback fixture with only one request's URLs enabled at a time.
    f.mode = "wire"
    for rid, expected in previous.items():
        with loopback_downloads(f, rid, (rid,)) as received:
            page = f.page(browser)
            review_assets(page, f, rid)
            expect(button(card(page, rid), "下载 FCStd")).to_be_disabled()
            unlock_history(page)
            assert verify_download(page, f, rid) == expected
            assert received == f.requests[-1:]
            no_credentials(page, f)
            page.close()
    assert len(f.wire) == 6 and len(f.confirmations) == 5


def generation_limit(browser, f):
    page = initial(browser, f)
    post(page, f, COMMAND, p=f.p)
    q = confirm(page, f, f.p, 6, 1)
    chain = [f.p, q]
    for generation in range(3, 9):
        parent = chain[-1]
        choose(page, f, parent)
        post(page, f, DIRECT, p=parent)
        assert "reply_to" not in f.messages[-1]["pcb_trial"]
        chain.append(confirm(page, f, parent, 7 + (generation - 3) * 0.5, 0.5, last=generation == 8))
    assert len(f.generated) == 7 and len(f.receipts) == 9
    end = chain[-1]
    assert f.states[end]["candidate"]["after_mm"] == 10 < f.root["max_depth_mm"]
    saved = verify_download(page, f, end)
    page.reload()
    expect(button(card(page, end), "下载 FCStd")).to_be_disabled()
    settings(page)
    expect(button(card(page, end), CHOOSE)).to_have_count(0)
    expect(card(page, end)).to_contain_text("此分支已达 8 代上限")
    expect(card(page, end).locator("..").get_by_role("link", name="查看此试算回执")).to_have_attribute(
        "href", f.prefix + "/pcb-trials/" + end)
    for text in (MORE, DIRECT):
        blocked(page, f, text, "恢复模式仅支持从已私有选定的盲槽候选续改")
    assert verify_download(page, f, end) == saved
    assert len({verify_download(page, f, rid) for rid in reversed(chain)}) == 8
    # A branch at the cap does not spend any other branch's generations.
    choose(page, f, q)
    post(page, f, POLITE, p=q)
    awaiting(page, q)
    choose(page, f, f.s)
    blocked(page, f, HALF, BACK)
    post(page, f, DIRECT, p=f.s)
    assert "reply_to" not in f.messages[-1]["pcb_trial"]
    branch = confirm(page, f, f.s, 5.5, 0.5)
    assert verify_download(page, f, branch) != verify_download(page, f, f.p)
    assert f.states[branch]["candidate"]["after_mm"] == f.states[f.p]["candidate"]["after_mm"]
    choose(page, f, branch)
    post(page, f, COMMAND, p=branch)
    equal = confirm(page, f, branch, 6, 1)
    assert f.states[equal]["candidate"]["after_mm"] == f.states[q]["candidate"]["after_mm"]
    choose(page, f, q)
    for command in ("再深4.01mm", "再深5mm"):
        post(page, f, command, p=q, effect="outside")
        expect(page.locator("[data-trial-origin]")).to_have_attribute("data-trial-origin", q)
    assert f.generated[-1] == equal
    post(page, f, DIRECT, p=q)
    latest = confirm(page, f, q, 7, 0.5)
    assert f.states[latest]["origin"]["request_id"] != equal
    expect(button(card(page, end), CHOOSE)).to_have_count(0)
    no_credentials(page, f)
    page.close()


def late_ancestor(browser, f):
    page, q = through_q(browser, f)
    choose(page, f, q)
    post(page, f, MORE, p=q)
    awaiting(page, q)
    h = f.questions[-1]
    compose(page).fill(HALF)
    held = []
    page.route("**/pcb-trials/" + f.p, lambda route: held.append(route))
    with page.expect_request(lambda r: r.url.endswith("/pcb-trials/" + f.p)):
        page.reload()
    expect(button(card(page, f.s), CHOOSE)).to_be_disabled()
    settings(page)
    # The newest member and its H are already present but P is missing.
    expect(page.locator(".sent-message").last).to_contain_text("暂时无法核对试算状态")
    expect(card(page, q)).to_have_count(0)
    expect(button(page, "补答此试算")).to_have_count(0)
    blocked(page, f, HALF, "尚未核对原候选的试算状态")
    assert len(held) == 1
    held[0].fulfill(json=f.states[f.p])
    page.unroute("**/pcb-trials/" + f.p)
    awaiting(page, q)
    expect(compose(page)).to_have_value(HALF)
    switch(page, f.second, f.other)
    expect(card(page, q)).to_have_count(0)
    expect(page.locator("[data-trial-origin]")).to_have_count(0)
    compose(page).fill("另一个会话")
    switch(page, f.project, f.sid)
    expect(button(card(page, q), CHOOSE)).to_be_disabled()
    settings(page)
    awaiting(page, q)
    expect(compose(page)).to_have_value(HALF)
    post(page, f, HALF, p=q, reply=h)
    t = confirm(page, f, q, 7, 0.5)
    assert len(f.wire) == 4 and len(f.generated) == 2
    # A stale or forged intermediate receipt disables descendants only.
    f.states[f.p]["confirmation"]["request_id"] = f.s
    page.reload()
    expect(button(card(page, f.s), CHOOSE)).to_be_disabled()
    settings(page)
    expect(page.locator(".sent-message").last).to_contain_text("暂时无法核对试算状态")
    expect(card(page, t)).to_have_count(0)
    expect(card(page, q)).to_have_count(0)
    verify_download(page, f, f.s)
    switch(page, f.second, f.other)
    expect(compose(page)).to_have_value("另一个会话")
    no_credentials(page, f)
    page.close()


def changed_ancestor(browser, f):
    f.capability = "live-v1"
    page, q = through_q(browser, f)
    choose(page, f, q)
    post(page, f, MORE, p=q)
    awaiting(page, q)
    compose(page).fill(HALF)
    # Replacing P's private receipt must disable the frozen H even if all
    # public identifiers of P, Q and H remain unchanged.
    f.receipts[f.p]["confirmation_id"] = uid()
    page.reload()
    expect(button(card(page, q), CHOOSE)).to_be_disabled()
    settings(page)
    expect(compose(page)).to_have_value(HALF)
    expect(button(page, "补答此试算")).to_be_disabled()
    blocked(page, f, HALF, "续改来源或授权已变化")
    choose(page, f, q)
    blocked(page, f, HALF, "无法核对追问时")
    assert len(f.wire) == 3
    post(page, f, DIRECT, p=q, effect="drop")
    assert "reply_to" not in f.messages[-1]["pcb_trial"]
    # Changing just the archive of a grandparent also invalidates replay.
    f.states[f.p]["candidate"]["native_file"]["sha256"] = "d" * 64
    page.reload()
    expect(button(card(page, q), CHOOSE)).to_be_disabled()
    settings(page)
    button(page, "重试上次发送").click()
    expect(page.locator(".conversation-draft").get_by_role("alert")).to_contain_text("续改来源或授权已变化")
    expect(compose(page)).to_have_value(DIRECT)
    assert len(f.wire) == 4 and len(f.generated) == 2
    no_credentials(page, f)
    page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--web-dir", type=Path, default=ROOT / "web/dist")
    web_dir = parser.parse_args().web_dir
    assert (web_dir / "index.html").is_file(), "build Web first"
    with chromium() as browser:
        for case in (restored_branch, generation_limit, late_ancestor, changed_ancestor):
            with TemporaryDirectory() as tmp:
                f = Chain(Path(tmp), web_dir)
                case(browser, f)
                assert not f.errors and not f.steps and not f.uploads and f.expected is None
                native = sum(name.endswith(".FCStd") for name in f.saved)
                print(case.__name__, "controlled POSTs", len(f.wire), "questions", len(f.questions),
                      "new rows", len(f.generated), "native saves", native, "other saves", len(f.saved) - native)


if __name__ == "__main__":
    main()

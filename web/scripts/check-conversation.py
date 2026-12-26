#!/usr/bin/env python3
"""Verify durable conversation attachments through the public A/B browser entry point."""
import argparse
from importlib import import_module
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

review = import_module("check-review")
cad = import_module("check-cad-review")
button, choose = review.button, review.choose
ROOT = Path(__file__).resolve().parents[2]


def start_api(binary, data, port):
    process = subprocess.Popen([
        str(binary), "--bind", f"127.0.0.1:{port}", "--data-dir", str(data), "--cad-python", sys.executable,
    ], cwd=ROOT, stdout=subprocess.PIPE, text=True)
    line = process.stdout.readline()
    if not line.startswith("LISTENING"):
        process.terminate()
        raise RuntimeError(f"Independent API could not bind port {port}: {line}")
    return process


def stop_api(process):
    process.terminate()
    process.wait(timeout=8)
    process.stdout.close()


def open_b(page):
    tab = page.get_by_role("tab", name=f"模型 · fan-seat · {review.B}", exact=True)
    if not tab.count():
        cad.focus_model(page, review.A)
        button(page, f"打开预览 {review.B}").click()
    cad.focus_model(page, review.B)
    button(cad.focused(page), "顶视图").click()


def pick_hole(page):
    choose(page, "标注", "环选")
    result = cad.response_to(page, "edge_loops", lambda: cad.click_cad(page, 18, 14.5))
    assert result["status"] == "resolved" and len(result["candidates"]) == 1
    return result["candidates"][0]["loop_id"]


def selected_path(page, ordinal):
    path = cad.focused(page).get_by_role("button", name=f"标注剖面轮廓 {ordinal}", exact=True)
    point = path.evaluate("""path => {
        const point = path.getPointAtLength(path.getTotalLength() * 0.43).matrixTransform(path.getScreenCTM());
        return [point.x, point.y];
    }""")
    page.mouse.click(*point)


def verify_replay(page, original, ring_label, contour_label, message_text):
    message = page.get_by_role("article", name="已发送消息").filter(has_text=message_text)
    expect(message).to_have_count(1)
    sent = message.get_by_label("已发送附件", exact=True)
    expect(sent.get_by_role("button")).to_have_count(2)
    button(sent, ring_label).click()
    a = page.get_by_role("tab", name=f"模型 · fan-seat · {review.A}", exact=True)
    expect(a).to_have_attribute("aria-selected", "true")
    expect(cad.focused(page).locator(".model-canvas")).to_have_attribute("data-highlighted-edges", "1")
    button(sent, contour_label).click()
    frozen = cad.focused(page).get_by_label("只读剖面回放", exact=True)
    expect(frozen).to_have_attribute("data-section-revision", str(original["revision"]))
    expect(frozen).to_have_attribute("data-section-digest", original["brep"]["sha256"])
    expect(frozen).to_have_attribute("data-observation-flipped", "true")
    expect(frozen.locator("[data-selected]")).to_have_count(1)
    expect(cad.focused(page).get_by_role("spinbutton", name="法向偏移（mm）")).to_have_count(0)
    expect(cad.focused(page).get_by_text(review.A, exact=True)).to_be_visible()
    return frozen


def browser_check(browser, url, output, restart):
    page = browser.new_page(viewport={"width": 1560, "height": 990})
    page.set_default_timeout(15000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url)
    catalog = page.request.get(f"{url.rstrip('/')}/workbench-sessions.json").json()
    sid = catalog["sessions"][0]["id"]
    path = f"{url.rstrip('/')}/v1/sessions/{sid}"
    previews = {entry["cad_identity"]["version"]: entry["id"]
                for entry in page.request.get(path + "/previews").json()}
    messages = path + "/messages"
    draft = page.get_by_label("标注附件", exact=True)
    text = page.get_by_role("textbox", name="对话草稿")
    ring_label = "CAD 边环 · 1 条边"
    unchecked = "A 样件未勾选的面标注"
    message_text = "保留 A 样件原剖面和孔口边环"
    new_text = "等待回执时输入的 B 样件备注"

    cad.focus_model(page, review.A)
    button(cad.focused(page), "顶视图").click()
    a_ring = pick_hole(page)
    choose(page, "标注", "面")
    cad.click_cad(page, 10, 10)
    review.annotate(page, unchecked)
    face_check = draft.get_by_role("checkbox", name=f"附带标注 {unchecked}")
    face_check.uncheck()

    original = cad.open_cut(page, 1, "XY", (2, -3, 3), 8.1, source=review.A)
    assert original["status"] == "intersected"
    ordinal = max((edge for edge in original["edges"] if edge["closed"]), key=lambda edge: edge["length_mm"])["brep_edge_ordinal"]
    contour_label = f"剖面轮廓 · 切面 1 · 修订 {original['revision']}"
    button(cad.focused(page), "翻转剖面观察方向").click()
    choose(page, "标注", "轮廓")
    selected_path(page, ordinal)
    expect(draft.get_by_role("checkbox", name=f"附带标注 {contour_label}")).to_be_checked()
    live = cad.drawing(cad.focused(page))
    before = live.locator("[data-selected]").get_attribute("points")
    text.fill(message_text)

    failed = []
    def fail(route):
        failed.append(route.request.post_data_json)
        route.fulfill(status=503, json={"error": {"code": "test_unavailable", "message": "测试中的暂时失败"}})
    page.route(messages, fail, times=1)
    button(page, "发送消息").click()
    expect(page.get_by_text("发送失败。测试中的暂时失败")).to_be_visible()
    expect(text).to_have_value(message_text)
    expect(draft.get_by_role("checkbox", checked=True)).to_have_count(2)
    expect(face_check).not_to_be_checked()
    assert not page.request.get(messages).json()

    delayed = []
    def hold(route):
        delayed.append((route, route.fetch(timeout=90000)))
    page.route(messages, hold, times=1)
    with page.expect_request(lambda request: request.url == messages and request.method == "POST") as retry:
        button(page, "重试上次发送").click()
    payload = retry.value.post_data_json
    assert failed == [payload] and {item["source"]["kind"] for item in payload["attachments"]} == {
        "edge_loop", "section_contour",
    }
    assert {item["preview_id"] for item in payload["attachments"]} == {previews["a-countersink"]}

    # Taking the original cut across the kernel frame threshold cannot mutate the submitted source.
    moved = cad.response_to(page, "section", lambda: cad.field(cad.focused(page), "倾角（°）", 8.12))
    assert moved["revision"] > original["revision"]
    button(cad.focused(page), "翻转剖面观察方向").click()
    button(draft, contour_label).click()
    draft_replay = cad.focused(page).get_by_label("只读剖面回放", exact=True)
    expect(draft_replay).to_have_attribute("data-section-digest", original["brep"]["sha256"])
    expect(draft_replay).to_have_attribute("data-observation-flipped", "true")
    text.fill(new_text)
    a_chip = draft.get_by_role("checkbox", name=f"附带标注 {ring_label}", exact=True)
    a_chip.uncheck()
    a_chip.check()
    open_b(page)
    b_ring = pick_hole(page)
    assert b_ring != a_ring
    expect(draft.get_by_role("checkbox")).to_have_count(4)
    deadline = monotonic() + 30
    while not delayed and monotonic() < deadline:
        page.wait_for_timeout(50)
    assert len(delayed) == 1
    held_route, held_response = delayed[0]
    assert held_response.status == 201, held_response.text()
    receipt = held_response.json()
    assert receipt["text"] == message_text and len(receipt["attachments"]) == 2
    held_route.fulfill(response=held_response)
    expect(text).to_have_value(new_text)
    expect(draft.get_by_role("checkbox")).to_have_count(3)
    expect(draft.get_by_role("checkbox", name=f"附带标注 {ring_label}")).to_have_count(2)
    expect(face_check).not_to_be_checked()
    expect(draft.get_by_role("checkbox", name=f"附带标注 {contour_label}")).to_have_count(0)

    frozen = verify_replay(page, original, ring_label, contour_label, message_text)
    assert frozen.locator("[data-selected]").get_attribute("points") == before
    expect(page.get_by_role("article", name="已发送消息")).to_have_count(1)
    button(page, "钉住导航器").click()
    page.screenshot(path=output / "conversation-section-replay.png")
    cad.cut_tab(page, 1, review.A).click()
    expect(cad.drawing(cad.focused(page))).to_have_attribute("data-section-revision", str(moved["revision"]))
    expect(cad.drawing(cad.focused(page))).to_have_attribute("data-observation-flipped", "false")

    # Replay and reject requests at the identical HTTP entry point used by the app.
    duplicate = page.request.post(messages, data=payload)
    assert duplicate.status == 200 and duplicate.json() == receipt
    conflict = page.request.post(messages, data={**payload, "text": "不同内容"})
    assert conflict.status == 409
    foreign_sid = page.request.post(f"{url.rstrip('/')}/v1/sessions", data={}).json()["id"]
    foreign_url = f"{url.rstrip('/')}/v1/sessions/{foreign_sid}/messages"
    foreign = page.request.post(foreign_url, data={**payload, "submission_id": str(uuid4())})
    assert foreign.status == 422 and page.request.get(foreign_url).json() == []
    cross = {**payload, "submission_id": str(uuid4()), "attachments": [
        {**attachment, "preview_id": previews["b-counterbore"]} for attachment in payload["attachments"]
    ]}
    rejected_rebind = page.request.post(messages, data=cross)
    assert rejected_rebind.status == 422, rejected_rebind.text()
    altered = {**payload, "submission_id": str(uuid4()), "attachments": [
        {**attachment, "source": {**attachment["source"], "brep_sha256": "0" * 64}}
        if attachment["source"]["kind"] == "section_contour" else attachment for attachment in payload["attachments"]
    ]}
    rejected_cut = page.request.post(messages, data=altered)
    assert rejected_cut.status == 422, rejected_cut.text()
    assert page.request.get(messages).json() == [receipt]
    assert not errors, errors

    restart()
    fresh = browser.new_page(viewport={"width": 1560, "height": 990})
    fresh_errors = []
    fresh.on("pageerror", lambda error: fresh_errors.append(str(error)))
    fresh.goto(url)
    open_b(fresh)
    queries = []
    fresh.on("request", lambda request: queries.append(request.url) if request.url.endswith("/cad-review") else None)
    frozen = verify_replay(fresh, original, ring_label, contour_label, message_text)
    assert frozen.locator("[data-selected]").get_attribute("points") == before
    assert fresh.request.get(messages).json() == [receipt]
    assert not queries and not fresh_errors, (queries, fresh_errors)
    report = {
        "public_fixture": "fan-seat-sample",
        "chromium": browser.version,
        "browser_entry_port": urlsplit(url).port,
        "failure_retained_draft_and_selection": True,
        "retry_reused_submission_id": True,
        "unchecked_annotation_omitted": True,
        "late_receipt_preserved_new_text_new_ring_and_rechecked_ring": True,
        "original_contour_revision": original["revision"],
        "live_cut_revision": moved["revision"],
        "original_curve_and_flipped_view_replayed_after_api_restart": True,
        "original_ring_replayed_from_b_after_api_restart": True,
        "history_replay_required_no_cad_request": True,
        "draft_contour_replayed_in_its_original_view": True,
        "same_submission_returned_identical_receipt": True,
        "changed_submission_conflict_http": conflict.status,
        "cross_session_rejected_http": foreign.status,
        "cross_version_rejected_http": rejected_rebind.status,
        "stale_geometry_rejected_atomically_http": rejected_cut.status,
    }
    (output / "conversation-report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:5174/")
    parser.add_argument("--api-port", type=int, default=3004)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    binary = ROOT / "target" / "debug" / "marker-api"
    with TemporaryDirectory(prefix="marker-web-conversation-") as data, sync_playwright() as playwright:
        process = start_api(binary, Path(data), args.api_port)
        try:
            subprocess.run([sys.executable, "web/scripts/seed-review.py",
                            "--api", f"http://127.0.0.1:{args.api_port}"], cwd=ROOT, check=True)
            browser = playwright.chromium.launch(executable_path=args.chromium, args=[
                "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            ])
            def restart():
                nonlocal process
                stop_api(process)
                process = start_api(binary, Path(data), args.api_port)

            browser_check(browser, args.url, args.output, restart)
            browser.close()
        finally:
            stop_api(process)


if __name__ == "__main__":
    main()

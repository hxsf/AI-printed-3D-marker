#!/usr/bin/env python3
"""Exercise CAD acceptance and real Agent progress on the normal production image."""

import argparse
from importlib import import_module
import json
import math
from pathlib import Path
import subprocess
import tempfile
import time

from playwright.sync_api import expect, sync_playwright

from cad_snapshot_contract import bundle
from local_release_workbench import rebuild
from single_host_deployment import Deployment, ROOT, agent_mounts, record_web_crypto, result, secure_model, wait_for


m2 = import_module("check-m2-workbench")
parameter_fixture = import_module("check-parameter-workbench")
button = m2.button
ACCEPTED = "已接收 · 启动中"
AGENT = "CAD 内核正在构建候选"


def container_lifecycle(deploy, sid, first_second):
    output = subprocess.check_output([
        "docker", "--host", f"unix://{deploy.socket}", "events", "--since", str(first_second),
        "--until", str(time.time()), "--filter", "type=container", "--filter", f"label=io.marker.session={sid}",
        "--format", "{{json .}}",
    ], text=True, timeout=20)
    return [{"action": event["Action"], "attempt_id": event["Actor"]["Attributes"]["io.marker.attempt"],
             "time_ns": event["timeNano"]} for line in output.splitlines() if (event := json.loads(line))
            and event["Action"] in ("create", "start", "destroy")]


def scenario(page, deploy, output, receipt_only=False):
    api = page.request
    sid = result(api.get("/workbench-sessions.json"))["sessions"][0]["id"]
    root = f"/v1/sessions/{sid}"
    start = root + "/sample-recess-edits"

    def session():
        return result(api.get(root))

    def previews():
        return result(api.get(root + "/previews"))

    def events():
        return result(api.get(root + "/events"))

    def attempt(aid):
        return result(api.get(f"/v1/attempts/{aid}"))

    original = session()
    assert original["sample_recess_edit_available"] and "scripted_replay" not in original
    base = next(item for item in previews() if item.get("sample_recess_wall"))
    page.goto(f"/?session={sid}")
    button(page, f"打开预览 {m2.review.B}").click()
    m2.cad.focus_model(page, m2.review.B)
    m2.choose(page, "标注", "面")
    m2.click_counterbore_wall(page)
    note = "B 版沉孔 · 生产回执验收"
    annotation = m2.review.annotate(page, note)
    composer = page.get_by_role("textbox", name="对话草稿")
    composer.fill("加深标注的孔壁，保留其他孔位。")
    sent = m2.request_from_click(page, "/messages", lambda: button(page, "发送消息").click())
    source, = sent["attachments"]
    assert source["preview_id"] == base["id"] and source["source"]["annotation"]["id"] == annotation["id"]
    turn = page.get_by_role("article", name="已发送消息").filter(has_text=note)
    turn.get_by_text("样件演示 · 修改孔深", exact=True).click()
    depth = turn.get_by_role("spinbutton", name="孔深（mm）")
    cards = turn.locator(".sample-edit-attempt")

    # Reject an invalid wire value on the actual server. No response is synthesized.
    def invalid_depth(route):
        route.continue_(post_data=json.dumps({**route.request.post_data_json, "depth_mm": 1.8}))

    page.route(f"**{start}", invalid_depth, times=1)
    depth.fill("2.1")
    with page.expect_response(lambda response: response.url.endswith(start) and response.request.method == "POST") as seen:
        button(turn, "构建候选").click()
    assert result(seen.value, 422)["error"]["code"] == "bad_input"
    expect(turn.get_by_role("alert")).to_be_visible()
    expect(cards).to_have_count(0)
    assert session() == original

    frozen = original

    def session_reads(route):
        if frozen is None:
            route.fallback()
        else:
            route.fulfill(json=frozen)

    def event_reads(route):
        if frozen is None:
            route.fallback()
        else:
            route.fulfill(json=[])

    # Hold the read side back to require the real POST receipt to drive the UI.
    page.route(f"**{root}", session_reads)
    page.route(f"**{root}/events?after=*", event_reads)

    def receipt_row(receipt, area=turn):
        event = receipt["acceptance_event"]
        assert event["attempt_id"] == receipt["id"] and event["session_id"] == sid
        assert event["preview_id"] is None and event["payload"]["input_revision"] == receipt["input_revision"]
        assert event["kind"] in ("attempt_started", "attempt_corrected")
        row = area.locator(f'[data-acceptance-event-id="{event["id"]}"]')
        expect(row).to_have_count(1)
        return row

    def submit(value, previous=None):
        depth.fill(str(value))
        suffix = f"/v1/attempts/{previous['id']}/correct-sample-recess" if previous else start
        submit_button = button(turn, "提交纠偏" if previous else "构建候选")
        started = time.monotonic()
        with page.expect_response(lambda response: response.url.endswith(suffix) and response.request.method == "POST") as response:
            submit_button.click()
        received = time.monotonic()
        receipt = result(response.value, 201)
        network = response.value.request.timing
        assert network["responseStart"] >= network["requestStart"] >= 0, network
        row = receipt_row(receipt)
        expect(row.get_by_text(ACCEPTED, exact=True)).to_be_visible(timeout=3000)
        displayed = time.monotonic()
        assert receipt["base_preview_id"] == base["id"]
        return receipt, {"receipt_from_submit_s": round(displayed - started, 3),
                         "post_to_201_ms": round(network["responseStart"] - network["requestStart"], 1),
                         "receipt_after_201_s": round(displayed - received, 3)}, started

    first, timing, started = submit(2.1)
    row = receipt_row(first)
    expect(cards).to_have_count(1)
    expect(turn.get_by_text(AGENT, exact=True)).to_have_count(0)
    for mode in ("简洁", "详尽", "要点"):
        button(page, mode).click()
        expect(turn.get_by_text(ACCEPTED, exact=True)).to_have_count(1)
    row.scroll_into_view_if_needed()
    page.screenshot(path=output / "accepted.png", animations="disabled")
    duplicated = api.post(start, data={"expected_input_revision": original["input_revision"], "message_id": sent["id"],
                                      "attachment_id": source["id"], "depth_mm": 2.1})
    assert result(duplicated, 409)["error"]["code"] == "agent_busy"
    frozen = None
    page.reload()
    expect(receipt_row(first).get_by_text(ACCEPTED, exact=True)).to_be_visible()
    composer.fill("再补充一条检查说明，保留其余孔位。")
    added = m2.request_from_click(page, "/messages", lambda: button(page, "发送消息").click())
    assert added["id"] != sent["id"] and session()["current_attempt_id"] == first["id"]
    expect(turn.get_by_text(AGENT, exact=True)).to_be_visible(timeout=95_000)
    timing["agent_first_progress_from_submit_s"] = round(time.monotonic() - started, 3)
    first_progress, = [event for event in events() if event["attempt_id"] == first["id"] and event["kind"] == "progress"]
    assert first_progress["payload"]["stage"] == "cad_build" and first_progress["payload"]["message"] == AGENT
    assert first_progress["id"] > first["acceptance_event"]["id"]
    assert [event for event in events() if event["id"] == first["acceptance_event"]["id"]] == [first["acceptance_event"]]
    expect(button(turn, "打开预览 候选 · 孔深 2.1 mm")).to_contain_text("当前候选", timeout=95_000)
    first_preview = session()["current_preview_id"]
    wait_for("Initial Agent did not exit", lambda: deploy.inspect_agent(first["id"]) is None)
    if receipt_only:
        return {"status": "passed", "browser": page.context.browser.version, **timing,
                "one_receipt_in_each_density": True, "first_agent_event_id": first_progress["id"],
                "receipt_event_id": first["acceptance_event"]["id"], "receipt_survived_reload": True}

    # The other session uses its own archived base and can receive a real review
    # message while this session is switching targets.
    neighbor_id, _, neighbor_base = parameter_fixture.seed(api, page.url.split("/?", 1)[0], ROOT / "target/release")
    neighbor_root = f"/v1/sessions/{neighbor_id}"
    neighbor_before = result(api.get(neighbor_root))
    neighbor_events = result(api.get(neighbor_root + "/events"))
    neighbor_page = page.context.new_page()
    neighbor_page.goto(f"/?session={neighbor_id}")
    neighbor_input = neighbor_page.get_by_role("textbox", name="对话草稿")
    neighbor_input.fill("独立会话 · 原版孔位继续审查")

    frozen = session()
    lifecycle_start = int(time.time())
    older, _, _ = submit(2.3)
    old_socket = deploy.data / "agent-sockets" / f"{older['id']}.sock"
    wait_for("Old Agent did not enter container startup", old_socket.is_socket)
    middle, middle_timing, _ = submit(2.4, older)
    middle_displayed_ns = time.time_ns()
    latest, latest_timing, latest_started = submit(2.6, middle)
    latest_displayed_ns = time.time_ns()
    assert middle_timing["receipt_from_submit_s"] < 3 and latest_timing["receipt_from_submit_s"] < 3
    assert old_socket.is_socket(), "The old Agent had already finished cleanup at receipt time"
    for previous, current in ((older, middle), (middle, latest)):
        assert current["acceptance_event"]["payload"]["previous_attempt_id"] == previous["id"]
        assert current["input_revision"] == previous["input_revision"] + 1 and current["checkpoint"] is None
        expect(receipt_row(previous).get_by_text("已被接替", exact=True)).to_be_visible()
    expect(turn.get_by_role("status").filter(has_text="2.6 mm")).to_have_count(1)
    receipt_row(latest).scroll_into_view_if_needed()
    page.screenshot(path=output / "rapid-correction.png", animations="disabled")
    stale = result(api.post(f"/v1/attempts/{middle['id']}/correct-sample-recess", data={
        "input_revision": middle["input_revision"], "depth_mm": 2.5,
    }), 409)
    assert stale["error"]["code"] == "stale_attempt"
    for old in (older, middle):
        prefix = f"/v1/attempts/{old['id']}"
        bound = {"input_revision": old["input_revision"]}
        assert result(api.post(prefix + "/events", data={**bound, "stage": "cad_build", "message": "旧修订晚到"}),
                      409)["error"]["code"] == "stale_attempt"
        assert result(api.post(prefix + "/previews", data={**bound, "complete": True, "snapshot": bundle("v2")}),
                      409)["error"]["code"] == "stale_attempt"
    neighbor_message = m2.request_from_click(neighbor_page, neighbor_root + "/messages",
                                            lambda: button(neighbor_page, "发送消息").click())
    assert neighbor_message["text"] == "独立会话 · 原版孔位继续审查"
    assert result(api.get(neighbor_root)) == neighbor_before
    assert result(api.get(neighbor_root + "/events")) == neighbor_events
    frozen = None
    page.reload()
    for item in (first, older, middle, latest):
        receipt_row(item)
    assert not any(p["attempt_id"] in (older["id"], middle["id"]) for p in previews())
    runtime = agent_mounts(deploy, latest)
    latest_card = cards.filter(has=page.locator(f'[data-acceptance-event-id="{latest["acceptance_event"]["id"]}"]'))
    expect(latest_card.get_by_text(AGENT, exact=True)).to_be_visible(timeout=95_000)
    latest_timing["agent_first_progress_from_submit_s"] = round(time.monotonic() - latest_started, 3)
    winner_button = button(turn, "打开预览 候选 · 孔深 2.6 mm")
    expect(winner_button).to_contain_text("当前候选", timeout=95_000)
    winner = next(p for p in previews() if p["id"] == session()["current_preview_id"])
    assert winner["attempt_id"] == latest["id"] and winner["parameters"]["edited_recess_depth_mm"] == 2.6
    winner_button.click()
    glb = next(asset["sha256"] for asset in winner["snapshot"]["artifacts"] if asset["name"] == "model.glb")
    secure_model(page, page.locator(f'#viewer-model-{winner["id"]}'), winner["id"], glb)
    event_id = latest["acceptance_event"]["id"]
    choice = cards.filter(has=page.locator(f'[data-acceptance-event-id="{event_id}"]'))
    section = m2.cad.response_to(page, "section", lambda: button(choice, "打开孔位精确剖面").click())
    assert section["identity"] == winner["cad_identity"]
    wall, = [edge for edge in section["edges"] if edge["geometry_type"] == "LINE" and
             all(abs(pt[0] - 21.5) < 1e-7 and abs(pt[1] - 18) < 1e-7 for pt in (edge["start_mm"], edge["end_mm"]))]
    assert math.isclose(wall["length_mm"], 2.6, abs_tol=1e-7)
    assert next(p for p in previews() if p["id"] == first_preview)["attempt_id"] == first["id"]
    wait_for("Winning Agent did not exit", lambda: deploy.inspect_agent(latest["id"]) is None)
    trace = container_lifecycle(deploy, sid, lifecycle_start)
    order = {(item["attempt_id"], item["action"]): item["time_ns"] for item in trace}
    old_removed = order[(older["id"], "destroy")]
    assert middle_displayed_ns <= latest_displayed_ns < old_removed < order[(latest["id"], "create")]
    assert not any(item["attempt_id"] == middle["id"] for item in trace), trace
    assert result(api.get(neighbor_root)) == neighbor_before
    assert result(api.get(neighbor_root + "/events")) == neighbor_events

    # Run the independent session's real CAD after the first one releases its
    # VFS copy. This environment cannot allocate two full image copies at once.
    button(neighbor_page, f"打开预览 {m2.review.B}").click()
    m2.cad.focus_model(neighbor_page, m2.review.B)
    button(neighbor_page, "添加控件").click()
    button(neighbor_page, "参数").click()
    neighbor_panel = neighbor_page.get_by_role("region", name="参数", exact=True)
    button(neighbor_panel, "打开参数草稿").click()
    neighbor_winner = rebuild(neighbor_page, api, neighbor_panel, 2.2, measured=False)
    assert neighbor_winner["base_preview_id"] == neighbor_base["id"]
    assert neighbor_winner["parameters"]["edited_recess_depth_mm"] == 2.2
    assert session()["current_preview_id"] == winner["id"]
    wait_for("Independent Agent did not exit", lambda: deploy.inspect_agent(neighbor_winner["attempt_id"]) is None)
    neighbor_page.close()

    # Exercise the same contract from the editable parameter draft.
    button(page, f"打开预览 {m2.review.B}").click()
    m2.cad.focus_model(page, m2.review.B)
    button(page, "添加控件").click()
    button(page, "参数").click()
    panel = page.get_by_role("region", name="参数", exact=True)
    button(panel, "打开参数草稿").click()
    frozen = session()
    with page.expect_response(lambda response: response.url.endswith("/parameter-edits") and response.request.method == "POST") as built:
        panel.get_by_label("孔深").fill("2.80")
    parameter = result(built.value, 201)
    received = time.monotonic()
    expect(receipt_row(parameter, panel)).to_have_text(ACCEPTED)
    parameter_receipt_s = round(time.monotonic() - received, 3)
    assert parameter["parameter_edit"]["value"] == 2.8 and parameter["base_preview_id"] == base["id"]
    frozen = None
    page.reload()
    expect(receipt_row(parameter, panel)).to_have_text(ACCEPTED)
    expect(panel.get_by_text("正在重建 CAD · 保留上次成功图形", exact=True)).to_be_visible(timeout=95_000)
    progress, = [event for event in events() if event["attempt_id"] == parameter["id"] and event["kind"] == "progress"]
    expect(panel.locator(f'[data-agent-progress-event-id="{progress["id"]}"]')).to_be_visible()
    expect(panel.get_by_text("已应用 2.80 mm", exact=True)).to_be_visible(timeout=95_000)
    wait_for("Parameter Agent did not exit", lambda: deploy.inspect_agent(parameter["id"]) is None)
    parameter_preview = session()["current_preview_id"]
    assert attempt(parameter["id"])["parameter_edit"]["result_preview_id"] == parameter_preview
    page.screenshot(path=output / "parameter-applied.png", animations="disabled")

    # Force an execution failure in scratch only. The release Agent image
    # runs unchanged, including one retry from the saved plan.
    broken, _, _ = submit(2.9)

    def block_plan(receipt):
        path = Path(receipt["workspace_path"])
        assert path.is_relative_to(deploy.data.resolve())
        (path / "plan.json").mkdir()

    block_plan(broken)

    def replacement():
        current = session()["current_attempt_id"]
        return attempt(current) if current != broken["id"] else None

    resumed = wait_for("Failed Agent did not pick up its saved checkpoint", replacement, timeout=95)
    block_plan(resumed)
    expect(turn.get_by_role("status").filter(has_text="构建失败")).to_be_visible(timeout=95_000)
    assert attempt(resumed["id"])["state"] == "failed" and session()["current_preview_id"] == parameter_preview
    assert not any(p["attempt_id"] in (broken["id"], resumed["id"]) for p in previews())
    assert result(api.get("/v1/print-queue"))["items"] == result(api.get("/v1/releases"))["items"] == []
    return {"status": "passed", "real_llm": False, "browser": page.context.browser.version, **timing,
            "one_receipt_in_each_density": True,
            "receipt_event_id": first["acceptance_event"]["id"], "first_agent_event_id": first_progress["id"],
            "rejected_http": 422, "repeat_http": 409, "receipt_survived_reload": True,
            "added_review_while_running": True, "agent": runtime,
            "correction": {"revisions": [item["acceptance_event"] for item in (older, middle, latest)],
                           "middle": middle_timing, "latest": latest_timing, "stale_error": stale["error"]["code"],
                           "receipt_displayed_ns": [middle_displayed_ns, latest_displayed_ns],
                           "receipts_before_old_cleanup": True, "intermediate_container_skipped": True,
                           "stale_progress_and_preview_status": 409, "container_events": trace,
                           "winner_preview_id": winner["id"], "winner_glb_sha256": glb, "exact_depth_mm": wall["length_mm"]},
            "independent_session": {"messages_accepted_during_correction": True,
                                    "cad_state_unchanged_during_correction": True, "built_in_same_workbench_mm": 2.2,
                                    "concurrent_agent_containers_tested": False},
            "parameter_draft": {"receipt_after_201_s": parameter_receipt_s, "receipt_survived_reload": True,
                                "real_agent_event_id": progress["id"], "applied_mm": 2.8},
            "post_acceptance_failure": {"attempt_id": broken["id"], "replacement_id": resumed["id"],
                                        "last_successful_preview_preserved": True}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch-parent", type=Path, required=True)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--web-dir", type=Path, help="Serve a separately staged production build")
    parser.add_argument("--receipt-only", action="store_true", help="Run the first receipt through all display densities")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="marker-live-receipts-", dir=args.scratch_parent) as scratch:
        deploy = Deployment(Path(scratch) / "data", args.output)
        if args.web_dir is not None:
            deploy.env["MARKER_WEB_DIR"] = str(args.web_dir.resolve())
        try:
            url = deploy.start("production")
            deploy.seed(url)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=args.chromium, args=[
                    "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage", "--no-proxy-server",
                ])
                context = browser.new_context(base_url=url, viewport={"width": 1540, "height": 960})
                record_web_crypto(context)
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                try:
                    report = scenario(page, deploy, args.output, args.receipt_only)
                    assert not errors, errors
                except Exception:
                    page.screenshot(path=args.output / "failure.png", animations="disabled")
                    raise
                (args.output / "managed-cad-receipts.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        finally:
            deploy.stop()


if __name__ == "__main__":
    main()

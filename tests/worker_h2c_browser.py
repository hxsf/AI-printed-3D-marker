"""One disposable production Web → Worker → local queue journey with offline Responses."""
import argparse
from contextlib import ExitStack
from functools import partial
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

import compose_provider as offline
from compose_h2c import check_pending, check_slice, first_preview
from http_contract import ROOT, read_line
from m4_queue_http import QUEUE, QueueHTTP, sha
from project_sessions_http import snapshots


def button(node, name):
    return node.get_by_role("button", name=name, exact=True)


def click_post(page, node, name, suffix, status=200):
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(suffix)) as response:
        button(node, name).click()
    assert response.value.status == status, (name, response.value.status)
    return response.value


def create_first(page, c, work, access):
    page.goto("/")
    button(page, "新建项目").click()
    project = page.get_by_role("dialog", name="新建项目")
    project.get_by_label("项目名称").fill("同一首件 · 本机切片验收")
    sid = click_post(page, project, "创建项目", "/v1/projects", 201).json()["default_session_id"]
    root = "/v1/sessions/" + sid
    get = partial(c.request, "GET")
    assert get(root + "/previews") == []
    with offline.loopback(work) as base:
        button(page, "模型设置").click()
        settings = page.get_by_role("dialog", name="模型设置")
        settings.get_by_label("工作台访问口令").fill(access)
        click_post(page, settings, "解锁", "/v1/provider")
        settings.get_by_label("API Base URL").fill(base)
        settings.get_by_label("模型 ID").fill("demo")
        settings.get_by_label("API Key").fill("demo-only")
        config = click_post(page, settings, "保存设置", "/v1/provider").json()
        assert config["base"].rstrip("/") == base.rstrip("/")
        button(settings, "关闭").click()
        page.get_by_role("textbox", name="对话草稿").fill(offline.text)
        response = click_post(page, page, "发送消息", root + "/messages", 201)
        reply = response.json()
        assert reply["source_dispatch"]["status"] == "accepted"
        aid = reply["source_dispatch"]["attempt_id"]
        headers = {"x-workbench-access": access, "x-provider-version": config["version"]}
        code, _, data = c.send("POST", root + "/messages", response.request.post_data_json, headers)
        assert code == 200 and json.loads(data) == reply and get(root + "/messages") == [reply]
    card = page.get_by_role("article", name="已发送消息").filter(has_text=offline.text)
    card.get_by_role("button", name=re.compile("^打开预览 ")).click(timeout=180_000)
    model = page.locator(".model-stage:not(.model-mini)")
    expect(model).to_have_attribute("data-state", "ready", timeout=25_000)
    first = offline.archive(root, aid, get)
    expect(model.locator(".model-canvas")).to_have_attribute("data-preview-id", first["preview"])
    expect(model.locator(".model-canvas canvas")).to_be_visible()
    return first


def create_history(page, c, work, access, endpoint, calls):
    """Reopen the first washer while the current candidate has a different bore."""
    import worker_provider_followup as followup
    from first_project_parameters_browser import open_history
    from message_source_dialogue_browser import assert_dispatch, composer_send, wait_attempt
    from single_host_deployment import record_web_crypto

    record_web_crypto(page.context)
    page.goto("/")
    sid, _ = followup.project(page)
    root = "/v1/sessions/" + sid
    get = partial(c.request, "GET")
    followup.configure(page, endpoint + followup.A, access)
    for text in (followup.SIDE, followup.THICKNESS):
        _, reply = composer_send(page, sid, text)
        expect(page.locator(".sent-message").filter(has_text=text).locator(".conversation-reply")).to_contain_text(
            "方垫片", timeout=15_000)
        question = get("/v1/attempts/" + reply["source_dispatch"]["attempt_id"])
        assert question["state"] == "awaiting_input" and not followup.jobs(work)
    _, reply = composer_send(page, sid, followup.HOLE)
    aid = reply["source_dispatch"]["attempt_id"]
    first = followup.check_cad(page, get, work, root, aid)
    preview = first_preview(c, first)
    assert [row[0] for row in followup.jobs(work)] == [aid]

    text = "把孔径改为 8.8 mm"
    _, edit = composer_send(page, sid, text)
    derived = assert_dispatch(edit, preview)
    wait_attempt(page, derived, "completed")
    card = page.locator(".sent-message").filter(has_text=text).locator("button.preview-card")
    expect(card).to_be_visible(timeout=25_000)
    card.click()
    records = snapshots(get, sid)
    (old, _), (new, source) = records
    assert old == preview and new["attempt_id"] == derived and new["base_preview_id"] == old["id"]
    assert source["parent_commit_id"] == first["source"] and get(root)["current_preview_id"] == new["id"]
    assert new["parameters"] == dict(old["parameters"], hole_diameter_mm=8.8)
    assert new["artifact"]["sha256"] != first["hashes"]["model.stl"] and len(calls) == 3
    expect(page.locator(".editor-pane[data-focused] .model-canvas")).to_have_attribute(
        "data-preview-id", new["id"], timeout=25_000)
    open_history(page, old)
    print("PASS selected history", old["id"], "newer candidate", new["id"], "three Responses calls")
    return first, preview, records


def review_and_queue(page, c, first, preview, output):
    chat = page.get_by_role("region", name="对话", exact=True)
    if not chat.is_visible():
        button(page.locator(".tool-rail.rail-left"), "对话").click()
    chat.get_by_text("准备切片", exact=True).click()
    expect(chat.get_by_label("归档模型")).to_have_value(first["preview"])
    chat.get_by_label("摆放").select_option("one")
    chat.get_by_role("checkbox", name="启用支撑").uncheck()
    page.screenshot(path=output / "01-preview.png")
    with page.expect_response(lambda r: r.url.endswith(f'/previews/{first["preview"]}/approve')) as approved:
        job = click_post(page, chat, "审批模型并切片", "/slices", 202).json()["job"]
    approval = approved.value.json()
    assert job["approval"] == approval and approval["preview_id"] == first["preview"]
    assert approval["model_stl_sha256"] == first["hashes"]["model.stl"]
    assert approval["manifest_sha256"] == first["manifest"]
    button(chat, "打开切片结果 1").click()
    panel = page.get_by_role("region", name="切片结果", exact=True)
    path = "/v1/slices/" + job["slice_id"]
    ready = c.settle(path)
    files = check_slice(c, preview, approval, ready)
    expect(button(panel, "确认此切片结果")).to_be_enabled(timeout=25_000)
    expect(button(panel, "加入本机待打印队列")).to_be_disabled()
    view = page.locator(".slice-view")
    expect(view).to_have_attribute("data-preview-id", first["preview"])
    expect(view).to_have_attribute("data-gcode-sha256", sha(files["plate_1.gcode"]))
    expect(view.locator("canvas")).to_be_visible()
    page.screenshot(path=output / "02-slice.png")
    c.reject("POST", QUEUE, c.selection(ready, "unconfirmed"), "queue_slice_unconfirmed")
    c.reject("POST", path + "/confirm", {**ready["confirm_with"], "sliced_3mf_sha256": "0" * 64},
             "slice_mismatch")
    confirmation = click_post(page, panel, "确认此切片结果", path + "/confirm").json()
    selection = c.selection(ready, confirmation["id"])
    c.reject("POST", QUEUE, {**selection, "receipt_sha256": "0" * 64}, "queue_confirmation_mismatch")
    assert c.request("GET", QUEUE)["items"] == []
    item = click_post(page, panel, "加入本机待打印队列", QUEUE, 201).json()
    c.check_binding(item, preview, approval, ready, selection, plates=1)
    check_pending(c, item, files)
    expect(page.locator(f'[data-queue-id="{item["id"]}"]')).to_contain_text("待打印")
    page.screenshot(path=output / "03-pending.png")
    return item, files


def reopen(page, c, item, files, output):
    writes = []
    page.on("request", lambda r: writes.append(r.url) if r.method != "GET" and QUEUE in r.url else None)
    page.goto("/?session=" + item["binding"]["session_id"])
    button(page, "打开切片结果 1").click()
    panel = page.get_by_role("region", name="切片结果", exact=True)
    expect(button(panel, "切片结果已确认")).to_be_visible()
    expect(page.locator(".slice-view")).to_have_attribute("data-gcode-sha256", sha(files["plate_1.gcode"]))
    expect(panel).to_contain_text(f"队列 #{item['sequence']} · 待打印")
    expect(button(panel, "加入本机待打印队列")).to_have_count(0)
    button(panel, "查看待打印队列").click()
    rows = page.locator("[data-queue-id]")
    expect(rows).to_have_count(1)
    expect(rows).to_have_attribute("data-queue-id", item["id"])
    rows.get_by_text("下载归档", exact=True).click()
    for name in ("receipt.json", "sliced.3mf", "plate_1.gcode"):
        with page.expect_download() as download:
            rows.get_by_role("link", name=name, exact=True).click()
        assert download.value.suggested_filename == name
        assert download.value.path().read_bytes() == files[name]
    c.checked_downloads(item, files)
    assert not writes and c.request("GET", QUEUE)["items"] == [item]
    page.screenshot(path=output / "04-restart.png")


def run(args, stack, work):
    args.output.mkdir(parents=True)
    access = uuid4().hex
    (work / "access").write_text(access)
    (work / "access").chmod(0o600)
    if args.review_history:
        from worker_provider_followup import loopback
        endpoint, calls, _, _ = stack.enter_context(loopback(work))
        cert = work / "fixture.crt"
    else:
        cert = work / "cert"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", work / "pem", "-out", cert], check=True, stderr=subprocess.PIPE)
    c = QueueHTTP("runTest")
    env = dict(PATH=os.environ["PATH"], HOME=str(work), LC_ALL="C.UTF-8", PYTHONDONTWRITEBYTECODE="1")
    (work / "slice").mkdir()
    shared = dict(env, MARKER_SLICE_SCRATCH=str(work / "slice"))

    def start_api(environment):
        api = subprocess.Popen([args.bin_dir / "marker-api", "--single-worker", "--web-dir", args.web_dir,
                                "--cad-python", sys.executable, "--data-dir", work / "data", "--bind", "127.0.0.1:0"],
                               cwd=ROOT, env=environment, stdout=subprocess.PIPE, text=True)
        stack.callback(c.stop, api)
        c.url = read_line(api, 30).split()[1]
        return api

    api = start_api(dict(shared, MARKER_PROVIDER_ACCESS_FILE=str(work / "access"), SSL_CERT_FILE=str(cert)))
    worker = subprocess.Popen([sys.executable, "deploy/worker-entrypoint.py", "--api", c.url,
                               "--work-dir", work / "worker", "--producer-dir", ROOT, "--poll-seconds", "0.1",
                               "--cad-agent", args.bin_dir / "cad-agent", "--python", sys.executable],
                              cwd=ROOT, env=dict(shared, MARKER_BAMBU_ROOT=str(args.bambu_root),
                                                 LD_LIBRARY_PATH=os.environ.get("LD_LIBRARY_PATH", "")))
    stack.callback(c.stop, worker)
    play = stack.enter_context(sync_playwright())
    browser = play.chromium.launch(executable_path=args.chromium, args=[
        "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
    stack.callback(browser.close)
    errors = []

    def new_page():
        page = browser.new_page(base_url=c.url, viewport={"width": 1550, "height": 1000})
        page.on("pageerror", lambda error: errors.append(str(error)))

        def local_only(route):
            if route.request.url.startswith(c.url + "/"):
                route.continue_()
            else:
                errors.append("Unexpected request outside the local API")
                route.abort()

        page.route("**/*", local_only)
        return page

    page = new_page()
    if args.review_history:
        first, preview, records = create_history(page, c, work, access, endpoint, calls)
    else:
        first = create_first(page, c, work, access)
        preview = first_preview(c, first)
    item, files = review_and_queue(page, c, first, preview, args.output)
    page.close()
    c.stop(worker)
    c.stop(api)
    start_api(env)  # Same data, no configured provider, Worker or slice socket.
    get = partial(c.request, "GET")
    if args.review_history:
        assert snapshots(get, preview["session_id"]) == records and len(calls) == 3
    else:
        assert offline.archive(first["root"], first["attempt"], get) == first
    reopen(new_page(), c, item, files, args.output)
    assert not errors, errors
    for name, value in (("first", first), ("queue", item)):
        (args.output / (name + ".json")).write_text(json.dumps(value, indent=2) + "\n")
    for name in ("receipt.json", "sliced.3mf", "plate_1.gcode"):
        (args.output / name).write_bytes(files[name])
    print("PASS browser, one slice, pending after restart", item["id"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review-history", action="store_true",
                        help="Create through three turns, then review the first of two archived models")
    for option in ("bin-dir", "web-dir", "bambu-root", "chromium", "output"):
        parser.add_argument("--" + option, type=lambda value: Path(value).resolve(), required=True)
    with ExitStack() as stack:
        run(parser.parse_args(), stack, Path(stack.enter_context(TemporaryDirectory(prefix="h2c-"))))

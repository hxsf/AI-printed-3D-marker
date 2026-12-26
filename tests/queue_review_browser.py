"""Review the public A/B H2C archives through the production queue with no Worker.

Build the binaries and Web, then run this script with --bambu-studio and
--bambu-profiles. Only fixture setup has a slicer. All faults use disposable
copies or intercepted responses from the loopback API.
"""
import argparse
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import sys
import unittest

from playwright.sync_api import expect, sync_playwright

import http_contract
from feedback_slice_actions_browser import business_state
from feedback_web_actions_browser import conversation_card, wait
from m4_queue_http import PLAN, QUEUE, QueueHTTP
from single_host_deployment import record_web_crypto, secure_model
from single_host_deployment import button


def row(page, item):
    return page.locator(f'[data-queue-id="{item["id"]}"]')


def review(page, item, plate):
    button(row(page, item), f"复核盘 {plate} 刀路").click()


def result(page):
    return page.get_by_role("region", name="切片结果", exact=True)


def verify_view(page, item, plate):
    binding = item["binding"]
    view = page.locator(".editor-pane[data-focused] .slice-view")
    expect(view.locator(".slice-canvas canvas")).to_be_visible(timeout=25_000)
    expect(view).to_have_attribute("data-slice-id", binding["selection"]["slice_id"])
    expect(view).to_have_attribute("data-preview-id", binding["approval"]["preview_id"])
    expect(view).to_have_attribute("data-plate", str(plate))
    digest = binding["artifacts"][f"plate_{plate}.gcode"]["sha256"]
    expect(view).to_have_attribute("data-gcode-sha256", digest)
    seen = page.evaluate("window.archiveDigests")
    for value in (binding["approval"]["manifest_sha256"], binding["selection"]["receipt_sha256"],
                  binding["effective_config_sha256"], digest):
        assert value in seen, value
    panel = result(page)
    expect(panel.locator(".slice-plate-summary[data-selected]")).to_contain_text(digest)
    expect(panel.locator(".slice-actions")).to_have_count(0)
    expect(panel).to_contain_text("只读复核")
    return view


def verify_source(page, item, preview):
    panel = result(page)
    binding = item["binding"]
    details = panel.get_by_role("region", name="队列复核")
    summary = details.get_by_text("审批与切片回执", exact=True)
    summary.click()
    for value in (item["id"], binding["session_id"], binding["model_uid"], preview["source_commit_id"],
                  *binding["selection"].values(), *binding["approval"].values(), binding["effective_config_sha256"],
                  binding["artifacts"]["sliced.3mf"]["sha256"], binding["cad_identity"]["preview_id"]):
        expect(details).to_contain_text(value)
    summary.click()
    for number in (1, 2):
        pane = panel.get_by_role("region", name=f"盘 {number} 切片数据")
        expect(pane).to_contain_text(binding["artifacts"][f"plate_{number}.gcode"]["sha256"])
        expect(pane).to_contain_text("Bambu Lab H2C 0.4 nozzle")
    button(panel, "打开来源模型").click()
    glb = next(f for f in preview["snapshot"]["artifacts"] if f["name"] == "model.glb")
    secure_model(page, page.locator(".editor-pane[data-focused]"), preview["id"], glb["sha256"])
    button(panel, "返回切片刀路").click()


class Review(QueueHTTP):
    def archive(self, preview, support):
        approval = self.approve(preview)
        path = self.submit(approval, {**PLAN, "enable_support": support})
        ready = self.settle(path)
        files = self.check_archive(path, ready, preview, approval, support)
        files["receipt.json"] = self.raw_artifact(path, "receipt.json")
        selection = self.current_selection(path, ready)
        item = self.request("POST", QUEUE, selection, expected=201)
        self.check_binding(item, preview, approval, ready, selection)
        return item, files

    def open_queue(self, browser, sid, current=None, *, count=2):
        page = browser.new_page(base_url=self.url, viewport={"width": 1550, "height": 1000})
        self.addCleanup(page.close)
        record_web_crypto(page.context)
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        allowed = [f"/v1/sessions/{sid}/feedback-actions"] if current else []

        def local_only(route):
            req = route.request
            if req.url.startswith(self.url + "/") and (req.method == "GET" or
                    (req.method == "POST" and req.url[len(self.url):] in allowed)):
                route.continue_()
            else:
                self.errors.append((req.method, req.url))
                route.abort()

        page.route("**/*", local_only)
        page.goto("/?session=" + sid)
        if current:
            with page.expect_response(lambda r: r.url.endswith("/feedback-actions")):
                conversation_card(page, current)
            allowed.clear()
        button(page, "添加控件").click()
        button(page, "本机待打印队列").click()
        expect(page.locator("[data-queue-id]")).to_have_count(count)
        return page

    def test_frozen_queue(self):
        session = self.session()
        sid = session["id"]
        first = self.fake(self.start(session, 0), "v1")
        a, files_a = self.archive(first, False)
        latest = self.fake(self.start(session, 1, first["id"]), "v2")
        b, files_b = self.archive(latest, True)
        other = self.session()["id"]
        self.stop(self.api)
        self.api_args = ("--single-worker", "--web-dir", str(self.args.web_dir), "--cad-python", sys.executable)
        self.start_api()
        self.assertEqual(self.request("GET", f"/v1/sessions/{sid}")["current_preview_id"], latest["id"])
        self.errors = []
        play = sync_playwright().start()
        self.addCleanup(play.stop)
        browser = play.chromium.launch(executable_path=self.args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        self.addCleanup(browser.close)
        page = self.open_queue(browser, sid, latest)
        before = business_state(self.data_dir)
        review(page, a, 2)
        verify_view(page, a, 2)
        verify_source(page, a, first)
        view = verify_view(page, a, 2)
        slider = view.get_by_role("slider", name="显示至切片层")
        slider.press("Home")
        expect(slider).to_have_value("1")
        page.reload()
        verify_view(page, a, 2)
        expect(slider).to_have_value("1")
        print("PASS frozen A plate 2, approval, source model and reload with B current")

        # Hold genuine bytes, then switch plates and queue items before delivery.
        held = []
        path = self.url + a["artifact_base_url"] + "plate_1.gcode"
        page.route(path, lambda route: held.append((route, route.fetch())), times=1)
        button(result(page), "盘 1").click()
        wait(page, "held first plate", lambda: held)
        route, reply = held[0]
        self.assertEqual(reply.body(), files_a["plate_1.gcode"])
        expect(view.locator("canvas")).to_have_count(0)
        button(result(page), "盘 2").click()
        verify_view(page, a, 2)
        expect(slider).to_have_value("1")
        review(page, b, 1)
        verify_view(page, b, 1)
        route.fulfill(response=reply)
        verify_source(page, b, latest)
        verify_view(page, b, 1)
        button(result(page), "盘 2").click()
        verify_view(page, b, 2)
        button(result(page), "并排查看切片").click()
        verify_view(page, b, 1)
        neighbor = page.locator(".editor-pane:not([data-focused]) .slice-view")
        expect(neighbor).to_have_attribute("data-gcode-sha256", b["binding"]["artifacts"]["plate_2.gcode"]["sha256"])
        expect(neighbor.locator("canvas")).to_be_visible()
        button(page, "关闭标签 队列 #2 · 复核 · 对照").click()
        print("PASS switched item and plate while archived bytes were outstanding")

        # Every retry below reopens the same tab. Neither an earlier canvas nor
        # an ordinary slice card may stand in for a bad queue response.
        def rejected(path, inject, message):
            page.route(self.url + path, inject, times=1)
            review(page, a, 2)
            expect(result(page).get_by_role("alert")).to_contain_text(message, timeout=15_000)
            expect(view.locator("canvas")).to_have_count(0)
            expect(result(page).locator(".slice-actions")).to_have_count(0)

        rejected(self.queue_path(a), lambda r: r.fulfill(json=b), "所选的冻结记录不一致")
        rejected("/v1/previews/" + first["id"], lambda r: r.fulfill(json=latest), "来源模型与队列审批不一致")
        source = f'/v1/previews/{first["id"]}/source-version'
        wrong = self.request("GET", source)
        wrong["source"]["source_commit_id"] = latest["source_commit_id"]
        rejected(source, lambda r: r.fulfill(json=wrong), "归档源提交不符")
        slice_path = "/v1/slices/" + a["binding"]["selection"]["slice_id"]
        rejected(slice_path, lambda r: r.fulfill(json={"state": "running"}), "队列中的切片已不可用")
        wrong = self.request("GET", slice_path)
        wrong["confirmation"]["id"] = b["binding"]["selection"]["confirmation_id"]
        rejected(slice_path, lambda r: r.fulfill(json=wrong), "切片确认")
        wrong = self.request("GET", slice_path)
        wrong["job"]["approval"]["id"] = b["binding"]["approval"]["id"]
        rejected(slice_path, lambda r: r.fulfill(json=wrong), "审批")
        rejected(a["artifact_base_url"] + "plate_2.gcode", lambda r: r.fulfill(body=files_a["plate_1.gcode"]),
                 "摘要不符 · plate_2.gcode")
        for name in ("receipt.json", "effective-config.json", "plate_2.gcode"):
            rejected(a["artifact_base_url"] + name, lambda r: r.fulfill(body=files_a[name][:-5]), "摘要不符 · " + name)
        button(view, "重试").click()
        verify_view(page, a, 2)
        # ModelViewport also verifies its own GLB before it can become visible.
        glb = next(f for f in first["snapshot"]["artifacts"] if f["name"] == "model.glb")
        page.route(self.url + glb["download_url"], lambda r: r.fulfill(body=r.fetch().body()[:-5]), times=1)
        button(result(page), "打开来源模型").click()
        model = page.locator(".editor-pane[data-focused] .model-stage")
        expect(model).to_have_attribute("data-state", "error")
        expect(model).to_contain_text("下载资产与归档摘要不符")
        expect(model.locator("canvas")).to_have_count(0)
        button(model, "重试").click()
        secure_model(page, page.locator(".editor-pane[data-focused]"), first["id"], glb["sha256"])
        button(result(page), "返回切片刀路").click()
        verify_view(page, a, 2)
        # Losing view preferences during reload must not silently substitute plate 1.
        page.evaluate("localStorage.removeItem('marker-workbench/slice-view-state-v1')")
        page.reload()
        expect(result(page).get_by_role("alert")).to_contain_text("请重新选盘")
        expect(view.locator("canvas")).to_have_count(0)
        button(result(page), "盘 2").click()
        verify_view(page, a, 2)
        page.evaluate("localStorage.removeItem('marker-workbench/slice-tabs-v1')")
        page.reload()
        focused = page.locator(".editor-pane[data-focused]")
        expect(focused).to_contain_text("无法恢复队列复核")
        expect(focused.locator("canvas")).to_have_count(0)
        review(page, a, 2)
        verify_view(page, a, 2)
        self.assertEqual(business_state(self.data_dir), before)
        self.assertFalse(self.errors, self.errors)
        self.checked_downloads(a, files_a)
        self.checked_downloads(b, files_b)
        print("PASS wrong row, preview, confirmation, approval, plate, truncated files and GLB, lost selection, no writes")

        # Damage only a stopped, disposable copy. The cancelled entry remains
        # cancelled both while its archive is unavailable and after restoration.
        review(page, b, 1)
        verify_view(page, b, 1)
        cancelled = self.request("POST", self.queue_path(b) + "/cancel", {})
        button(page, "刷新队列").click()
        expect(result(page)).to_contain_text("已取消")
        verify_view(page, b, 1)
        page.close()
        self.stop(self.api)
        clean = self.data_dir
        self.data_dir = clean.parent / "damaged"
        shutil.copytree(clean, self.data_dir)
        with closing(sqlite3.connect(self.data_dir / "state.sqlite3")) as db, db:
            db.execute("DROP TRIGGER immutable_slice_artifact_update")
            db.execute("DROP TRIGGER immutable_slice_artifact_delete")
            db.execute("UPDATE slice_artifacts SET content=substr(content,1,length(content)-5) "
                       "WHERE slice_id=? AND name='plate_2.gcode'", (a["binding"]["selection"]["slice_id"],))
            db.execute("DELETE FROM slice_artifacts WHERE slice_id=? AND name='effective-config.json'",
                       (b["binding"]["selection"]["slice_id"],))
        self.start_api()
        page = self.open_queue(browser, other)
        for item, name in ((a, "plate_2.gcode"), (b, "effective-config.json")):
            expect(row(page, item).get_by_role("alert")).to_contain_text(name)
            expect(row(page, item).locator(".slice-plates, a")).to_have_count(0)
        expect(row(page, b)).to_contain_text("已取消")
        page.close()
        self.stop(self.api)
        self.data_dir = clean
        self.start_api()
        page = self.open_queue(browser, other)
        for item in (a, cancelled):
            review(page, item, 2)
            verify_view(page, item, 2)
            self.assertTrue(page.url.endswith("?session=" + other))
        expect(result(page)).to_contain_text("已取消")
        verify_source(page, cancelled, latest)
        verify_view(page, cancelled, 2)
        self.assertEqual(self.request("GET", QUEUE)["items"], [a, cancelled])
        self.assertFalse(self.errors, self.errors)
        print("PASS missing/truncated archives blocked, identical original bytes restored, cancelled history, other session")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", default="target/debug", type=Path)
    parser.add_argument("--web-dir", default="web/dist", type=Path)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--bambu-studio", required=True, type=Path)
    parser.add_argument("--bambu-profiles", required=True, type=Path)
    Review.args = args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    Review.api_args = ("--bambu-studio", str(args.bambu_studio.resolve()),
                       "--bambu-profiles", str(args.bambu_profiles.resolve()))
    ok = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite([Review("test_frozen_queue")])).wasSuccessful()
    raise SystemExit(not ok)

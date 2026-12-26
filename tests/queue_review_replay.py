"""Keep a disposable public two-plate fixture and reuse it without a slicer.

Prepare once with --prepare, --bambu-studio and --bambu-profiles. In replay,
only the independent fixture producer may add B. Every Web request must be GET.
"""
import argparse
from functools import partial
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

import http_contract
from feedback_slice_actions_browser import business_state
from m4_queue_http import QUEUE, sha
from queue_review_browser import Review, button, result, review, verify_source, verify_view


def prepare(case, args):
    args.fixture.mkdir(parents=True, exist_ok=False)
    case.api_args = ("--bambu-studio", str(args.bambu_studio), "--bambu-profiles", str(args.bambu_profiles))
    case.setUp()
    session = case.session()
    original = case.fake(case.start(session, 0), "v1")
    case.assert_snapshot_assets(original, "v1")
    item, files = case.archive(original, False)
    case.checked_downloads(item, files)
    other = case.session()["id"]
    case.stop(case.api)
    shutil.copytree(case.data_dir, args.fixture / "data")
    (args.fixture / "public-a.json").write_text(json.dumps(dict(
        session=session, other=other, item=item, original=original), indent=2) + "\n")
    print("PASS prepared public A", original["id"], "queue", item["id"], len(files), "artifacts")


def replay(case, args, work):
    fixture = json.loads((args.fixture / "public-a.json").read_text())
    session, original, item = fixture["session"], fixture["original"], fixture["item"]
    sid = session["id"]
    case.data_dir = work / "data"
    shutil.copytree(args.fixture / "data", case.data_dir)
    case.api_args = ("--single-worker", "--web-dir", str(args.web_dir), "--cad-python", sys.executable)
    case.processes, case.errors = [], []
    case.addCleanup(case.stop_all)
    case.start_api()
    root = "/v1/sessions/" + sid
    get = partial(case.request, "GET")
    assert get(root + "/previews") == [original] and get(QUEUE)["items"] == [item]
    case.assert_snapshot_assets(original, "v1")
    play = sync_playwright().start()
    case.addCleanup(play.stop)
    browser = play.chromium.launch(executable_path=args.chromium, args=[
        "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
        "--disable-background-networking", "--disable-sync"])
    case.addCleanup(browser.close)
    before = business_state(case.data_dir)
    page = case.open_queue(browser, sid, count=1)
    review(page, item, 2)
    view = verify_view(page, item, 2)
    slider = view.get_by_role("slider", name="显示至切片层")
    slider.press("Home")
    expect(slider).to_have_value("1")
    assert business_state(case.data_dir) == before and not case.errors, case.errors

    # The producer, outside the read-only browser, publishes an unsliced
    # successor while A's second plate is open. Never enqueue B as a substitute.
    latest = case.fake(case.start(session, 1, original["id"]), "v2")
    case.assert_snapshot_assets(latest, "v2")
    assert get(root)["current_preview_id"] == latest["id"] != original["id"]
    after = business_state(case.data_dir)
    expect(button(page, "打开预览 修订 2 · b-counterbore")).to_be_visible(timeout=20_000)
    verify_view(page, item, 2)
    verify_source(page, item, original)
    verify_view(page, item, 2)
    page.reload()
    verify_view(page, item, 2)
    expect(slider).to_have_value("1")
    print("PASS B arrived while A plate 2 stayed selected, original GLB, G-code and layer after reload",
          latest["id"], item["binding"]["artifacts"]["plate_2.gcode"]["sha256"])

    # Reopen in the same tab with genuine bytes from the wrong archive or
    # plate. Intercepts must not relax the Web GET-only rule.
    def rejected(path, **body):
        def substitute(route):
            assert route.request.method == "GET"
            route.fulfill(**body)
        page.route(case.url + path, substitute, times=1)
        review(page, item, 2)

    rejected("/v1/previews/" + original["id"], json=latest)
    expect(result(page).get_by_role("alert")).to_contain_text("来源模型与队列审批不一致", timeout=15_000)
    expect(view.locator("canvas")).to_have_count(0)
    artifacts = item["artifact_base_url"]
    status, _, wrong_plate = case.send("GET", artifacts + "plate_1.gcode")
    assert status == 200 and sha(wrong_plate) == item["binding"]["artifacts"]["plate_1.gcode"]["sha256"]
    rejected(artifacts + "plate_2.gcode", body=wrong_plate)
    expect(result(page).get_by_role("alert")).to_contain_text("摘要不符 · plate_2.gcode", timeout=15_000)
    expect(view.locator("canvas")).to_have_count(0)
    expect(result(page).locator(".slice-actions")).to_have_count(0)
    button(view, "重试").click()
    verify_view(page, item, 2)
    print("PASS rejected B substitution and mismatched plate bytes, retry recovered A plate 2")
    page.close()
    page = case.open_queue(browser, fixture["other"], count=1)
    review(page, item, 1)
    verify_view(page, item, 1)
    button(result(page), "盘 2").click()
    verify_view(page, item, 2)
    verify_source(page, item, original)
    verify_view(page, item, 2)
    assert page.url.endswith("?session=" + fixture["other"])
    page.close()
    assert get(QUEUE)["items"] == [item] and get(root + "/previews") == [original, latest]
    assert business_state(case.data_dir) == after and not case.errors, case.errors
    print("PASS GET-only review from another session, one frozen queue item and no business writes", item["id"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--bambu-studio", type=Path)
    parser.add_argument("--bambu-profiles", type=Path)
    parser.add_argument("--bin-dir", default=Path("target/debug"), type=Path)
    parser.add_argument("--web-dir", default=Path("web/dist"), type=Path)
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    if args.prepare and not (args.bambu_studio and args.bambu_profiles):
        parser.error("preparation requires the Bambu executable and BBL profiles")
    http_contract.BIN_DIR = args.bin_dir.resolve()
    args.web_dir = args.web_dir.resolve()
    case = Review("runTest")
    with TemporaryDirectory() as directory:
        try:
            if args.prepare:
                prepare(case, args)
            else:
                replay(case, args, Path(directory).resolve())
        finally:
            case.doCleanups()

"""Pin a historical slice target among existing archives with the slicer disabled."""
from hashlib import sha256
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from uuid import UUID

from playwright.sync_api import expect, sync_playwright

from single_host_deployment import download_archive, history_item
from project_sessions_http import api, archive_revision, submit


def check(page, get, url):
    project = get("/v1/projects", submit(start=dict(kind="blank")), 201)
    root = "/v1/sessions/" + project["default_session_id"]

    errors, writes, glbs = [], [], []

    def observe(request):
        if request.url.endswith("/model.glb"):
            glbs.append(request.url)
        if request.method == "POST" and request.url.endswith(("/approve", "/slices")):
            writes.append(request.url)

    page.on("request", observe)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
    chat = page.get_by_role("region", name="对话", exact=True)
    prepare = chat.get_by_text("准备切片", exact=True)
    target = chat.get_by_label("归档模型")
    placement = chat.get_by_label("摆放")
    support = chat.get_by_role("checkbox", name="启用支撑")
    approve = chat.get_by_role("button", name="审批模型并切片")
    focused = page.locator(".editor-pane[data-focused] .model-stage")

    def ready(preview):
        expect(focused).to_have_attribute("data-state", "ready", timeout=20_000)
        expect(focused.locator(".model-canvas")).to_have_attribute("data-preview-id", preview["id"])
        expect(focused.locator("canvas")).to_be_visible()

    def blocked():
        expect(approve).to_be_disabled()
        # Exercise the form guard as well as the disabled button.
        chat.locator(".slice-start form").evaluate("form => form.requestSubmit()")

    def reopen_chat():
        page.get_by_role("button", name="关闭对话", exact=True).click()
        page.locator(".tool-rail.rail-left").get_by_role("button", name="对话", exact=True).click()
        expect(prepare).to_be_visible()

    def confirm_target(preview):
        ready(preview)
        pid = preview["id"]
        expect(target).to_have_value(pid)
        expect(placement).to_have_value("one")
        expect(support).not_to_be_checked()
        expect(approve).to_be_enabled()
        _, files = download_archive(page, preview)
        with page.expect_response(lambda r: r.url.endswith("/approve")) as reply, \
                page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/slices")) as job:
            approve.click()
        approved = reply.value
        assert approved.status == 200 and approved.url == f"{url}/v1/previews/{pid}/approve"
        manifest = sha256(files["manifest.json"]).hexdigest()
        assert approved.request.post_data_json == {"manifest_sha256": manifest}
        receipt = approved.json()
        assert str(UUID(receipt["id"])) == receipt["id"] and receipt["preview_id"] == pid
        assert receipt["manifest_sha256"] == manifest == preview["snapshot"]["manifest_sha256"]
        stl = get(f"/v1/previews/{receipt['preview_id']}/model.stl", raw=True)
        assert stl == files["model.stl"] and sha256(stl).hexdigest() == receipt["model_stl_sha256"]
        assert job.value.url == f"{url}/v1/model-approvals/{receipt['id']}/slices"
        body = job.value.request.post_data_json
        assert body == dict(
            submission_id=str(UUID(body["submission_id"])),
            presets=dict(machine="Bambu Lab H2C 0.4 nozzle", filament="Bambu PETG Basic @BBL H2C 0.4 nozzle",
                         process="0.20mm Standard @BBL H2C", bed="Textured PEI Plate"),
            plates=[dict(center_mm=[100, 110], orientation="upright")], enable_support=False)
        assert job.value.status == 503 and job.value.json()["error"]["code"] == "slicer_disabled"
        assert writes == [approved.url, job.value.url], writes
        writes.clear()
        print("PASS", preview["id"], receipt, flush=True)

    first = archive_revision(get, root, "v1")
    page.goto("/")
    ready(first)
    prepare.press("Enter")
    expect(target).to_have_value(first["id"])
    expect(approve).to_be_enabled()
    placement.select_option("one")
    support.uncheck()

    # Omit the selected UUID from one catalog refresh. Even when the editor
    # falls back to another valid model, the open form has no valid target.
    def omit_first(route):
        response = route.fetch()
        route.fulfill(response=response, json=[p for p in response.json() if p["id"] != first["id"]])

    page.route(url + root + "/previews", omit_first, times=1)
    old = archive_revision(get, root, "v2", first["id"])
    expect(target.locator(f'option[value="{old["id"]}"]')).to_have_count(1, timeout=20_000)
    ready(old)
    expect(target).to_have_value("")
    blocked()
    prepare.click()
    history_item(page, old).locator("button.preview-card").click()
    ready(old)
    prepare.click()
    expect(target).to_have_value(old["id"])
    new = archive_revision(get, root, "v1", old["id"])
    expect(target.locator(f'option[value="{new["id"]}"]')).to_have_count(1, timeout=20_000)
    assert get(root)["current_preview_id"] == new["id"]
    assert new["artifact"]["sha256"] != old["artifact"]["sha256"]
    assert not any(new["id"] in path for path in glbs)
    confirm_target(old)

    # Reopening on history must still pin the old model. Keep a second model
    # visible so the pending GLB can really finish after the user changes focus.
    prepare.click()
    history_item(page, first).locator("button.preview-card").click()
    ready(first)
    history_item(page, old).locator("button.preview-card").click()
    ready(old)
    prepare.click()
    expect(target).to_have_value(old["id"])
    page.get_by_role("button", name="拆分视图").click()
    page.get_by_role("button", name="左右分屏").click()
    ready(old)
    held = []
    glb = f"{url}/v1/previews/{new['id']}/artifacts/model.glb"
    page.route(glb, lambda route: held.append(route), times=1)
    with page.expect_request(glb):
        target.select_option(new["id"])
    expect(focused).to_have_attribute("data-state", "loading")
    blocked()
    target.select_option(first["id"])
    ready(first)
    route, = held
    route.fulfill(response=route.fetch())
    other = page.locator(f'#viewer-model-{new["id"]} .model-stage')
    expect(other).to_have_attribute("data-state", "ready", timeout=20_000)
    ready(first)
    expect(target).to_have_value(first["id"])
    expect(approve).to_be_enabled()
    page.locator(f'#tab-model-{new["id"]}').click()
    ready(new)
    expect(target).to_have_value(first["id"])
    blocked()

    # A failed load, a different ready pane and a navigator never authorize it.
    page.route(f"**/previews/{old['id']}/artifacts/model.glb", lambda route: route.abort(), times=1)
    target.select_option(old["id"])
    expect(focused).to_have_attribute("data-state", "error")
    blocked()
    focused.get_by_role("button", name="重试").click()
    ready(old)
    expect(approve).to_be_enabled()
    target.select_option(new["id"])
    ready(new)
    reopen_chat()
    confirm_target(new)

    prepare.press("Space")
    reopen_chat()
    expect(target).to_be_hidden()
    for _ in range(3):
        page.get_by_role("button", name="关闭标签 " + old["cad_identity"]["part_id"]).first.click()
    expect(page.get_by_role("tab")).to_have_count(0)
    prepare.click()
    expect(target).to_have_value("")
    blocked()
    target.select_option(old["id"])
    ready(old)
    expect(approve).to_be_enabled()
    expect(placement).to_have_value("one")
    expect(support).not_to_be_checked()
    assert not errors and not writes, (errors, writes)
    assert get(root + "/slices")["items"] == []
    print("PASS single, missing target, history, poll, delayed GLB, split focus, failure/retry and no model")


if __name__ == "__main__":
    binaries, web = (Path(arg).resolve() for arg in sys.argv[1:])
    for key in ("OPENAI_API_KEY", "MARKER_PROVIDER_ACCESS_FILE", "MARKER_SLICE_SCRATCH"):
        os.environ.pop(key, None)
    options = ("--single-worker", "--web-dir", web, "--cad-python", sys.executable)
    with TemporaryDirectory() as work, sync_playwright() as pw:
        tmp = Path(work)
        with api(binaries, tmp / "data", *options) as (get, url):
            browser = pw.chromium.launch(executable_path=shutil.which("chromium"), args=[
                "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
            check(browser.new_page(base_url=url, viewport={"width": 1600, "height": 1000}), get, url)
            browser.close()

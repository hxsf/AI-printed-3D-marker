#!/usr/bin/env python3
"""Cold-start the production launcher and verify real work through restart."""

import argparse
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "deploy" / "workbench"
DOCKER_ENV = {"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"}


def wait_for(note, read, timeout=70):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := read():
            return result
        time.sleep(0.12)
    raise AssertionError(note)


def result(response, expected=200):
    assert response.status == expected, (response.status, response.text())
    return response.json()


class Deployment:
    def __init__(self, data, output):
        self.data = data
        self.output = output
        self.env = {**os.environ, "MARKER_DATA_DIR": str(data), "MARKER_BIND": "127.0.0.1:0"}
        self.env.pop("MARKER_URL", None)
        self.socket = self.env.get("MARKER_DOCKER_SOCKET") or (
            f"{self.env['XDG_RUNTIME_DIR']}/docker.sock" if self.env.get("XDG_RUNTIME_DIR")
            else "/var/run/docker.sock")
        self.process = None

    def start(self, label):
        log = self.output / f"{label}.log"
        with log.open("w") as streams:
            self.process = subprocess.Popen([LAUNCHER, "run"], env=self.env, stdout=streams, stderr=streams)

        def announced():
            lines = log.read_text(errors="replace").splitlines()
            if self.process.poll() is not None:
                raise AssertionError("\n".join(lines))
            return next((line.removeprefix("LISTENING ") for line in lines if line.startswith("LISTENING ")), None)

        try:
            return wait_for(f"{label} startup timed out; see {log}", announced, timeout=140)
        except BaseException:
            self.stop()
            raise

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            assert self.process.wait(timeout=60) == 0
        self.process = None

    def seed(self, url):
        return subprocess.run([LAUNCHER, "seed"], env={**self.env, "MARKER_URL": url},
                              check=True, text=True, capture_output=True, timeout=45).stdout.strip()

    def inspect_agent(self, attempt):
        item = subprocess.run(["docker", "--host", f"unix://{self.socket}", "inspect", f"marker-agent-{attempt}"],
                              env={key: value for key, value in self.env.items() if key not in DOCKER_ENV},
                              text=True, capture_output=True, timeout=15)
        return json.loads(item.stdout)[0] if item.returncode == 0 else None

    def check_startup_error(self):
        missing = self.data.parent / "missing-bambu-cli"
        run = subprocess.run([LAUNCHER, "run"], env={**self.env, "BAMBU_STUDIO": str(missing)},
                             text=True, capture_output=True, timeout=45)
        assert run.returncode and "Bambu Studio executable" in run.stderr and str(missing) in run.stderr
        assert "LISTENING" not in run.stdout and not self.data.exists()
        return {"exit_code": run.returncode, "diagnostic": "Bambu Studio executable", "before_database_creation": True}


def record_web_crypto(context):
    context.add_init_script(r"""{
      window.archiveDigests = [];
      if (window.crypto.subtle) {
        const digest = SubtleCrypto.prototype.digest;
        SubtleCrypto.prototype.digest = async function (...args) {
          const value = await Reflect.apply(digest, this, args);
          const hex = Array.from(new Uint8Array(value), byte => byte.toString(16).padStart(2, '0')).join('');
          window.archiveDigests.push(hex);
          return value;
        };
      }
    }""")


def secure_model(page, pane, preview_id, digest):
    expect(pane.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=25_000)
    expect(pane.locator(".model-canvas")).to_have_attribute("data-preview-id", preview_id)
    page.wait_for_function("hash => window.archiveDigests.includes(hash)", arg=digest)


def agent_mounts(deploy, attempt):
    runtime = wait_for("Agent container was never running", lambda: (
        found if (found := deploy.inspect_agent(attempt["id"])) and found["State"]["Running"] else None))
    mounts = {mount["Destination"]: mount for mount in runtime["Mounts"]}
    assert set(mounts) == {"/work", "/run/marker-agent.sock"}
    assert Path(mounts["/work"]["Source"]) == Path(attempt["workspace_path"]) and mounts["/work"]["RW"]
    socket = deploy.data / "agent-sockets" / f"{attempt['id']}.sock"
    assert Path(mounts["/run/marker-agent.sock"]["Source"]) == socket and not mounts["/run/marker-agent.sock"]["RW"]
    config = runtime["HostConfig"]
    assert config["NetworkMode"] == "none" and config["ReadonlyRootfs"] and "ALL" in config["CapDrop"]
    return {"user": runtime["Config"]["User"], "mounts": {name: mount["RW"] for name, mount in mounts.items()},
            "network_mode": config["NetworkMode"], "read_only_rootfs": config["ReadonlyRootfs"]}


def rewrite(page, api, deploy, original):
    pane = page.get_by_role("tabpanel").filter(has=page.locator(".model-canvas"))
    page.get_by_role("button", name="打开预览 修订版 · 平底沉孔").click()
    before = next(entry["sha256"] for entry in original["snapshot"]["artifacts"] if entry["name"] == "model.glb")
    secure_model(page, pane, original["id"], before)
    page.get_by_role("button", name="添加控件", exact=True).click()
    page.get_by_role("button", name="参数", exact=True).click()
    panel = page.get_by_role("region", name="参数", exact=True)
    panel.get_by_role("button", name="打开参数草稿").click()
    expect(page.get_by_text("实测孔深 1.80 mm", exact=True)).to_be_visible(timeout=25_000)
    with page.expect_response(lambda r: r.url.endswith("/parameter-edits") and r.request.method == "POST") as accepted:
        panel.get_by_role("textbox", name="孔深").fill("2.40")
    attempt = result(accepted.value, 201)
    mounts = agent_mounts(deploy, attempt)
    expect(page.get_by_text("实测孔深 2.40 mm", exact=True)).to_be_visible(timeout=95_000)
    finished = result(api.get(f"/v1/attempts/{attempt['id']}"))
    assert finished["state"] == "completed"
    winner_id = finished["parameter_edit"]["result_preview_id"]
    winner = result(api.get(f"/v1/previews/{winner_id}"))
    assert winner["base_preview_id"] == original["id"]
    digest = next(entry["sha256"] for entry in winner["snapshot"]["artifacts"] if entry["name"] == "model.glb")
    assert digest != before
    secure_model(page, pane, winner_id, digest)
    wait_for("Completed Agent socket was not removed",
             lambda: not (deploy.data / "agent-sockets" / f"{attempt['id']}.sock").exists())
    return winner, {"preview_id": winner_id, "attempt_id": attempt["id"], "browser_glb_sha256": digest,
                    "exact_depth_mm": 2.4, "agent": mounts}


def finish_slice(page, api, winner):
    chat = page.get_by_role("region", name="对话", exact=True)
    chat.get_by_text("准备切片", exact=True).click()
    chat.get_by_label("归档模型").select_option(value=winner["id"])
    with page.expect_response(lambda r: "/model-approvals/" in r.url and r.request.method == "POST") as accepted:
        chat.get_by_role("button", name="审批模型并切片").click()
    job = result(accepted.value, 202)["job"]
    assert job["approval"]["preview_id"] == winner["id"]
    chat.get_by_role("button", name="打开切片结果 1").click()
    panel = page.get_by_role("region", name="切片结果", exact=True)
    expect(panel.get_by_role("button", name="确认此切片结果")).to_be_enabled(timeout=110_000)
    record = result(api.get(f"/v1/slices/{job['slice_id']}"))
    assert record["state"] == "ready"
    digests = record["confirm_with"]["plate_gcode_sha256"]
    assert len(digests) == 2 and digests[0] != digests[1]
    panel.get_by_role("button", name="盘 2", exact=True).click()
    view = page.locator(f'.slice-view[data-slice-id="{job["slice_id"]}"]')
    expect(view.locator("canvas")).to_be_visible(timeout=25_000)
    expect(view).to_have_attribute("data-plate", "2")
    expect(view).to_have_attribute("data-gcode-sha256", digests[1])
    page.wait_for_function("hash => window.archiveDigests.includes(hash)", arg=digests[1])
    expect(panel.get_by_role("button", name="加入本机待打印队列")).to_be_disabled()
    panel.get_by_role("button", name="确认此切片结果").click()
    expect(panel.get_by_role("button", name="切片结果已确认")).to_be_visible()
    assert result(api.get("/v1/print-queue"))["items"] == []
    with page.expect_response(lambda r: r.url.endswith("/v1/print-queue") and r.request.method == "POST") as queued:
        panel.get_by_role("button", name="加入本机待打印队列").click()
    entry = result(queued.value, 201)
    expect(page.locator(f'[data-queue-id="{entry["id"]}"]')).to_be_visible()
    return result(api.get(f"/v1/slices/{job['slice_id']}")), entry


def archives(api, item):
    assets = {}
    for name, manifest in item["binding"]["artifacts"].items():
        response = api.get(item["artifact_base_url"] + name)
        assert response.ok
        data = response.body()
        assert len(data) == manifest["byte_length"] and sha256(data).hexdigest() == manifest["sha256"]
        assets[name] = data
    return assets


def context_status(page):
    return page.evaluate("({isSecureContext, crypto_subtle: Boolean(window.crypto?.subtle)})")


def scenario(browser, deploy, lan_ip):
    failure = deploy.check_startup_error()
    url = deploy.start("cold-start")
    origin = urlsplit(url)
    assert origin.hostname == "127.0.0.1"
    deploy.env["MARKER_BIND"] = origin.netloc
    context = browser.new_context(base_url=url, viewport={"width": 1440, "height": 940})
    record_web_crypto(context)
    api = context.request
    assert result(api.get("/health")) == {"status": "ok"}
    first = api.get("/workbench-sessions.json")
    assert first.headers["cache-control"] == "no-store"
    assert result(first)["sessions"] == []
    assert api.get("/state.sqlite3").status == 404
    assert api.get("/src/main.tsx").status == 404
    assert api.get("/@vite/client").status == 404
    assert deploy.seed(url) == "Configured the public A/B review."
    catalog = result(api.get("/workbench-sessions.json"))
    assert deploy.seed(url) == "Public A/B review is already configured."
    assert result(api.get("/workbench-sessions.json")) == catalog
    session = catalog["sessions"][0]["id"]
    session_route = f"/v1/sessions/{session}"
    previews = result(api.get(f"{session_route}/previews"))
    original = next(preview for preview in previews if preview["cad_identity"]["version"] == "b-counterbore")

    page = context.new_page()
    requests = []
    page.on("request", lambda request: requests.append(request.url))
    page.goto(url)
    secure = context_status(page)
    assert secure == {"isSecureContext": True, "crypto_subtle": True}
    winner, cad = rewrite(page, api, deploy, original)
    page.screenshot(path=str(deploy.output / "production-cad.png"))
    sliced, item = finish_slice(page, api, winner)
    original_archive = archives(api, item)
    page.screenshot(path=str(deploy.output / "production-slice.png"))
    assert requests and all(urlsplit(address).netloc == origin.netloc for address in requests)

    status = result(api.get(session_route))
    active = result(api.post(f"{session_route}/parameter-edits", data={
        "expected_input_revision": status["input_revision"], "base_preview_id": winner["id"],
        "parameter": {"parameter_id": "recess_depth_mm", "value": 2.7},
    }), 201)
    agent_mounts(deploy, active)
    assert result(api.get(f"/v1/attempts/{active['id']}"))["state"] == "running"
    deploy.stop()
    assert deploy.inspect_agent(active["id"]) is None
    assert not list((deploy.data / "agent-sockets").glob("*.sock"))
    assert not list(deploy.data.glob("slice-work-*"))

    assert deploy.start("restart") == url
    assert result(api.get("/workbench-sessions.json")) == catalog
    assert result(api.get(session_route))["current_preview_id"] == winner["id"]
    assert result(api.get(session_route))["state"] == "idle"
    assert result(api.get(f"/v1/attempts/{active['id']}"))["state"] == "failed"
    assert result(api.get(f"/v1/print-queue/{item['id']}")) == item
    sid = sliced["job"]["slice_id"]
    assert result(api.get(f"/v1/slices/{sid}")) == sliced
    assert archives(api, item) == original_archive
    page.reload()
    plate2 = sliced["confirm_with"]["plate_gcode_sha256"][1]
    expect(page.locator(f'.slice-view[data-slice-id="{sid}"][data-plate="2"] canvas')).to_be_visible(timeout=30_000)
    page.wait_for_function("hash => window.archiveDigests.includes(hash)", arg=plate2)
    expect(page.locator(f'[data-queue-id="{item["id"]}"]')).to_be_visible()
    context.close()

    negative = None
    deploy.stop()
    if lan_ip:
        deploy.env["MARKER_BIND"] = f"{lan_ip}:0"
        lan = deploy.start("insecure-lan")
        page = browser.new_page()
        assert page.goto(lan).ok
        security = context_status(page)
        assert security == {"isSecureContext": False, "crypto_subtle": False}
        expect(page.get_by_text("工作台需要安全来源", exact=True)).to_be_visible()
        expect(page.get_by_text("无法校验归档。", exact=False)).to_contain_text("浏览器信任的 HTTPS")
        assert page.locator("canvas").count() == 0
        negative = {"origin_type": "ordinary private-IP HTTP", **security, "archive_access_guidance_visible": True}
        page.close()
        deploy.stop()

    return {
        "status": "passed", "chromium": browser.version, "loopback_browser": secure, "lan_http": negative,
        "startup_failure": failure, "single_origin": True, "production_assets": True, "seed_idempotent": True,
        "cad": cad, "slice": {"id": sid, "archive_digest_count": len(original_archive),
        "slicer": sliced["result"]["slicer_observations"]["slicer"], "observations": sliced["result"]["slicer_observations"]["plates"],
        "browser_plate_2_sha256": plate2, "queue_item": item["id"]},
        "restart": {"interrupted_attempt": active["id"], "state": "failed", "owned_container_removed": True,
        "attempt_sockets_removed": True, "queue_and_19_archives_equal": len(original_archive) == 19,
        "reopened_plate_2_in_chromium": True},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch-parent", type=Path, default=Path("/tmp"))
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--lan-ip", type=ipaddress.IPv4Address, help="Optional isolated private IPv4 on this test host")
    args = parser.parse_args()
    if args.lan_ip and (not args.lan_ip.is_private or args.lan_ip.is_loopback or args.lan_ip.is_unspecified):
        parser.error("--lan-ip must be a private non-loopback IPv4 on this test host")
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="m40-", dir=args.scratch_parent) as temporary, sync_playwright() as p:
        deploy = Deployment(Path(temporary).resolve() / "data", args.output)
        browser = p.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage", "--no-proxy-server",
        ])
        try:
            evidence = scenario(browser, deploy, args.lan_ip)
            (args.output / "deployment.json").write_text(json.dumps(evidence, indent=2, ensure_ascii=False) + "\n")
        finally:
            browser.close()
            deploy.stop()


if __name__ == "__main__":
    main()

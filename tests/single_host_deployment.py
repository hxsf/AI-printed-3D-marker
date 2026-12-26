#!/usr/bin/env python3
"""Shared production launcher, archive, history and browser controls."""

from hashlib import sha256
from importlib import import_module
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from playwright.sync_api import expect


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "deploy" / "workbench"
sys.path.insert(0, str(ROOT / "web" / "scripts"))
cad_ui = import_module("check-cad-review")
measure_ui = import_module("check-measurement-toolbar")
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
    def __init__(self, data, output, command=None):
        self.data = data
        self.output = output
        self.command = command or [LAUNCHER, "run"]
        self.env = {**os.environ, "MARKER_DATA_DIR": str(data), "MARKER_BIND": "127.0.0.1:0"}
        self.env.pop("MARKER_URL", None)
        self.socket = self.env.get("MARKER_DOCKER_SOCKET") or (
            f"{self.env['XDG_RUNTIME_DIR']}/docker.sock" if self.env.get("XDG_RUNTIME_DIR")
            else "/var/run/docker.sock")
        self.process = None
        self.url = None

    def start(self, label):
        log = self.output / f"{label}.log"
        with log.open("w") as streams:
            self.process = subprocess.Popen(self.command, env=self.env, stdout=streams, stderr=streams)

        def announced():
            lines = log.read_text(errors="replace").splitlines()
            if self.process.poll() is not None:
                raise AssertionError("\n".join(lines))
            return next((line.removeprefix("LISTENING ") for line in lines if line.startswith("LISTENING ")), None)

        try:
            self.url = wait_for(f"{label} startup timed out; see {log}", announced, timeout=140)
            return self.url
        except BaseException:
            self.stop()
            raise

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            assert self.process.wait(timeout=60) == 0
        self.process = None
        self.url = None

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
    return {"image_id": runtime["Image"], "user": runtime["Config"]["User"],
            "mounts": {name: mount["RW"] for name, mount in mounts.items()},
            "network_mode": config["NetworkMode"], "read_only_rootfs": config["ReadonlyRootfs"]}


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


def history_panel(page):
    panel = page.get_by_role('region', name='项目版本历史', exact=True)
    if not panel.count():
        # The existing rail is deliberately scoped: Add controls has a second
        # button with the same accessible name when its menu is open.
        page.locator('.tool-rail.rail-left').get_by_role(
            'button', name='项目版本历史', exact=True).click()
    expect(panel).to_be_visible()
    return panel


def history_item(page, preview):
    panel = history_panel(page)
    item = panel.locator('.history-item').filter(has_text=preview['id'])
    expect(item).to_have_count(1)
    details = item.locator('details')
    if details.get_attribute('open') is None:
        item.locator('summary').click()
    expect(item.locator('dd').filter(has_text=preview['id'])).to_have_text(preview['id'])
    expect(item.locator('dd').filter(has_text=preview['source_commit_id'])).to_have_text(
        preview['source_commit_id'])
    return item


def open_history(page, preview):
    item = history_item(page, preview)
    item.locator('button.preview-card').click()
    # Both source snapshots may retain the same producer version caption. The
    # existing editor's archive-specific control ID disambiguates them.
    expect(page.locator(f'[role="tab"][aria-controls="viewer-model-{preview["id"]}"]')).to_have_attribute(
        'aria-selected', 'true')
    pane = cad_ui.focused(page)
    glb = next(asset for asset in preview['snapshot']['artifacts'] if asset['name'] == 'model.glb')
    secure_model(page, pane, preview['id'], glb['sha256'])
    assert pane.locator('.model-canvas').get_attribute('data-diff-side') is None
    return pane


def api(page, path, body=None, expected=200):
    response = page.request.get(path) if body is None else page.request.post(path, data=body)
    assert response.status == expected, (path, response.status, response.text())
    return response.json()


def state(page, sid):
    root = '/v1/sessions/' + sid
    return {name: api(page, root + suffix) for name, suffix in
            [('session',''), ('events','/events'), ('previews','/previews')]}


def download_archive(page, preview, output=None):
    records, bodies = {}, {}
    for entry in preview['snapshot']['artifacts']:
        response = page.request.get(entry['download_url'])
        assert response.ok, (entry['name'], response.status)
        body = response.body()
        assert len(body)==entry['byte_length'] and sha256(body).hexdigest()==entry['sha256']
        records[entry['name']] = {'bytes':len(body),'sha256':sha256(body).hexdigest()}
        bodies[entry['name']] = body
        if output is not None:
            destination = output / entry['name']
            destination.parent.mkdir(parents=True,exist_ok=True)
            destination.write_bytes(body)
    manifest = page.request.get(preview['snapshot']['manifest_url'])
    assert manifest.ok and sha256(manifest.body()).hexdigest()==preview['snapshot']['manifest_sha256']
    records['manifest.json'] = {'bytes':len(manifest.body()),'sha256':sha256(manifest.body()).hexdigest()}
    return records,bodies


def mark_visible(page, candidate, output, label):
    pane = cad_ui.focused(page)
    cad_ui.button(pane, '适合窗口').click()
    cad_ui.button(pane, '顶视图').click()
    toolbar = page.get_by_role('toolbar', name='公共工具栏', exact=True)
    cad_ui.button(toolbar, '标注').click()
    screen = measure_ui.project(page, (10, 10, 6))
    page.mouse.move(*screen)
    with page.expect_response(lambda response: response.request.method == 'POST'
                              and response.url.endswith('/annotations')) as pending:
        page.mouse.click(*screen)
    response = pending.value
    assert response.status == 201, response.text()
    annotation = response.json()
    assert annotation['reference']['preview_id'] == candidate['id']
    assert annotation['reference']['kind'] == 'face'
    attachments = page.get_by_label('标注附件', exact=True)
    # Earlier rejected messages deliberately retain their draft attachments.
    # Use their existing checkboxes to submit only the just-created annotation.
    checked = attachments.get_by_role('checkbox', checked=True)
    while checked.count() > 1:
        checked.first.uncheck()
    expect(attachments.get_by_role('checkbox', checked=True)).to_have_count(1)
    page.screenshot(path=output / (label + '-annotation.png'), animations='disabled')
    return {'annotation': annotation, 'actual_mouse_coordinates': screen,
            'CAD_point_mm': [10, 10, 6],
            'active_model_preview_id': pane.locator('.model-canvas').get_attribute('data-preview-id')}


def button(node, name):
    return node.get_by_role("button", name=name, exact=True)


def click_post(page, node, name, suffix, status=200):
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(suffix)) as response:
        button(node, name).click()
    assert response.value.status == status, (name, response.value.status)
    return response.value

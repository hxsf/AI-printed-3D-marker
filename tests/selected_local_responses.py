"""Responses startup boundaries and an ordinary, real HTTPS browser control.

Only a loopback TLS fixture answers. The scoped API integration belongs to
selected_agent_browser.py. This test deliberately hides the scoped capability
to check teardown even when the API supports it. No trial or CAD edit runs.
"""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect

from selected_local import SCRIPT, arguments, bridge, chromium, launcher, stopped
from worker_provider_followup import A, B, SIDE, button, click_post, loopback


def refuse(args, tmp, access, ca):
    work = tmp / "unused"
    cmd = [sys.executable, "-B", SCRIPT, "--api-bin", args.api_bin, "--web-dir", args.web_dir, "--work-dir", work]
    provider = ["--provider-access-file", access]
    for extra in (["--responses"], ["--responses", "--demo", *provider],
                  ["--demo", *provider], ["--demo", "--provider-ca-file", ca]):
        result = subprocess.run(cmd + extra, capture_output=True, timeout=15)
        assert result.returncode == 2 and not work.exists()
    link = tmp / "link"
    link.symlink_to(access)
    web = tmp / "web"
    web.mkdir()
    for name, contents, mode in (("short", b"a" * 31, 0o600), ("large", b"a" * 257, 0o600),
                                 ("shared", b"a" * 32, 0o644), ("web/static", b"a" * 32, 0o600),
                                 ("spaces", b"a b" * 22, 0o600)):
        (tmp / name).write_bytes(contents)
        (tmp / name).chmod(mode)
    bad = [(tmp / name, ca) for name in ("short", "large", "shared", "spaces", "link", "web/static", "web")]
    bad += [(access, tmp / name) for name in ("fixture.pem", "short", "link")]
    for secret, cert in bad:
        try:
            launcher.provider_files(web, secret, cert)
        except ValueError:
            continue
        raise AssertionError("Unsafe credential file accepted")
    assert launcher.provider_files(web, access, None) == {"provider_access_file": access}
    result = subprocess.run(cmd + ["--responses", *provider, "--provider-ca-file", tmp / "fixture.pem"],
                            capture_output=True, timeout=15)
    assert result.returncode == 1 and not work.exists()
    assert b"PRIVATE KEY" not in result.stderr and access.read_bytes() not in result.stderr
    print("CLI conflicts and unsafe access/CA files rejected before import")


def scoped_start(args, tmp, access, ca):
    work = tmp / "scoped"
    calls, urls = [], []
    popen, request = subprocess.Popen, launcher.seed.request

    def observe(command, **kwargs):
        if command[0] == str(args.api_bin):
            assert command[command.index("--bind") + 1] == "127.0.0.1:0" and "--single-worker" in command
            env = kwargs["env"]
            dynamic = {k: v for k, v in env.items() if k.startswith("MARKER_") or k == "SSL_CERT_FILE"}
            assert not {"OPENAI_API_KEY", "OPENAI_BASE_URL", "HTTPS_PROXY", "SSL_CERT_DIR"}.intersection(env)
            calls.append(dynamic)
        return popen(command, **kwargs)

    def hide_mode(url, path, body=None):
        result = request(url, path, body)
        if url not in urls:
            urls.append(url)
        if len(urls) == 2 and path.startswith("/v1/sessions/") and path.count("/") == 3:
            assert result.get("pcb_trial_available") is True
            result.pop("selected_agent_mode", None)
        return result

    # Inject synthetic ambient settings without copying any provider environment.
    ambient = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR", "XDG_CACHE_HOME") if k in os.environ}
    ambient.update(MARKER_PROVIDER_ACCESS_FILE="ignored", MARKER_SELECTED_AGENT_SESSION_ID=str(uuid4()),
                   MARKER_SELECTED_AGENT_MODE="ignored", SSL_CERT_FILE="ignored", OPENAI_API_KEY="ignored",
                   OPENAI_BASE_URL="https://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1", SSL_CERT_DIR="ignored")
    with patch.object(os, "environ", ambient), patch.object(bridge.subprocess, "Popen", side_effect=observe), \
            patch.object(launcher.seed, "request", side_effect=hide_mode):
        try:
            with launcher.local_demo(api_bin=args.api_bin, web_dir=args.web_dir, work_dir=work,
                    agent_mode="responses-v1", provider_access_file=access, provider_ca_file=ca):
                raise AssertionError("Host started without the requested capability")
        except ValueError as error:
            assert "API 能力" in str(error)
    receipt = json.loads((work / "receipt.json").read_bytes())
    assert calls == [{}, dict(MARKER_SELECTED_AGENT_MODE="responses-v1",
        MARKER_SELECTED_AGENT_SESSION_ID=receipt["session_id"], MARKER_PCB_TRIAL_PROJECT_ID=receipt["project_id"],
        MARKER_PCB_TRIAL_TRANSPORT="socketpair-v1", MARKER_PROVIDER_ACCESS_FILE=str(access), SSL_CERT_FILE=str(ca))]
    assert access.read_bytes() not in (work / "receipt.json").read_bytes()
    assert len(urls) == 2 and not (work / "trials").exists()
    for url in urls:
        stopped(url)
    print("Real trusted root import, scoped process environment and shutdown on missing capability passed")


@contextmanager
def ordinary_api(args, tmp, access, ca):
    # Independent ordinary control. Production bootstrap never receives provider settings.
    popen = subprocess.Popen

    def configured(command, **kwargs):
        assert command[0] == str(args.api_bin)
        kwargs["env"].update(MARKER_PROVIDER_ACCESS_FILE=str(access), SSL_CERT_FILE=str(ca))
        return popen(command, **kwargs)

    data = tmp / "ordinary"
    data.mkdir()
    with ExitStack() as stack:
        with patch.object(launcher.subprocess, "Popen", side_effect=configured):
            url = stack.enter_context(launcher.bootstrap(args.api_bin, args.web_dir, data))
        yield url
    stopped(url)


def ordinary_control(args, tmp, access, ca, endpoint, calls):
    token = access.read_text()
    with ordinary_api(args, tmp, access, ca) as url, chromium() as browser:
        project = launcher.seed.request(url, "/v1/projects", dict(submission_id=str(uuid4()), start=dict(kind="blank")))
        sid = project["default_session_id"]
        page = browser.new_page(base_url=url, service_workers="block", viewport=dict(width=1500, height=1000))
        page.set_default_timeout(12000)
        page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
        replies = []

        def capture(route):
            # Chromium may drop bodies the UI deliberately ignores on 403/422.
            response = route.fetch(max_redirects=0)
            replies.append(response.json())
            route.fulfill(response=response)

        page.route(url + "/v1/provider", capture)
        page.goto("/?session=" + sid)
        dialog = page.get_by_role("dialog", name="模型设置")
        base, model, key = (dialog.get_by_label(name) for name in ("API Base URL", "模型 ID", "API Key"))
        unlock = dialog.get_by_label("工作台访问口令")

        def settings(name, status=200):
            click_post(page, dialog, name, "/v1/provider", status)
            data = replies[-1]
            assert all(secret not in json.dumps(data) for secret in (token, "fixture-only", "fixture-B"))
            assert "key" not in data and "selected_only" not in data
            return data

        button(page, "模型设置").click()
        unlock.fill("wrong")
        settings("解锁", 403)
        expect(unlock).to_have_value("")
        unlock.fill(token)
        assert settings("解锁") == {"configured": False}
        base.fill("http://127.0.0.1/v1")
        model.fill("demo")
        key.fill("fixture-only")
        settings("保存设置", 422)
        expect(key).to_have_value("")
        base.fill(endpoint + A)
        key.fill("fixture-only")
        first = settings("保存设置")
        expect(key).to_have_value("")
        expect(key).to_have_attribute("placeholder", "留空保留，输入替换")
        retained = settings("保存设置")
        assert retained["version"] != first["version"]
        key.fill("fixture-only")
        base.fill(endpoint + B)
        expect(key).to_have_value("")
        settings("保存设置", 422)
        key.fill("fixture-B")
        replacement = settings("保存设置")
        expect(key).to_have_value("")
        assert replacement["base"] == endpoint + B and replacement["version"] != retained["version"]
        button(dialog, "关闭").click()
        assert not calls
        page.get_by_role("textbox", name="对话草稿", exact=True).fill(SIDE)
        message = click_post(page, page, "发送消息", "/v1/sessions/" + sid + "/messages", 201)
        headers = message.request.headers
        assert headers.get("x-workbench-access") == token and headers.get("x-provider-version") == replacement["version"]
        assert "x-selected-agent" not in headers and message.json()["source_dispatch"]["status"] == "accepted"
        assert len(calls) == 1 and calls[0][0] == B + "/responses" and calls[0][1]["text"] == SIDE
        with page.expect_response(lambda r: r.url.endswith("/v1/provider")) as read:
            button(page, "模型设置").click()
        assert read.value.status == 200 and replies[-1] == replacement
        expect(key).to_have_value("")
        assert settings("清除 Key") == {"configured": False}
        expect(button(dialog, "清除 Key")).to_be_disabled()
        button(dialog, "关闭").click()
        for data in (message.request.post_data, message.text(), page.locator("body").inner_text(),
                     page.evaluate("JSON.stringify([localStorage, sessionStorage])")):
            assert all(secret not in data for secret in (token, "fixture-only", "fixture-B"))
        page.close()
    print("Ordinary settings and Send passed, 1 loopback HTTPS request, simulated answer, no online model")


def main():
    args = arguments(__doc__)
    args.api_bin, args.web_dir = args.api_bin.resolve(strict=True), args.web_dir.resolve(strict=True)
    with TemporaryDirectory() as directory:
        tmp = Path(directory)
        access, ca = tmp / "access", tmp / "fixture.crt"
        access.write_text(uuid4().hex)
        access.chmod(0o600)
        with loopback(tmp) as (endpoint, calls, _, _):
            refuse(args, tmp, access, ca)
            scoped_start(args, tmp, access, ca)
            ordinary_control(args, tmp, access, ca, endpoint, calls)


if __name__ == "__main__":
    main()

"""Production Chromium smoke for the one-command offline launcher.

Run after the matching API and web build. Only the HTTPS decision peer is
scripted. Exercise the existing browser unlock, then create a real first part.
"""
import os
from pathlib import Path
import re
import signal
import sys
from tempfile import TemporaryDirectory
from urllib.request import install_opener

from playwright.sync_api import expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pcb_browser_journey import button
from selected_cad_browser import tab
from selected_create_browser import ALPHA, ANSWER, EMPTY, SHORT, BlankChat, download_root, ledger, root_evidence
from selected_import_browser import Case
from selected_local import chromium
from selected_pocket_offline import ROOT, seed, trial
from worker_h2c_browser import click_post


def unlock(chat):
    page, f = chat.page, chat.fixture
    expect(page.get_by_text("无需上传文件。", exact=False)).to_be_visible()
    button(page, "模型设置").click()
    dialog = page.get_by_role("dialog", name="模型设置")
    dialog.get_by_label("工作台访问口令").fill(f.token)
    response = click_post(page, dialog, "解锁", "/v1/provider")
    assert response.request.post_data_json == {"action": "read"}
    settings = response.json()
    assert settings["selected_only"] and settings["configured"] and settings["model"] == "demo"
    assert re.fullmatch(r"https://127\.0\.0\.1:\d+/a/v1", settings["base"])
    expect(dialog.get_by_label("API Base URL")).to_have_value(settings["base"])
    expect(dialog.get_by_label("模型 ID")).to_have_value("demo")
    expect(dialog.get_by_label("API Key")).to_have_value("")
    expect(dialog).to_contain_text("已配置")
    # Expected headers for the browser request observer. No credentials are injected.
    chat.grant = {"x-workbench-access": f.token, "x-provider-version": settings["version"],
                  "x-selected-agent": "responses-v1"}
    button(dialog, "关闭").click()


def send(chat, text, reply=None):
    page, f = chat.page, chat.fixture
    draft = page.get_by_role("textbox", name="对话草稿")
    draft.fill(text)
    with page.expect_response(lambda r: r.request.method == "POST" and r.url == f.c.url + chat.path,
                              timeout=65000) as result:
        button(page, "发送消息").click()
    assert result.value.status == 201
    ack = result.value.json()
    target = {"project_id": f.project}
    if reply:
        target["reply_to"] = reply
    assert chat.sent[-1] == dict(submission_id=ack["submission_id"], text=text, attachments=[],
                                 source_context=EMPTY, pocket_create=target)
    assert ack["session_id"] == f.sid and ack["text"] == text
    expect(draft).to_have_value("")
    row = page.locator(f"article.sent-message#user-message-{f.sid}-{ack['id']}")
    expect(row).to_have_count(1)
    return row, ack["source_dispatch"]


def main():
    if not __debug__:
        raise RuntimeError("Assertions required")
    install_opener(seed.LOCAL_HTTP)
    os.umask(0o077)
    api = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")) / "release/marker-api"
    with TemporaryDirectory() as temp, chromium() as browser:
        parent = Path(temp).resolve()
        with trial(api.resolve(strict=True), ROOT / "web/dist", parent, signal.SIGINT) as f:
            f.source = f.work / "producer/base"
            with tab(browser, f, conversation=BlankChat) as chat:
                settings = []
                chat.page.on("request", lambda r: settings.append(r.post_data_json["action"])
                             if r.url == f.c.url + "/v1/provider" and r.method == "POST" else None)
                unlock(chat)
                row, ask = send(chat, SHORT)
                assert ask["action"] == "ask" and ask["missing"] == ["pocket_depth_mm"]
                expect(row).to_contain_text("请补充槽深（毫米）。")
                ledger(f, messages=1, roots=0, trials=0, saved=[])
                assert not f.source.parent.exists()
                row, ready = send(chat, ANSWER, ask["request_id"])
                assert ready["action"] == "ready" and ready["selected_root"]["depth_mm"] == 4
                pins, *_ = root_evidence(f, ready, Case(ALPHA, 0))
                downloaded, trusted = download_root(chat, row, parent, pins)
                assert settings == ["read"] and len(chat.sent) == 2 and not chat.puts
                ledger(f, messages=2, roots=1, trials=0, saved=[])
                print("PASS production Web, one unlock, no settings write by UI, question then 4 mm root")
        assert not f.work.exists() and downloaded.read_bytes() == trusted.content
        print("PASS download outside the disposable workbench survived shutdown")


if __name__ == "__main__":
    main()

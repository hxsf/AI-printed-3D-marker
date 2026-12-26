"""Scoped Responses, real Send and native FreeCAD. Only the HTTPS peer is simulated.

Run with --api-bin <marker-api built with pcb-inspect> --web-dir web/dist.
The original API response to the second message is lost *after* acceptance.
"""
from copy import deepcopy
import json
from pathlib import Path
import re
import secrets
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from playwright.sync_api import expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from freecad_pcb import files
from pcb_browser_journey import button, history_item, review
from pcb_chat_http import post
from pcb_chat_journey import state
from selected_agent_browser import audit, events, read, session, verify_files
from selected_cad_browser import Conversation, tab
from selected_local import arguments, chromium
from selected_local_browser import QUESTION, open_original, pick
from selected_responses_wire import ASK, PRIVATE, Reply, loopback
from worker_h2c_browser import click_post

FIRST, NEXT, ANSWER = "想把选中的凹槽做得更深些", "希望选中的槽能再挖深一些", "2 毫米"
A, B = "/a/v1", "/b/v1"
MODE = "responses-v1"


class Peer:
    """Validate the actual minimised API projection before replying to the transport."""
    error = None

    def __init__(self):
        self.selections = []

    def __call__(self, data, schema, waiting, release):
        assert data["feature"] == "Pocket"
        assert data["driver"] == dict(driver_id="Pocket.Length", current_mm=15, range_mm=[15, 17],
                                      resolution_mm=.01, ops=["add"], frame="assembly", axis="Z", effect_sign=-1)
        selected = data["selection_id"]
        assert re.fullmatch("[a-f0-9]{64}", selected)
        if data["pending"] is None:
            assert data["text"] == (NEXT if self.selections else FIRST)
            assert selected not in self.selections
            self.selections.append(selected)
            return ASK
        assert selected == self.selections[-1] and data["text"] == ANSWER
        assert data["pending"] == ["operand_mm"]
        if self.error == "auth":
            return Reply(401, PRIVATE.encode())
        if self.error == "timeout":
            waiting.set()
            release.wait(32)
            return None
        return dict(kind="edit", op="add", selection_id=selected, driver_id="Pocket.Length",
                    operand_mm=1 if self.error == "amount" else 2)


class Scoped(Conversation):
    grant = None

    def check_headers(self, headers):
        assert self.grant and all(headers.get(name) == value for name, value in self.grant.items())

    def settings(self, endpoint, token, prefix):
        page = self.page
        dialog = page.get_by_role("dialog", name="模型设置")
        base = dialog.get_by_label("API Base URL")
        button(page, "模型设置").click()
        expect(dialog).to_contain_text("模型文件和标注坐标留在本机")
        if not self.grant:
            dialog.get_by_label("工作台访问口令").fill(token)
            check = click_post(page, dialog, "解锁", "/v1/provider").json()
            assert check["selected_only"] is True
            if not check["configured"]:
                expect(base).to_have_value("")
        else:
            expect(base).to_have_value(re.compile(r"^https://127\.0\.0\.1:"))
        if prefix == "unlock":
            assert check["configured"] and check["base"] == endpoint + B
            self.grant = {"x-workbench-access": token, "x-provider-version": check["version"],
                          "x-selected-agent": MODE}
        elif prefix:
            base.fill(endpoint + prefix)
            dialog.get_by_label("模型 ID").fill("demo")
            key = dialog.get_by_label("API Key")
            key.fill("fixture-only" if prefix == A else "fixture-B")
            saved = click_post(page, dialog, "保存设置", "/v1/provider").json()
            assert set(saved) == {"base", "model", "configured", "selected_only", "version"}
            assert saved["base"] == endpoint + prefix and saved["selected_only"] and saved["configured"]
            assert saved["model"] == "demo" and saved["version"]
            expect(key).to_have_value("")
            self.grant = {"x-workbench-access": token, "x-provider-version": saved["version"],
                          "x-selected-agent": MODE}
        else:
            cleared = click_post(page, dialog, "清除 Key", "/v1/provider").json()
            assert cleared == dict(configured=False, selected_only=True)
            expect(base).to_have_value("")
            self.grant = None
        button(dialog, "关闭").click()
        return self.grant

    def ask(self, site, text):
        picked = pick(self.page, self.fixture.base, site)
        row, result = self.send(text)
        assert self.sent[-1]["attachments"][0]["id"] == picked["id"]
        assert result["status"] == "awaiting_input" and result["missing"] == ["operand_mm"]
        assert result["decision"] == ASK and result["question"] == QUESTION and "candidate" not in result
        expect(row).to_contain_text(QUESTION)
        return result["request_id"]

    def lose_answer(self, question):
        page = self.page
        page.get_by_role("textbox", name="对话草稿").fill(ANSWER)
        self.drop = True
        button(page, "发送消息").click()
        expect(button(page, "重试上次发送")).to_be_enabled(timeout=30000)
        assert self.lost and self.sent[-1]["pcb_trial"]["reply_to"] == question
        assert self.sent[-1]["source_context"] == self.sent[0]["source_context"]
        assert not self.sent[-1]["attachments"] and self.lost["submission_id"] == self.sent[-1]["submission_id"]
        return self.lost["pcb_trial"]["request_id"]

    def recover(self, rid):
        """A retry may be settled from history, or stopped before POST on a settings change."""
        page, f = self.page, self.fixture
        before = len(self.sent)
        again, send = button(page, "重试上次发送"), button(page, "发送消息")
        blocked = page.locator(".compose-status.error-text").filter(has_text="不能用新设置重试")
        again.click()
        expect(send.or_(blocked)).to_be_visible()
        action = "blocked on version change" if blocked.is_visible() else "matched local history"
        assert len(self.sent) == before
        page.reload()
        self.grant = None
        row = page.locator(f"article.sent-message#user-message-{f.sid}-{self.lost['id']}")
        expect(row.locator(f'[data-trial-request="{rid}"]')).to_be_visible(timeout=20000)
        open_original(page, f.base)
        if again.is_visible():
            again.click()
        expect(send).to_be_visible()
        expect(page.get_by_role("textbox", name="对话草稿")).to_have_value("")
        assert len(self.sent) == before
        print("retry after switching to B:", action, "history recovered exact receipt, 0 message POSTs")
        return row


def new(body):
    return dict(body, submission_id=str(uuid4()))


def attempt_count(f):
    return sum(e["calls"] for e in events(f.log, "selected-agent ") if e["stage"] == "provider_attempt")


def inspect_count(f):
    return sum(e["calls"] for e in events(f.log, "selected-agent ") if e["stage"] == "inspect")


def replay(f, chat, original, current, calls):
    expected = chat.lost
    body = chat.sent[1]
    assert body["submission_id"] == expected["submission_id"]
    before = (attempt_count(f), inspect_count(f), len(calls))
    for grant in (original, current):
        assert post(f.c, chat.path, body, grant) == (200, expected)
    assert post(f.c, chat.path, dict(body, text="1 毫米"), original)[0] == 409
    stale = deepcopy(new(chat.sent[0]))
    stale["pcb_trial"]["manifest_sha256"] = "0" * 64
    assert post(f.c, chat.path, stale, current)[1]["error"]["code"] == "stale_selection"
    assert post(f.c, chat.path, new(chat.sent[0]), original)[1]["error"]["code"] == "provider_changed"
    generic = new(chat.sent[0])
    del generic["pcb_trial"]
    assert post(f.c, chat.path, generic, current)[0] == 403
    assert before == (attempt_count(f), inspect_count(f), len(calls))
    print("old receipt 200 with both settings, conflicting body 409, stale and generic requests refused, no work")


def failures(f, chat, peer, calls, endpoint, token, current, release):
    page = chat.page
    peer.error = "amount"
    page.get_by_role("textbox", name="对话草稿").fill(ANSWER)
    bad = click_post(page, page, "发送消息", chat.path, 422)
    expect(page.locator(".compose-status.error-text")).to_contain_text("提案未通过选区和参数校验")
    body = chat.sent[-1]
    assert body["pcb_trial"]["reply_to"] == chat.question
    assert bad.json()["error"]["code"] == "invalid_selected_decision"
    assert len(calls) == 4 and post(f.c, chat.path, body, current)[0] == 422 and len(calls) == 4
    print("in-range 1 mm proposal for 2 mm rejected, identical failed submission not retried")

    for kind in ("auth", "timeout"):
        peer.error = kind
        prior = len(calls)
        copy = new(body)
        start = monotonic()
        try:
            status, reply = post(f.c, chat.path, copy, current)
        finally:
            if kind == "timeout":
                release.set()
        code = reply["error"]["code"]
        expected = (422, "selected_provider_failed") if kind == "auth" else (409, "selected_provider_uncertain")
        assert (status, code) == expected
        assert PRIVATE not in json.dumps(reply)
        retry, again = post(f.c, chat.path, copy, current)
        assert (retry, again["error"]["code"]) == (status, code)
        assert len(calls) == prior + 1
        print(kind, status, code, "one TLS request, retry delta 0, seconds", round(monotonic() - start, 2))

    # Neither an old valid grant nor the unconfigured UI may fall back to a local parser.
    before = (len(chat.sent), len(calls), attempt_count(f))
    chat.settings(endpoint, token, None)
    button(page, "发送消息").click()
    expect(page.locator(".compose-status.error-text")).to_contain_text("未解锁或设置已清除")
    expect(page.get_by_role("textbox", name="对话草稿")).to_have_value(ANSWER)
    for headers, expected in ((current, (403, "provider_off")), ({}, (409, "selected_agent_unavailable"))):
        status, detail = post(f.c, chat.path, new(body), headers)
        assert (status, detail["error"]["code"]) == expected
        print("clear, new submission", status, detail["error"]["code"])
    assert before == (len(chat.sent), len(calls), attempt_count(f))
    assert len(f.c.request("GET", chat.path)) == 3
    assert state(f, chat.question)["status"] == "awaiting_input"


def run(f, peer, endpoint, calls, release, token):
    site = read(f.source / "snapshot/provenance.json")["pocket_floor_reference"]
    with chromium() as browser, tab(browser, f, conversation=Scoped) as chat:
        page = chat.page
        history_item(page, f.base)
        original = chat.settings(endpoint, token, A)
        question = chat.ask(site, FIRST)
        assert calls == [(A + "/responses", "first")]
        assert inspect_count(f) == attempt_count(f) == 1
        print("ask, no native edit", audit(f))
        rid = chat.lose_answer(question)
        assert calls == [(A + "/responses", "first"), (A + "/responses", "answer")]
        current = chat.settings(endpoint, token, B)
        assert current["x-provider-version"] != original["x-provider-version"]
        result = state(f, rid)
        assert result["status"] == "preview_only", result.get("reason")
        assert result["decision"]["selection_id"] == peer.selections[0]
        assert inspect_count(f) == attempt_count(f) == 2
        assert [(e["request_id"], e["outcome"]) for e in events(f.log, "selected-agent ")
                if e["stage"] == "decide"] == [(question, "ask"), (rid, "edit")]
        print("two turns", calls, audit(f, rid))
        meta = verify_files(f, result)
        print("geometry index", next(a["sha256"] for a in meta["artifacts"] if a["name"] == "geometry-index.json"))
        baseline = files(f.output)
        row = chat.recover(rid)
        replay(f, chat, original, current, calls)
        assert len(calls) == 2 and state(f, rid) == result and files(f.output) == baseline
        shown = review(page, f, row, rid, 17, meta=meta)
        print("review", json.dumps(shown))
        assert chat.settings(endpoint, token, "unlock") == current
        assert len(calls) == 2
        chat.question = chat.ask(site, NEXT)
        assert calls[2:] == [(B + "/responses", "first")]
        assert chat.question != question and chat.sent[-1]["submission_id"] != chat.sent[0]["submission_id"]
        failures(f, chat, peer, calls, endpoint, token, current, release)
        assert calls[3:] == [(B + "/responses", "answer")] * 3
        assert state(f, rid) == result and files(f.output) == baseline
        assert len(list(f.output.glob("*/candidate"))) == 1
        logs = events(f.log, "selected-agent ")
        assert all(e["mode"] == MODE for e in logs)
        assert attempt_count(f) == inspect_count(f) == len(calls)
        with sqlite3.connect(f"file:{f.c.data_dir}/state.sqlite3?mode=ro", uri=True) as db:
            rows = db.execute("SELECT request_id, outcome, generation_sha256 FROM selected_provider_calls "
                              "WHERE session_id=? ORDER BY rowid", (f.sid,)).fetchall()
            assert [r[1] for r in rows] == ["committed"] * 3 + ["invalid", "authentication", "timeout"]
            assert [r[0] for r in rows[:3]] == [question, rid, chat.question]
            assert rows[0][2] == rows[1][2] != rows[2][2] and len({r[2] for r in rows[2:]}) == 1
            assert db.execute("SELECT count(*) FROM pcb_trial_confirmations").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM pcb_trial_artifacts").fetchone() == (4,)
            print("durable outcomes", [r[1] for r in rows])
        print("actual calls", calls, "API inspections", inspect_count(f), "native", audit(f, rid))
        storage = page.evaluate("JSON.stringify([localStorage, sessionStorage])")
        for secret in (token, "fixture-only", "fixture-B", PRIVATE):
            assert secret not in storage and secret not in f.log.read_text()
            assert secret not in json.dumps(chat.sent)
            assert all(secret.encode() not in p.read_bytes() for p in f.c.data_dir.glob("state.sqlite3*"))
        print("No access secrets in local/session storage, trial payloads, API log or SQLite")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    args = arguments(__doc__)
    peer = Peer()
    with TemporaryDirectory() as tmp, loopback(Path(tmp), peer) as (endpoint, calls, _, release):
        access = Path(tmp) / "temporary-access"
        access.write_text(secrets.token_hex(24))
        access.chmod(0o600)
        with session(args, Path(tmp), provider_files=(access, Path(tmp) / "fixture.crt")) as fixture:
            run(fixture, peer, endpoint, calls, release, access.read_text())

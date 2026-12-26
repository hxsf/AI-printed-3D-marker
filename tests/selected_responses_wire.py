"""Real loopback TLS with simulated Responses. Run python3 -B tests/selected_responses_wire.py."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from typing import NamedTuple
import unittest


TRANSPORT = Path(__file__).resolve().parents[1] / "src/responses.py"
PATH = "/usr/local/bin:/usr/bin:/bin"
RULES = "只为当前选区提议一次增量，缺数值只问缺项，禁止猜测、代码与改换目标。"
ASK = {"kind": "ask", "missing": ["operand_mm"]}
UNSUPPORTED = {"kind": "reject", "reason": "unsupported_request"}
OUTSIDE = {"kind": "reject", "reason": "outside_driver_range"}
PRIVATE = "synthetic-private-diagnostic"
CREATE_FIELDS = ("stock_length_mm", "stock_width_mm", "stock_thickness_mm",
                 "pocket_length_mm", "pocket_width_mm", "pocket_depth_mm")


class Reply(NamedTuple):
    """For controlled HTTP/protocol failures. A plain callback result is the inner decision."""
    status: int
    body: bytes
    location: str | None = None


def message(text):
    return dict(type="message", role="assistant", status="completed", content=[dict(type="output_text", text=text)])


def response(*output, **extra):
    return Reply(200, json.dumps({"status": "completed", "output": output, **extra}).encode())


def properties(node):
    assert node["type"] == "object" and node["additionalProperties"] is False
    assert sorted(node["properties"]) == sorted(node["required"])
    return node["properties"]


def check_schema(data, schema):
    root = properties(schema)
    assert set(root) == {"decision"}
    branches = root["decision"]["anyOf"]
    assert len(branches) == 2
    proposals = {}
    for branch in branches:
        fields = properties(branch)
        kind, = fields["kind"]["enum"]
        assert fields["kind"]["type"] == "string"
        proposals[kind] = fields
    reasons = {"unsupported_request"}
    if data["pending"] is None:
        assert set(proposals) == {"ask", "reject"} and set(proposals["ask"]) == {"kind", "missing"}
        missing = proposals["ask"]["missing"]
        assert missing["type"] == "array" and missing["minItems"] == missing["maxItems"] == 1
        assert missing["items"] == {"type": "string", "enum": ["operand_mm"]}
    else:
        assert data["pending"] == ["operand_mm"] and set(proposals) == {"edit", "reject"}
        edit = proposals["edit"]
        assert set(edit) == {"kind", "selection_id", "driver_id", "op", "operand_mm"}
        for key, value in (("selection_id", data["selection_id"]), ("driver_id", data["driver"]["driver_id"]),
                           ("op", "add")):
            assert edit[key] == dict(type="string", enum=[value])
        assert edit["operand_mm"]["type"] == "number"
        reasons.add("outside_driver_range")
    assert set(proposals["reject"]) == {"kind", "reason"}
    assert proposals["reject"]["reason"]["type"] == "string"
    assert set(proposals["reject"]["reason"]["enum"]) == reasons


def check_create_schema(data, schema):
    assert set(data) == {"schema", "text", "known_mm", "pending"} and data["schema"] == "rect-pocket-create-input/v1"
    assert type(data["known_mm"]) is dict and type(data["pending"]) is list
    assert 0 < len(data["text"].encode()) <= 512
    if data["known_mm"] or data["pending"]:
        assert data["pending"] and sorted([*data["known_mm"], *data["pending"]]) == sorted(CREATE_FIELDS)
    root = properties(schema)
    assert set(root) == {"decision"}
    choices = {}
    for branch in root["decision"]["anyOf"]:
        fields = properties(branch)
        kind, = fields["kind"]["enum"]
        assert kind not in choices and fields["kind"]["type"] == "string"
        choices[kind] = fields
    assert set(choices) == {"ask", "create", "reject"}
    assert set(choices["ask"]) == {"kind", "missing"}
    assert choices["ask"]["missing"] == dict(type="array", items=dict(type="string", enum=list(CREATE_FIELDS)),
                                              minItems=1, maxItems=6)
    assert set(choices["create"]) == {"kind", "dimensions"}
    assert properties(choices["create"]["dimensions"]) == {k: {"type": "number"} for k in CREATE_FIELDS}
    assert set(choices["reject"]) == {"kind", "reason"}
    assert choices["reject"]["reason"] == dict(type="string", enum=["unsupported_request"])


@contextmanager
def loopback(tmp, decide, *, expected_instructions=None, audit_selected=None, audit_create=None):
    """Yield the origin (append /a/v1), redacted calls and two synchronization events.

    After separate creation and selected schema checks, each optional observer
    sees synthetic input, schema, instructions and HTTP body bytes, never headers.
    The "answer" phase identifies the edit schema, including direct commands.
    Do not retain text, selection tokens, credentials or response bodies.
    """
    calls, waiting, release, failures = [], Event(), Event(), []

    class Responses(BaseHTTPRequestHandler):
        def do_GET(self):
            failures.append("Unexpected redirect follow-up")
            self.send_error(405)

        def do_POST(self):
            try:
                result = self.proposal()
            except Exception:
                failures.append("Loopback protocol assertion or callback failed")
                result = Reply(500, b"")
            if result is None:  # Intentional disconnect after a timeout.
                return
            try:
                self.send_response(result.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(result.body)))
                if result.location:
                    self.send_header("Location", result.location)
                self.end_headers()
                self.wfile.write(result.body)
            except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
                pass

        def proposal(self):
            assert self.path.endswith("/responses") and self.headers["Content-Type"] == "application/json"
            key = "fixture-B" if self.path == "/b/v1/responses" else "fixture-only"
            assert self.headers.get_all("Authorization") == ["Bearer " + key]
            assert not any(h in self.headers for h in ("x-workbench-access", "x-provider-version", "x-selected-agent"))
            length = int(self.headers["Content-Length"])
            raw = self.rfile.read(length)
            body_bytes = len(raw)
            assert body_bytes == length
            body = json.loads(raw)
            del raw
            assert set(body) == {"model", "store", "max_output_tokens", "instructions", "input", "text"}
            assert body["model"] == "demo" and body["store"] is False and body["max_output_tokens"] == 1024
            assert isinstance(body["instructions"], str) and body["instructions"]
            if expected_instructions is not None:
                assert body["instructions"] == expected_instructions
            assert set(body["text"]) == {"format"}
            fmt = body["text"]["format"]
            assert set(fmt) == {"type", "name", "strict", "schema"}
            assert fmt["type"] == "json_schema" and fmt["strict"] is True
            data = json.loads(body["input"])
            if fmt["name"] == "rect_pocket_create_v1":
                check_create_schema(data, fmt["schema"])
                assert body["instructions"] != "rect-pocket-create-v1"
                phase = "create-answer" if data["pending"] else "create"
                if audit_create is not None:
                    audit_create(data, fmt["schema"], body["instructions"], body_bytes)
            elif fmt["name"] == "selected_cad_v1":
                assert set(data) == {"schema", "text", "selection_id", "feature", "driver", "required", "pending"}
                assert data["schema"] == "selected-cad-input/v1" and data["required"] == ["operand_mm"]
                assert set(data["driver"]) == {"driver_id", "current_mm", "range_mm", "resolution_mm",
                                               "ops", "frame", "axis", "effect_sign"}
                check_schema(data, fmt["schema"])
                phase = "first" if data["pending"] is None else "answer"
                if audit_selected is not None:
                    audit_selected(data, fmt["schema"], body["instructions"], body_bytes)
            else:
                assert fmt["name"] == "washer" and set(data) == {"text", "clarification"}
                phase = "washer"
            calls.append((self.path, phase))
            action = decide(data, fmt["schema"], waiting, release)
            if action is None or isinstance(action, Reply):
                return action
            return response(message(json.dumps({"decision": action})))

        def log_message(self, *_):
            pass

    tmp = Path(tmp)
    cert = tmp / "fixture.crt"
    if cert.exists() or cert.is_symlink():
        raise ValueError("Provide a fresh TLS fixture directory")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with TemporaryDirectory(dir=tmp) as private:
        key = Path(private, "key.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", key, "-out", cert], env={"PATH": PATH, "HOME": private},
                       check=True, capture_output=True, timeout=15)
        tls.load_cert_chain(cert, key)
    with ThreadingHTTPServer(("127.0.0.1", 0), Responses) as server:
        server.daemon_threads = False
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:
            yield f"https://127.0.0.1:{server.server_port}", calls, waiting, release
        finally:
            release.set()
            server.shutdown()
            thread.join()
    if failures:
        raise AssertionError(failures[0])


def selected(endpoint, *, answer=False, second=False):
    feature, driver, current, maximum, sign = (("left", "Left.Height", 10, 11, 1) if second
                                               else ("Pocket", "Pocket.Length", 15, 17, -1))
    text = "想把选中的凹槽做得更深些" if not second else "抬高这个柱顶"
    data = dict(schema="selected-cad-input/v1", text=("1 毫米" if second else "2 毫米") if answer else text,
                pending=["operand_mm"] if answer else None, required=["operand_mm"],
                selection_id=("d" if second else "c") * 64, feature=feature,
                driver=dict(driver_id=driver, current_mm=current, range_mm=[current, maximum],
                            resolution_mm=0.01, ops=["add"], frame="assembly", axis="Z", effect_sign=sign))
    return dict(base=endpoint + "/a/v1", key="fixture-only", model="demo",
                selected_cad=dict(instructions=RULES, input=data))


class WireCase(unittest.TestCase):
    """Run the production transport in an isolated process against the TLS fixture."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def invoke(self, config, code, *, expected="", trust=True, **env):
        # Mirror provider::decide. No inherited credentials, user settings,
        # PYTHONPATH, proxy or trust overrides. A single invocation per case.
        env["PATH"] = PATH
        if trust:
            env["SSL_CERT_FILE"] = str(self.tmp / "fixture.crt")
        proc = subprocess.run(["python3", "-I", "-c", TRANSPORT.read_text()], cwd=self.tmp,
                              input=json.dumps(config).encode(), env=env, timeout=25, capture_output=True)
        self.assertEqual(proc.returncode, code)
        self.assertTrue(proc.stdout == expected.encode(), "Unexpected private transport output")
        self.assertFalse(proc.stderr, "Transport emitted diagnostics")


class SelectedWire(WireCase):
    def test_strict_turns_and_driver_binding(self):
        def decide(data, schema, waiting, release):
            assert data == config["selected_cad"]["input"]
            return action

        with loopback(self.tmp, decide, expected_instructions=RULES) as (endpoint, calls, _, _):
            for second in (False, True):
                for answer in (False, True):
                    config = selected(endpoint, second=second, answer=answer)
                    data = config["selected_cad"]["input"]
                    action = ASK
                    if answer:
                        action = dict(kind="edit", selection_id=data["selection_id"],
                                      driver_id=data["driver"]["driver_id"], op="add", operand_mm=1 if second else 2)
                    self.invoke(config, 0, expected=json.dumps({"decision": action}))
            self.assertEqual(calls, [("/a/v1/responses", "first"), ("/a/v1/responses", "answer")] * 2)
            for answer, action in ((False, UNSUPPORTED), (True, OUTSIDE), (True, UNSUPPORTED)):
                config = selected(endpoint, answer=answer)
                config["selected_cad"]["input"]["text"] = "3 mm" if action == OUTSIDE else "取消"
                self.invoke(config, 0, expected=json.dumps({"decision": action}))
            self.assertEqual(len(calls), 7)

    def test_raw_output_and_size_boundaries(self):
        # The API must see and reject duplicate keys / extra precision itself.
        raw = ' {"decision":{"kind":"edit","operand_mm":2.000,"operand_mm":2.00}}\n'
        reply = response(dict(type="reasoning", summary=[PRIVATE]), message(raw))
        with loopback(self.tmp, lambda *_: reply) as (endpoint, calls, _, _):
            config = selected(endpoint, answer=True)
            reply = Reply(200, reply.body.ljust(262144))
            self.invoke(config, 0, expected=raw)
            reply = Reply(200, reply.body + b" ")
            self.invoke(config, 4)
            reply = response(message("x" * 4097))
            self.invoke(config, 4)
            self.assertEqual(len(calls), 3)

    def test_invalid_private_input_never_connects(self):
        with loopback(self.tmp, lambda *_: ASK) as (endpoint, calls, _, _):
            config = selected(endpoint)
            request = config["selected_cad"]
            data = request["input"]
            for extra in ({"input": {}}, {"absolute_parameter": "other"}, {"other": 1}, {"model": {}},
                          {"selected_cad": dict(request, path=PRIVATE)}):
                self.invoke(dict(config, **extra), 4)
            wrong_route = {k: v for k, v in config.items() if k != "selected_cad"}
            self.invoke(dict(wrong_route, input=data), 4)
            observation = dict(data, schema="selected-cad-observation/v1", reference={}, anchor_mm=[0, 0, -15])
            self.invoke(dict(wrong_route, input=observation), 4)
            for extra in ({"anchor_mm": [0, 0, -15]}, {"reference": {}}, {"text": "深" * 171},
                          {"pending": ["other"]}, {"required": []}, {"selection_id": "not-bound"},
                          {"schema": "selected-cad-observation/v1"}, {"feature": "../file"}):
                self.invoke(dict(config, selected_cad=dict(request, input=dict(data, **extra))), 4)
            for extra in ({"ops": ["set"]}, {"current_mm": True}, {"range_mm": [17, 15]},
                          {"effect_sign": 0}, {"dependents": []}, {"driver_id": "x()"}):
                bad = dict(data, driver=dict(data["driver"], **extra))
                self.invoke(dict(config, selected_cad=dict(request, input=bad)), 4)
            self.invoke(dict(config, base=endpoint.replace("https:", "http:")), 3)
            self.assertFalse(calls)
            data["text"] = "深" * 170 + "ab"  # 512 UTF-8 bytes exactly
            self.invoke(config, 0, expected=json.dumps(dict(decision=ASK)))
            self.assertEqual(len(calls), 1)

    def test_tls_proxy_and_redirect_guards(self):
        with loopback(self.tmp, lambda *_: result) as (endpoint, calls, _, _):
            config = selected(endpoint)
            result = ASK
            self.invoke(config, 1, trust=False)
            self.assertFalse(calls)
            with socket.socket() as proxy:
                proxy.bind(("127.0.0.1", 0))
                proxy.listen()
                url = f"http://127.0.0.1:{proxy.getsockname()[1]}"
                self.invoke(config, 0, expected=json.dumps(dict(decision=ASK)), https_proxy=url, HTTPS_PROXY=url)
                proxy.setblocking(False)
                with self.assertRaises(BlockingIOError):
                    proxy.accept()
            result = Reply(307, PRIVATE.encode(), endpoint + "/redirect/responses")
            self.invoke(config, 3)
            self.assertEqual(calls, [("/a/v1/responses", "first")] * 2)

    def test_private_failures(self):
        item = message(json.dumps(dict(decision=ASK)))
        tool = dict(type="function_call", name="edit", arguments=PRIVATE)
        refusal = dict(item, content=[dict(type="refusal", refusal=PRIVATE)])
        with loopback(self.tmp, lambda *_: result) as (endpoint, calls, _, _):
            for result, code in (
                    (Reply(401, PRIVATE.encode()), 5), (Reply(403, PRIVATE.encode()), 5),
                    (Reply(503, PRIVATE.encode()), 3), (Reply(200, PRIVATE.encode()), 4),
                    (response(refusal), 8),
                    (response(item, status="incomplete", incomplete_details={"reason": "max_output_tokens"}), 6),
                    (response(item, status="incomplete", incomplete_details={"reason": PRIVATE}), 7),
                    (response(item, error={"message": PRIVATE}), 4), (response(tool), 4),
                    (response(item, tool), 4), (response(item, item), 4), (response(), 4),
                    (response(dict(item, status="in_progress")), 4), (response(dict(item, role="user")), 4),
                    (response(dict(item, content=item["content"] * 2)), 4),
                    (Reply(200, b'{"unexpected":NaN,' + response(item).body[1:]), 4),
                    (Reply(200, b'{"status":"failed",' + response(item).body[1:]), 4)):
                before = len(calls)
                self.invoke(selected(endpoint), code)
                self.assertEqual(len(calls), before + 1)

    def test_one_real_read_timeout(self):
        def pause(data, schema, waiting, release):
            waiting.set()
            release.wait(27)
            return None

        with loopback(self.tmp, pause) as (endpoint, calls, waiting, release):
            started = monotonic()
            self.invoke(selected(endpoint), 2)
            elapsed = monotonic() - started
            release.set()
            self.assertTrue(waiting.is_set())
            self.assertTrue(19 <= elapsed < 25)
            self.assertEqual(calls, [("/a/v1/responses", "first")])

    def test_washer_schema_control(self):
        def decide(data, schema, waiting, release):
            choices = properties(schema)["decision"]["anyOf"]
            assert choices[-1]["enum"] == ["no_action"]
            assert "create" in properties(choices[0])
            return "no_action"

        def not_selected(*_):
            self.fail("The washer must not reach the selected observer")

        with loopback(self.tmp, decide, audit_selected=not_selected) as (endpoint, calls, _, _):
            config = dict(base=endpoint + "/gateway/a/v1", model="demo", key="fixture-only",
                          input=dict(text="hello", clarification=None))
            self.invoke(config, 0, expected=json.dumps(dict(decision="no_action")))
            self.assertEqual(calls, [("/gateway/a/v1/responses", "washer")])


def settings_control(binaries):
    """Optional HTTP-only washer control using an existing marker-api build."""
    from project_sessions_http import submit
    from worker_provider_recovery import api, message

    def decide(data, schema, waiting, release):
        assert data == dict(text="做一块方垫片", clarification=None)
        return dict(ask=dict(need="initial_project_dimensions"))

    with TemporaryDirectory() as directory:
        tmp = Path(directory)
        # Only the existing settings and message endpoints are under test.
        web = tmp / "web"
        (web / "assets").mkdir(parents=True)
        (web / "index.html").write_text("<!doctype html>")
        with loopback(tmp, decide) as (endpoint, calls, _, _):
            with api(binaries, web, tmp, endpoint + "/a/v1") as (_, get, _):
                settings = get("/v1/provider", dict(action="read"))
                assert set(settings) == {"configured", "version", "base", "model"}
                assert settings["base"] == endpoint + "/a/v1" and settings["model"] == "demo"
                project = get("/v1/projects", submit(start=dict(kind="blank")), 201)
                path = "/v1/sessions/" + project["default_session_id"] + "/messages"
                body = message("做一块方垫片")
                receipt = get(path, body, 201)
                attempt = receipt["source_dispatch"]["attempt_id"]
                assert get("/v1/attempts/" + attempt)["state"] == "awaiting_input"
                assert get(path, body, 200) == receipt
                assert calls == [("/a/v1/responses", "washer")]
                assert get("/v1/provider", dict(action="clear")) == {"configured": False}
    print("PASS settings and ordinary washer Send, simulated HTTPS replies, 201 then 200, one POST")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--settings-control":
        settings_control(Path(sys.argv[2]).resolve(strict=True))
    else:
        unittest.main(verbosity=2)

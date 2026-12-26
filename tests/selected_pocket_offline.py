"""Exercise the disposable CLI, actual API, TLS simulator and native CAD. No browser."""
import argparse
from contextlib import contextmanager
from errno import ECONNREFUSED
import importlib.util
import json
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit
from urllib.request import install_opener
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/run-pocket-offline.py"
sys.path.insert(0, str(ROOT))
from http_contract import HttpContract
from selected_agent_http import annotation, counts, message, post, seed, state
import selected_create_api as create
import selected_native_api as native
from selected_responses_wire import ASK, selected


def closed(ports):
    assert len(set(ports)) == 2
    for port in ports:
        with socket.socket() as check:
            check.settimeout(2)
            assert check.connect_ex(("127.0.0.1", port)) == ECONNREFUSED


def fault(api, web, parent):
    # Inject one failure after BOTH listeners start, before publishing any entrance.
    spec = importlib.util.spec_from_file_location("offline", SCRIPT)
    offline = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(offline)
    ports = []

    def fail(url, endpoint, token):
        for address in (url, endpoint):
            ports.append(urlsplit(address).port)
            with socket.create_connection(("127.0.0.1", ports[-1]), timeout=2):
                pass
        raise ConnectionAbortedError

    with tempfile.TemporaryDirectory() as linked:
        # Even trusted CI output may use a symlink for the mounted asset tree.
        (Path(linked) / "assets").symlink_to(parent, target_is_directory=True)
        with (patch.object(tempfile, "tempdir", str(parent)), patch.object(offline, "loopback") as tls,
              TestCase().assertRaises(ValueError)):
            offline.run(api, Path(linked), Event())
        tls.assert_not_called()
    with (patch.dict(os.environ), patch.object(tempfile, "tempdir", str(parent)),
          patch.object(offline, "configure", fail), TestCase().assertRaises(ConnectionAbortedError)):
        offline.run(api, web, Event())
    closed(ports)
    print("PASS setup failure closed both listeners", flush=True)


def ready(proc):
    output = b""
    until = monotonic() + 110
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while True:
            assert selector.select(max(0, until-monotonic())), "Launcher readiness timeout"
            chunk = os.read(proc.stdout.fileno(), 8192)
            assert chunk and len(output) < 65536, "Launcher failed before announcing a session"
            output += chunk
            found = re.search(rb"(?m)^(http://127\.0\.0\.1:[0-9]+)/\?session=([0-9a-f-]+)\n", output)
            if found:
                return output, found[1].decode(), str(UUID(found[2].decode()))


@contextmanager
def trial(api, web, parent, sig):
    env = dict(PATH=os.environ["PATH"], HOME=str(parent), TMPDIR=str(parent), LANG="C.UTF-8",
               XDG_CACHE_HOME=str(parent), HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1")
    before = set(parent.glob("marker-pocket-*"))
    command = [sys.executable, "-B", str(SCRIPT)]
    if api != ROOT / "target/release/marker-api":
        command += ["--api-bin", str(api)]
    if web != ROOT / "web/dist":
        command += ["--web-dir", str(web)]
    with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, start_new_session=True) as proc:
        try:
            output, url, sid = ready(proc)
            directory, = set(parent.glob("marker-pocket-*")) - before
            access = directory / "access"
            assert directory.stat().st_mode & 0o777 == 0o700 and access.stat().st_mode & 0o777 == 0o600
            assert ("口令文件 " + str(access) + "\n").encode() in output
            token = access.read_text()
            assert len(token) >= 32
            work = directory / "session"
            receipt = json.loads((work / "receipt.json").read_bytes())
            assert receipt["session_id"] == sid and receipt["workbench_path"] == "/?session=" + sid
            assert receipt["schema"] == "selected-cad-empty/v1" and receipt["create_kind"] == "rect-pocket-create-v1"
            c = HttpContract("runTest")
            c.url, c.data_dir, c.request_timeout = url, work / "data", 60
            assert c.request("GET", receipt["workbench_path"], raw=True) == (web / "index.html").read_bytes()
            f = SimpleNamespace(c=c, sid=sid, project=receipt["project_id"], path="/v1/sessions/" + sid,
                                work=work, token=token, history=[])
            common = {"Origin": url, "Sec-Fetch-Site": "same-origin"}
            read = dict(action="read")
            assert post(c, "/v1/provider", read, common)[0] == 403
            auth = {**common, "X-Workbench-Access": token}
            code, settings = post(c, "/v1/provider", read, auth)
            assert code == 200 and set(settings) == {"configured", "selected_only", "base", "model", "version"}
            assert settings["configured"] and settings["selected_only"] and settings["model"] == "demo"
            base = settings["base"]
            assert re.fullmatch(r"https://127\.0\.0\.1:[0-9]+/a/v1", base)
            ports = [urlsplit(address).port for address in (url, base)]
            f.headers = {**auth, "X-Provider-Version": settings["version"], "X-Selected-Agent": "responses-v1"}
            assert c.request("GET", f.path + "/messages") == c.request("GET", f.path + "/previews") == []
            assert c.request("GET", f.path)["selected_create_available"] and not any(counts(c).values())
            yield f
            secrets = (token.encode(), selected(base.removesuffix("/a/v1"))["key"].encode())
            for path in work.rglob("*"):
                if path.is_file():
                    data = path.read_bytes()
                    assert not any(v in data for v in secrets), "Secret persisted in workbench data"
        finally:
            if proc.poll() is None:
                if sig == signal.SIGINT:
                    os.killpg(proc.pid, sig)  # Ctrl+C reaches the foreground process group.
                else:
                    proc.terminate()
            try:
                tail, _ = proc.communicate(timeout=85)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                raise
        assert proc.returncode == 0 and set(parent.glob("marker-pocket-*")) == before
        assert not any(v in output + tail for v in secrets), "Secret in launcher output"
        closed(ports)
        print("PASS", sig.name, "removed only this run and closed both listeners", flush=True)


def send(f, body):
    code, record = create.post(f, body)
    assert code == 201, code
    assert create.post(f, body) == (200, record)
    return state(f, record["pcb_trial"]["request_id"])


def retain(f, result, before, after, parent):
    assert result["status"] == "preview_only" and result["confirmation_required"]
    item = result["candidate"]
    assert item["parent"]["manifest_sha256"] == parent
    assert (item["before_mm"], item["after_mm"], -item["floor_z_mm"]) == (before, after, after)
    assert abs(item["removed_mm3"] - 468*(after-before)) < 1e-4
    rid = str(UUID(result["request_id"]))
    snapshot = f.work / "trials" / rid / "candidate/snapshot"
    content = (snapshot / "model.FCStd").read_bytes()
    pin = native.digest(content)
    assert pin == item["native_file"]["sha256"]
    assert item["manifest_sha256"] == native.digest((snapshot / "manifest.json").read_bytes())
    path = f.path + "/pcb-trials/" + rid
    identity = dict(project_id=f.project, manifest_sha256=item["manifest_sha256"], candidate_id=item["candidate_id"])
    _, receipt = native.request(f, path + "/confirm", dict(**identity, submission_id=str(uuid4())), [201])
    assert receipt["status"] == "confirmed" and not receipt["write_supported"]
    download = dict(**identity, confirmation_id=receipt["confirmation_id"], native_sha256=pin)
    child = SimpleNamespace(rid=rid, content=content)
    data = native.request(f, path + "/native-download", download, [200], child=child)
    create.reopen(create.ALPHA, data, pin, after)
    return dict(kind="candidate", request_id=rid, candidate_id=item["candidate_id"],
                manifest_sha256=item["manifest_sha256"])


def journey(f):
    first = create.message(f, create.OPEN)
    assert post(f.c, f.path + "/messages", first, {"X-Selected-Agent": "responses-v1"})[0] == 403
    code, record = create.post(f, first)
    assert code == 201, code
    rid = create.receipt(f, first, record)
    assert record["source_dispatch"] == dict(status="pocket_create", action="ask", request_id=rid,
        project_id=f.project, reply_to=None, missing=["pocket_depth_mm"], question="请补充槽深（毫米）。")
    assert not any(counts(f.c).values()) and not (f.work / "producer").exists()
    assert f.c.request("GET", f.path)["input_revision"] == 0
    print("PASS blank Send asks only for depth, replay 200, zero attempts or previews", flush=True)
    reply = create.message(f, "4 毫米", reply=rid)
    code, record = create.post(f, reply)
    assert code == 201, code
    create.receipt(f, reply, record)
    root = record["source_dispatch"]["selected_root"]
    assert root["depth_mm"] == 4 and abs(root["floor_area_mm2"] - 468) < 1e-4
    f.base, = f.c.request("GET", f.path + "/previews")
    snap = f.work / "producer/base/snapshot"
    proof = json.loads((snap / "provenance.json").read_bytes())
    path = "/v1/previews/" + f.base["id"] + "/artifacts/model.FCStd"
    source = f.c.request("GET", path, raw=True)
    assert source == (snap / "model.FCStd").read_bytes()
    create.reopen(create.ALPHA, source, proof["root_fcstd_sha256"], 4)
    pick = annotation(f, proof["pocket_floor_reference"], [42, 27, -4])
    ask = send(f, message(f, "想把选中的凹槽做得更深些", pick))
    assert ask["status"] == "awaiting_input" and ask["decision"] == ASK and "candidate" not in ask
    result = send(f, message(f, "1.5 毫米", reply=ask["request_id"]))
    origin = retain(f, result, 4, 5.5, root["manifest_sha256"])
    follow = message(f, "再深0.5mm")
    follow["pcb_trial"]["origin"] = origin
    child = send(f, follow)
    assert child["origin"] == origin and child["reply_to"] is None
    retain(f, child, 5.5, 6, origin["manifest_sha256"])
    assert f.c.request("GET", path, raw=True) == source
    assert f.c.request("GET", f.path + "/previews") == [f.base]
    assert counts(f.c) == dict(attempts=1, previews=1, remote_worker_jobs=0, model_approvals=0,
                               slice_jobs=0, print_queue=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
    parser.add_argument("--api-bin", type=Path, default=target / "release/marker-api")
    pages = parser.add_mutually_exclusive_group()
    pages.add_argument("--web-dir", type=Path)
    pages.add_argument("--api-only", action="store_true", help="Use a static placeholder instead of a Web build")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Assertions are required")
    install_opener(seed.LOCAL_HTTP)
    os.umask(0o077)
    api = args.api_bin.resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        parent = Path(tmp).resolve()
        web = (args.web_dir or ROOT / "web/dist").resolve()
        if args.api_only:
            web = parent / "static"
            (web / "assets").mkdir(parents=True)
            (web / "index.html").write_text("<!doctype html><title>API-only fixture</title>")
            print("Using a static fixture for API checks, no production UI", flush=True)
        sentinel = parent / "marker-pocket-keep"
        sentinel.write_bytes(os.urandom(32))
        initial = {p: p.read_bytes() for p in parent.rglob("*") if p.is_file()}
        with trial(api, web, parent, signal.SIGINT) as f:
            journey(f)
            with trial(api, web, parent, signal.SIGTERM) as second:
                assert f.sid != second.sid and f.project != second.project and f.token != second.token
                assert post(second.c, "/v1/provider", dict(action="read"), {"X-Workbench-Access": f.token})[0] == 403
                assert create.post(second, create.message(second, create.FULL))[0] == 422
                assert not second.c.request("GET", second.path + "/messages") and not any(counts(second.c).values())
            fault(api, web, parent)
            assert f.c.request("GET", f.path + "/previews") == [f.base]
            print("PASS simultaneous sessions isolated, unsupported script rejected", flush=True)
        assert list(parent.glob("marker-pocket-*")) == [sentinel]
        assert {p: p.read_bytes() for p in parent.rglob("*") if p.is_file()} == initial


if __name__ == "__main__":
    main()

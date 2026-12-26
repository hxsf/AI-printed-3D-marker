"""Real loopback import, retained R1 host, ordinary Send, drop/retry and teardown.

The opt-in CLI never selects R1. Inject it here to exercise the launch lifecycle
on the parent before the PartDesign producer and replay-v1 host are integrated.
"""
import argparse
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/run-selected-cad.py"
spec = importlib.util.spec_from_file_location("selected_launcher", SCRIPT)
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)
from cad_samples.freecad_pcb import archive, bridge
from cad_samples.selected_drivers import R1Tools
from selected_cad_browser import tab


def arguments(description, *, appendix=False):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--api-bin", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    if appendix:
        parser.add_argument("--root-dir", type=Path, required=True, help="Private handoff appendix directory with base/")
    return parser.parse_args()


@contextmanager
def chromium():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which("chromium"),
            args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
                  "--no-proxy-server", "--disable-background-networking", "--disable-sync"])
        try:
            print("Chromium", browser.version)
            yield browser
        finally:
            browser.close()


def client(url):
    def request(method, path, *, raw=False, media_type=None):
        assert method == "GET" and path.startswith("/v1/")
        if raw:
            with launcher.seed.LOCAL_HTTP.open(url + path, timeout=30) as reply:
                assert reply.headers.get_content_type() == media_type
                return reply.read()
        return launcher.seed.request(url, path)
    return SimpleNamespace(url=url, request=request)


def stopped(url):
    with socket.socket() as probe:
        probe.settimeout(2)
        assert probe.connect_ex(("127.0.0.1", urlsplit(url).port)) != 0, "API still listening"


def verify(args, work):
    opts = dict(api_bin=args.api_bin, web_dir=args.web_dir, work_dir=work)
    cmd = [sys.executable, "-B", str(SCRIPT), "--api-bin", str(args.api_bin), "--web-dir", str(args.web_dir),
           "--work-dir", str(work)]
    for extra in ([], ["--d"], ["--demo", "--model", "upload.FCStd"]):
        refused = subprocess.run(cmd + extra, capture_output=True, timeout=10)
        assert refused.returncode == 2 and not work.exists()
    shared = work.parent / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    link = work.parent / "link"
    link.symlink_to(work, target_is_directory=True)
    web = work.parent / "static"
    web.mkdir()
    for bad in (shared, link, web / "private-work"):
        try:
            launcher.fresh(bad, web)
        except ValueError:
            assert not (bad / "data").exists()
        else:
            raise AssertionError("unsafe work directory")
    fake = work.parent / "untrusted.FCStd"
    fake.write_bytes(b"x" * 51794)
    with patch.object(launcher, "EXAMPLE", fake):
        try:
            launcher.partdesign(work)
        except ValueError as error:
            assert "摘要" in str(error) and not work.exists()
        else:
            raise AssertionError("untrusted producer started")

    # Spy at actual entry points. The adapter only consumes the new keyword.
    hosted = {}
    posts = []
    http = launcher.seed.request

    def observe(url, path, body=None):
        if body is not None:
            posts.append((url, path))
            if path == "/v1/projects":
                assert body["start"] == {"kind": "blank"}
        return http(url, path, body)

    @contextmanager
    def original_host(tools, *, agent_mode, **options):
        assert agent_mode == "replay-v1" and options["data_dir"] == work / "data"
        stopped(posts[0][0])
        hosted["tools"] = tools
        with bridge.local_api(tools, **options) as url:
            yield url

    with patch.object(launcher.seed, "request", side_effect=observe), \
            patch.object(archive, "native", wraps=archive.native) as builds, \
            launcher.local_demo(**opts, producer=R1Tools, host=original_host) as (url, receipt):
        assert json.loads((work / "receipt.json").read_bytes()) == receipt
        assert receipt["workbench_path"] == "/?session=" + receipt["session_id"]
        path = "/v1/sessions/" + receipt["session_id"]
        assert [p for _, p in posts] == ["/v1/projects", path + "/attempts",
            "/v1/attempts/" + receipt["attempt_id"] + "/previews"]
        assert len(set(u for u, _ in posts)) == 1 and work.stat().st_mode & 0o077 == 0
        assert builds.call_count == 1
        print("R1 startup, one native root and one HTTP import", receipt["preview_id"])
        builds.reset_mock()
        c, tools = client(url), hosted["tools"]
        f = SimpleNamespace(c=c, tools=tools, sid=receipt["session_id"], path=path, project=receipt["project_id"],
                            site=tools.inspect(), work=work, output=work / "trials", base=c.request("GET", path + "/previews")[0])
        with chromium() as browser, tab(browser, f) as chat, \
                patch.object(bridge, "_edit", wraps=bridge._edit) as edits:
            chat.pick(r1=True)
            row, ask = chat.send("把选中的左方柱加高")
            assert ask["status"] == "awaiting_input" and ask["missing"] == ["operand_mm"]
            expect(row).to_contain_text("请补充选中左柱的加高量（毫米）。")
            assert not edits.called and not builds.called
            row, answer = chat.send("1 毫米", reply=ask["request_id"], lose=True)
            assert answer["request_id"] == chat.lost["pcb_trial"]["request_id"]
            meta, review = chat.inspect(row, answer, 11, r1=True)
            assert builds.call_count == edits.call_count == 1
            # Replay once more after FreeCAD settled. Identical receipt, no
            # new host or native entry. The first replay came from Chromium.
            assert http(url, chat.path, chat.sent[-1]) == chat.lost
            assert len(c.request("GET", chat.path)) == 2
            assert builds.call_count == edits.call_count == 1
            print("R1 real host, edit/native=1/1, replay increment=0/0", meta["candidate_id"], review["renderer"])
        archive.verify_files(tools._base, tools._version)
        launcher.verify_archive(url, receipt, live=True)
    stopped(url)
    try:
        with launcher.local_demo(**opts, producer=lambda _: (_ for _ in ()).throw(AssertionError("re-import"))):
            raise AssertionError("reused work directory")
    except ValueError as error:
        assert "新空目录" in str(error)
    assert json.loads((work / "receipt.json").read_bytes()) == receipt
    print("R1 HTTP import, single formal preview, private directory, replay and cleanup passed")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        verify(arguments(__doc__), Path(tmp) / "work")

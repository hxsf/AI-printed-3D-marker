#!/usr/bin/env python3
"""One disposable workbench, with scripted HTTPS replies for the pocket walkthrough."""
import argparse
from contextlib import closing
from http.client import HTTPConnection
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sys
import tempfile
from threading import Event
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "tests"))
from selected_responses_wire import ASK, CREATE_FIELDS, UNSUPPORTED, loopback, selected

spec = importlib.util.spec_from_file_location("selected_cad", ROOT / "scripts/run-selected-cad.py")
cad = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cad)


def answer(data, *_):
    """Only the five documented messages, in the appropriate CAD context."""
    text = data["text"]
    if data["schema"] == "rect-pocket-create-input/v1":
        known = dict(zip(CREATE_FIELDS[:-1], (84, 54, 13, 26, 18), strict=True))
        if (text == "做一块长84毫米、宽54毫米、厚13毫米的板，顶面居中开一个长26毫米、宽18毫米的矩形盲槽。"
                and data["pending"] == [] and data["known_mm"] == {}):
            return dict(kind="ask", missing=["pocket_depth_mm"])
        if text == "4 毫米" and data["pending"] == ["pocket_depth_mm"] and data["known_mm"] == known:
            return dict(kind="create", dimensions=dict(known, pocket_depth_mm=4))
    elif (data["schema"] == "selected-cad-input/v1" and data["feature"] == "Pocket"
          and data["driver"]["driver_id"] == "Pocket.Length"):
        depth = data["driver"]["current_mm"]
        if depth == 4 and text == "想把选中的凹槽做得更深些" and data["pending"] is None:
            return ASK
        step = {(4, "1.5 毫米"): 1.5, (5.5, "再深0.5mm"): .5}.get((depth, text))
        if step and data["pending"] == ["operand_mm"]:
            return dict(kind="edit", selection_id=data["selection_id"],
                        driver_id="Pocket.Length", op="add", operand_mm=step)
    return UNSUPPORTED


def configure(url, endpoint, token):
    """Use the ordinary protected settings API. No proxies, redirects or user credentials."""
    port = urlsplit(cad.loopback(url)).port
    if not re.fullmatch(r"https://127\.0\.0\.1:[1-9][0-9]{0,4}", endpoint) or not urlsplit(endpoint).port:
        raise ValueError
    base = endpoint + "/a/v1"
    headers = {"Origin": url, "Sec-Fetch-Site": "same-origin", "Content-Type": "application/json",
               "X-Workbench-Access": token}
    fixture = selected(endpoint)
    body = dict(action="save", base=base, model=fixture["model"], key=fixture["key"])
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
        conn.request("POST", "/v1/provider", json.dumps(body), headers)
        with conn.getresponse() as reply:
            if reply.status != 200:
                raise RuntimeError
            result = json.load(reply)
    if result != dict(base=base, model="demo", selected_only=True, configured=True,
                      version=cad.checked_id(result["version"])):
        raise ValueError


def serve(api, web, tmp, stop):
    # The API also serves /assets. A linked asset directory may point outside web.
    if tmp.is_relative_to(web) or tmp.is_relative_to((web / "assets").resolve()):
        raise ValueError
    # Keep child process caches and temporary CAD files with this run.
    os.environ.update(HOME=str(tmp), XDG_CACHE_HOME=str(tmp), TMPDIR=str(tmp),
                      OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
    tempfile.tempdir = str(tmp)
    access = tmp / "access"
    token = secrets.token_urlsafe(32)
    with access.open("x", encoding="ascii") as f:
        f.write(token)
    with loopback(tmp, answer) as (endpoint, *_):
        if stop.is_set():
            return
        with cad.local_demo(api_bin=api, web_dir=web, work_dir=tmp / "session", create_pocket=True,
                            agent_mode="responses-v1", provider_access_file=access,
                            provider_ca_file=tmp / "fixture.crt") as (url, receipt):
            if stop.is_set():
                return
            configure(url, endpoint, token)
            del token
            print("本机 HTTPS 模拟回复。请在「模型设置」用下方文件内容解锁后关闭，无需填写地址或 Key。")
            print("退出会删除本次数据。请先下载所需文件，再按 Ctrl+C 退出。示例见 docs/pocket-offline.md")
            print("口令文件", access)
            print(url + receipt["workbench_path"], flush=True)
            while not stop.wait(5):
                state = cad.seed.request(url, "/v1/sessions/" + receipt["session_id"])
                if (state.get("pcb_trial_available") is not True or state.get("selected_agent_mode") != "responses-v1"
                        or state.get("selected_import_available")
                        or (state.get("selected_root") and state.get("selected_pocket_continuation") != "live-v1")):
                    raise RuntimeError


def run(api, web, stop):
    with tempfile.TemporaryDirectory(prefix="marker-pocket-") as directory:
        serve(api, web, Path(directory).resolve(strict=True), stop)


def main():
    parser = argparse.ArgumentParser(description="本机盲槽板试用，使用回环 HTTPS 固定回复。", allow_abbrev=False)
    target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
    parser.add_argument("--api-bin", type=Path, default=target / "release/marker-api", help="同版可信 API")
    parser.add_argument("--web-dir", type=Path, default=ROOT / "web/dist", help="同版可信 Web 构建")
    args, extra = parser.parse_known_args()
    if extra or not __debug__:
        parser.error("只接受构建路径，请勿传入凭据或使用 Python 优化模式")
    os.umask(0o077)
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    try:
        api, web = cad.build_paths(args.api_bin, args.web_dir)
        if not (web / "assets").is_dir():
            raise ValueError
    except (OSError, ValueError, RuntimeError):
        parser.exit(1, "未找到可信 API 或 Web 构建。请核对 --api-bin 和 --web-dir。\n")
    try:
        run(api, web, stop)
    except Exception:
        # Never forward exception text, provider payloads or access headers.
        parser.exit(1, "本机试用启动或运行失败。请核对私有临时目录、依赖和构建版本，详见 docs/pocket-offline.md。\n")


if __name__ == "__main__":
    main()

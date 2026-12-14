#!/usr/bin/env python3
"""Narrow production-launcher smoke: no model, one existing root, restart.

Uses only installed tools and prebuilt assets. Does not build CAD or slice.
The data directory must not exist; it is preserved for inspection on exit.
"""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import signal
import socket
import sqlite3
import subprocess
import time
import traceback
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
HTTP = build_opener(ProxyHandler({}))
URL = "http://127.0.0.1:3000"


def digest(body):
    return hashlib.sha256(body).hexdigest()


def files(root):
    return {str(path.relative_to(root)): digest(path.read_bytes())
            for path in sorted(root.rglob("*")) if path.is_file()}


def get(path, body=None, expected=200, raw=False):
    request = Request(URL + path, data=None if body is None else json.dumps(body).encode(),
                      headers={} if body is None else {"Content-Type": "application/json"})
    with HTTP.open(request, timeout=30) as response:
        assert response.status == expected
        result = response.read()
        return result if raw else json.loads(result)


def database_state(path):
    """Read the active test copy, including its WAL, in read-only mode."""
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        result = {"user_version": db.execute("PRAGMA user_version").fetchone()[0], "tables": {}}
        for name, schema in db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"):
            rows = db.execute('SELECT * FROM "' + name.replace('"', '""') + '"').fetchall()
            encoded = sorted(json.dumps(row, default=lambda value: {"blob_hex": value.hex()}, ensure_ascii=True) for row in rows)
            result["tables"][name] = {"rows": len(rows), "schema_sha256": digest(schema.encode()),
                                     "rows_sha256": digest(json.dumps(encoded).encode())}
        return result


def is_preview_opened(request, sid, pid):
    """Match only the optional event emitted by this exact history card."""
    if (request.method != "POST" or request.url != f"{URL}/v1/sessions/{sid}/feedback-actions"
            or request.headers.get("content-type") != "application/json"):
        return False
    try:
        body = json.loads(request.post_data_buffer or b"")
    except (ValueError, RecursionError):
        return False
    return (isinstance(body, dict) and set(body) == {"submission_id", "action"}
            and isinstance(body["submission_id"], str)
            and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                             body["submission_id"]) is not None
            and body["action"] == {"kind": "preview_opened", "preview_id": pid})


def verify_history_model(browser, data, preview, screenshot):
    """Exercise explicit history navigation without exporting any writes."""
    from playwright.sync_api import expect

    sid, pid, commit = preview["session_id"], preview["id"], preview["source_commit_id"]
    glb = next(item for item in preview["snapshot"]["artifacts"] if item["name"] == "model.glb")
    # Includes the actual archive blobs, not just their declared checksums.
    database = database_state(data / "state.sqlite3")
    sources = files(data / "model-sources")
    assert sources and commit
    denied, requests, errors, suppressed = [], [], [], []
    opening = False

    def guard(route):
        request = route.request
        if request.method == "GET" and request.url.startswith(URL + "/"):
            requests.append(request.url)
            route.continue_()
            return
        # Older clients may emit nothing. Never acknowledge or forward a POST.
        if opening and not suppressed and is_preview_opened(request, sid, pid):
            suppressed.append({"url": request.url, "kind": "preview_opened", "preview_id": pid})
        else:
            denied.append({"url": request.url, "method": request.method})
        route.abort()

    with browser.new_context(viewport={"width": 1560, "height": 980}, service_workers="block") as context:
        context.route("**/*", guard)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(URL + "/?session=" + sid)
        panel = page.get_by_role("region", name="项目版本历史", exact=True)
        if not panel.count():
            page.locator(".tool-rail.rail-left").get_by_role("button", name="项目版本历史", exact=True).click()
        item = panel.locator(".history-item").filter(has_text=pid)
        expect(item).to_have_count(1)
        if item.locator("details").get_attribute("open") is None:
            item.locator("summary").click()
        expect(item.locator("dd").filter(has_text=commit)).to_have_text(commit)
        opening = True
        item.locator("button.preview-card").click()
        model = page.locator("#viewer-model-" + pid)
        expect(model.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=30000)
        expect(model.locator(".model-canvas")).to_have_attribute("data-preview-id", pid)
        page.screenshot(path=screenshot)
    assert not denied and not errors, (denied, errors)
    assert URL + glb["download_url"] in requests
    assert get("/v1/previews/" + pid) == preview
    assert database == database_state(data / "state.sqlite3"), "History changed persisted state or archive"
    assert sources == files(data / "model-sources"), "History changed source Git"
    return {"version": browser.version, "origin": URL, "preview_id": pid, "history_commit": commit,
            "model_ready": True, "requests": requests, "denied": denied, "errors": errors,
            "suppressed_feedback": suppressed, "glb_sha256": glb["sha256"],
            "sqlite_logical_sha256": digest(json.dumps(database, sort_keys=True).encode()),
            "source_git_sha256": digest(json.dumps(sources, sort_keys=True).encode())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "output", "web", "cad-python", "bambu-studio", "bambu-profiles", "snapshot", "source"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--agent-image", required=True)
    parser.add_argument("--docker-socket", default="/var/run/docker.sock")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    args = parser.parse_args()
    assert not args.data.exists(), "Refusing an existing data directory"
    args.output.mkdir(parents=True, exist_ok=True)
    for name in ("home", "tmp"):
        (args.output / name).mkdir(exist_ok=True)
    # An allowlist prevents a local test from inheriting model or provider secrets.
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(args.output / "home"),
           "TMPDIR": str(args.output / "tmp"), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
           "MARKER_DATA_DIR": str(args.data), "MARKER_WEB_DIR": str(args.web),
           "MARKER_CAD_PYTHON": str(args.cad_python), "MARKER_AGENT_IMAGE": args.agent_image,
           "MARKER_DOCKER_SOCKET": args.docker_socket,
           "BAMBU_STUDIO": str(args.bambu_studio), "BAMBU_PROFILES": str(args.bambu_profiles)}
    # MARKER_BIND and both replay/decision options intentionally remain unset.
    report = {"schema": "marker-current-cold-start/v1", "status": "running", "env": env,
              "command": [str(ROOT / "deploy/workbench"), "run"],
              "input_before": files(args.snapshot), "web_before": files(args.web),
              "api_sha256": digest((ROOT / "target/release/marker-api").read_bytes()),
              "source_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, env=env, text=True).strip(),
              "stops": [], "scope": "startup/import/restart only; no CAD build, slicing or model provider"}
    process = None
    events = None
    docker = ["docker", "--host=unix://" + args.docker_socket]

    def command(argv, **kw):
        return subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, check=True, timeout=45, **kw)

    def save():
        (args.output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")

    def start(label):
        nonlocal process
        with (args.output / (label + ".log")).open("w") as log:
            process = subprocess.Popen(report["command"], cwd=ROOT, env=env, stdout=log, stderr=log)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            text = (args.output / (label + ".log")).read_text()
            assert process.poll() is None, text
            if "LISTENING " + URL in text:
                assert "BambuStudio-02.09.02.62" in text, text
                print(label + ": formal launcher ready with real Bambu preflight", flush=True)
                return
            time.sleep(.1)
        raise AssertionError(label + " startup timed out")

    def stop(label):
        nonlocal process
        if process is not None:
            process.send_signal(signal.SIGTERM)
            code = process.wait(timeout=45)
            report["stops"].append({"label": label, "pid": process.pid, "exit_code": code})
            process = None
            assert code == 0
            with socket.socket() as probe:
                assert probe.connect_ex(("127.0.0.1", 3000)) != 0
            assert not list(args.data.rglob("*.sock"))

    def archive(preview):
        found = {}
        for item in preview["snapshot"]["artifacts"]:
            body = get(item["download_url"], raw=True)
            assert len(body) == item["byte_length"] and digest(body) == item["sha256"]
            assert body == (args.snapshot / item["name"]).read_bytes()
            found[item["name"]] = {"bytes": len(body), "sha256": digest(body)}
        body = get(preview["snapshot"]["manifest_url"], raw=True)
        assert digest(body) == preview["snapshot"]["manifest_sha256"]
        assert body == (args.snapshot / "manifest.json").read_bytes()
        found["manifest.json"] = {"bytes": len(body), "sha256": digest(body)}
        return found

    try:
        report["containers_before"] = command(docker + ["ps", "-aq", "--no-trunc"], text=True).stdout.splitlines()
        report["docker_security"] = command(docker + ["info", "--format", "{{json .SecurityOptions}}"], text=True).stdout.strip()
        assert "rootless" in report["docker_security"]
        with (args.output / "docker-events.jsonl").open("w") as log:
            events = subprocess.Popen(docker + ["events", "--filter", "type=container", "--format", "{{json .}}"],
                                      env=env, stdout=log, stderr=subprocess.DEVNULL)
        start("cold")
        assert get("/health") == {"status": "ok"}
        assert get("/workbench-sessions.json")["sessions"] == []
        html = get("/", raw=True)
        assert html == (args.web / "index.html").read_bytes() and b"/@vite/client" not in html
        report["same_origin_assets"] = {}
        for asset in re.findall(rb'(?:src|href)="(/assets/[^"\s]+)"', html):
            name = asset.decode()
            body = get(name, raw=True)
            assert body == (args.web / name.lstrip("/")).read_bytes()
            report["same_origin_assets"][name] = digest(body)
        session = get("/v1/sessions", {}, 201)
        sid = session["id"]
        session = get(f"/v1/sessions/{sid}")
        assert not session.get("scripted_replay", False)
        payload = {"submission_id": str(uuid4()), "text": "做一个方形垫片，厚4毫米，中间孔径4毫米。", "attachments": [],
                   "source_context": {"base_preview_id": None, "source_commit_id": None, "expected_input_revision": session["input_revision"]}}
        receipt = get(f"/v1/sessions/{sid}/messages", payload, 201)
        assert receipt["source_dispatch"] == {"status": "disabled"}
        assert get(f"/v1/sessions/{sid}") == session
        assert get(f"/v1/sessions/{sid}/previews") == []
        with sqlite3.connect(f"file:{args.data / 'state.sqlite3'}?mode=ro", uri=True) as db:
            assert db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0
        report["default_message"] = {"request": payload, "receipt": receipt, "session_unchanged": True, "attempts": 0, "previews": 0}
        imported = command([str(ROOT / "deploy/workbench"), "import", str(args.snapshot), "--source", str(args.source),
                            "--session", sid, "--name", "公开冷启动样件"], text=True)
        imported = json.loads(imported.stdout)
        report["import"] = imported
        preview = get("/v1/previews/" + imported["preview"])
        assert preview["session_id"] == sid and preview["base_preview_id"] is None and preview["source_commit_id"]
        assert preview["cad_identity"] == json.loads((args.snapshot / "manifest.json").read_bytes())["identity"]
        before = {"preview": preview, "session": get(f"/v1/sessions/{sid}"), "messages": get(f"/v1/sessions/{sid}/messages"),
                  "catalog": get("/workbench-sessions.json"), "assets": archive(preview)}
        assert before["catalog"]["sessions"] == [{"id": sid, "name": "公开冷启动样件", "fixtureReplay": False}]
        assert len(get(f"/v1/sessions/{sid}/previews")) == 1
        report["before_restart"] = before
        repository = args.data / "model-sources" / (session["model_uid"] + ".git")
        commit = preview["source_commit_id"]
        git = ["git", "--git-dir", str(repository)]
        assert command(git + ["rev-list", "--parents", "-n", "1", commit], text=True).stdout.strip() == commit
        for name in files(args.source):
            assert command(git + ["show", commit + ":source/" + name]).stdout == (args.source / name).read_bytes()
        report["source_root"] = {"commit": commit, "parent": None, "source_files_exact": True}
        stop("cold")
        report["source_git_before"] = files(args.data / "model-sources")
        start("restart")
        after = {"preview": get("/v1/previews/" + preview["id"]), "session": get(f"/v1/sessions/{sid}"),
                 "messages": get(f"/v1/sessions/{sid}/messages"), "catalog": get("/workbench-sessions.json"), "assets": archive(preview)}
        assert before == after
        report["after_restart"] = after
        # Read-only real Chromium smoke of this production origin, not another UI matrix.
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=args.chromium, env=env, args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
            check = verify_history_model(browser, args.data, preview, args.output / "restarted-production.png")
            check["denied_requests"] = check.pop("denied")
            check["page_errors"] = check.pop("errors")
            report["browser"] = check
            browser.close()
        stop("restart")
        assert report["source_git_before"] == files(args.data / "model-sources")
        assert report["input_before"] == files(args.snapshot) and report["web_before"] == files(args.web)
        with sqlite3.connect(f"file:{args.data / 'state.sqlite3'}?mode=ro", uri=True) as db:
            counts = {name: db.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]
                      for name in ("sessions", "attempts", "previews", "conversation_messages", "slice_jobs", "print_queue")}
            assert counts == {"sessions": 1, "attempts": 1, "previews": 1, "conversation_messages": 1, "slice_jobs": 0, "print_queue": 0}, counts
            assert db.execute("SELECT state FROM attempts").fetchone()[0] == "completed"
        report["final_counts"] = counts
        report["checks_passed"] = True
    except BaseException:
        report["status"] = "failed"
        report["failure"] = traceback.format_exc()
        raise
    finally:
        try:
            if process is not None:
                stop("cleanup")
            if events is not None:
                events.terminate()
                events.wait(timeout=10)
            report["containers_after"] = command(docker + ["ps", "-aq", "--no-trunc"], text=True).stdout.splitlines()
            report["containers_unchanged"] = report.get("containers_before") == report["containers_after"]
            assert report["containers_unchanged"], "Unexpected remaining container; inspect without sweeping others"
            if report.get("checks_passed"):
                report["status"] = "passed"
                print("same-origin startup, default disabled message, imported archive and restart: passed", flush=True)
        except BaseException:
            report["status"] = "failed_cleanup"
            report["cleanup_failure"] = traceback.format_exc()
            raise
        finally:
            save()


if __name__ == "__main__":
    main()

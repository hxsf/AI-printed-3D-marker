#!/usr/bin/env python3
"""Restore the fixed public #40 backup once; never regenerate its CAD or slice.

The original directory is hashed as files only, never opened by SQLite/API.
Requires the prebuilt API, production Web and cached runtimes from cold start.
"""
import argparse
from contextlib import closing
import json
import re
from pathlib import Path, PurePosixPath
import signal
import socket
import sqlite3
import subprocess
import time
import traceback
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
import zipfile

from current_cold_start import digest, files, get, URL

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_SHA = "69422bb834ba397785e2137810406f86e14fbcee9da8ed6cf6ad267ff4f3d651"


def database_state(path):
    """Read the restored copy only; include WAL through ordinary read-only mode."""
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        result = {"user_version": db.execute("PRAGMA user_version").fetchone()[0], "tables": {}}
        for name, schema in db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"):
            rows = db.execute('SELECT * FROM "' + name.replace('"', '""') + '"').fetchall()
            encoded = sorted(json.dumps(row, default=lambda value: {"blob_hex": value.hex()}, ensure_ascii=True) for row in rows)
            result["tables"][name] = {"rows": len(rows), "schema_sha256": digest(schema.encode()),
                                     "rows_sha256": digest(json.dumps(encoded).encode())}
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("package", "original-data", "restore-data", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    assert not args.restore_data.exists() and not args.output.exists()
    assert args.restore_data.is_absolute() and args.output.is_absolute()
    assert not args.restore_data.is_relative_to(args.original_data)
    assert not args.output.is_relative_to(args.original_data)
    assert digest(args.package.read_bytes()) == PACKAGE_SHA
    original = files(args.original_data)
    args.output.mkdir(parents=True, mode=0o700)
    args.restore_data.mkdir(parents=True, mode=0o700)
    report = {"schema": "marker-current-backup-restore/v1", "status": "running",
              "package_sha256": PACKAGE_SHA, "original_data": str(args.original_data),
              "restore_data": str(args.restore_data), "original_files_before": original}
    with zipfile.ZipFile(args.package) as backup:
        inventory = json.loads(backup.read("MANIFEST.json"))
        for name, item in inventory.items():
            body = backup.read(name)
            assert len(body) == item["bytes"] and digest(body) == item["sha256"]
        previous = json.loads(backup.read("raw/report.json"))
        expected = previous["after_restart"]
        data_inventory = {}
        for name, item in inventory.items():
            if not name.startswith("synthetic-data/"):
                continue
            relative = name.removeprefix("synthetic-data/")
            path = PurePosixPath(relative)
            assert not path.is_absolute() and all(part not in (".", "..") for part in path.parts)
            target = args.restore_data / relative
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            target.write_bytes(backup.read(name))
            target.chmod(0o600)
            data_inventory[relative] = item["sha256"]
        assert data_inventory == original == files(args.restore_data)
        report["restored_byte_exact_before_open"] = True
        # Only omit sidecars in a separate copy; do not edit or corrupt any DB.
        negative = args.output / "sqlite-main-only"
        negative.mkdir(mode=0o700)
        main_db = negative / "state.sqlite3"
        main_db.write_bytes(backup.read("synthetic-data/state.sqlite3"))
        with closing(sqlite3.connect(f"file:{main_db}?mode=ro&immutable=1", uri=True)) as db:
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            user_version = db.execute("PRAGMA user_version").fetchone()[0]
            check = db.execute("PRAGMA quick_check").fetchall()
            try:
                db.execute("SELECT id FROM previews").fetchall()
            except sqlite3.OperationalError as error:
                failure = str(error)
            else:
                raise AssertionError("This fixed backup unexpectedly works without its WAL")
        assert tables == [] and check == [("ok",)] and failure == "no such table: previews"
        assert files(negative) == {"state.sqlite3": data_inventory["state.sqlite3"]}
        report["main_only_negative"] = {"method": "read-only SQLite, not an API startup",
            "main_bytes": main_db.stat().st_size, "omitted_wal_bytes": inventory["synthetic-data/state.sqlite3-wal"]["bytes"],
            "tables": tables, "user_version": user_version, "quick_check": check, "preview_query_error": failure,
            "main_unchanged": True, "interpretation": "Readable SQLite file but no restored schema or version; not corruption"}
        wrapper = backup.read("raw/runtime/bambu-container-cli.py").decode()
    for name in ("home", "tmp", "runtime", "runtime/cids"):
        (args.output / name).mkdir(exist_ok=True, mode=0o700)
    wrapper, record_assignments = re.subn(
        r"(?m)^RECORDS = Path\([^\n]+\)$",
        lambda _: f"RECORDS = Path({str(args.output / 'runtime/cids')!r})", wrapper)
    assert record_assignments == 1, "Expected one explicit wrapper record directory"
    studio = args.output / "runtime/bambu-container-cli.py"
    studio.write_text(wrapper)
    studio.chmod(0o700)
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(args.output / "home"),
        "TMPDIR": str(args.output / "tmp"), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
        "MARKER_DATA_DIR": str(args.restore_data), "BAMBU_STUDIO": str(studio)}
    for key in ("MARKER_WEB_DIR", "MARKER_CAD_PYTHON", "MARKER_AGENT_IMAGE", "MARKER_DOCKER_SOCKET", "BAMBU_PROFILES"):
        env[key] = previous["env"][key]
    assert digest((ROOT / "target/release/marker-api").read_bytes()) == previous["api_sha256"]
    report.update(env=env, api_sha256=previous["api_sha256"], command=[str(ROOT / "deploy/workbench"), "run"])
    docker = ["docker", "--host=unix://" + env["MARKER_DOCKER_SOCKET"]]
    def run(argv):
        return subprocess.run(argv, env=env, cwd=ROOT, check=True, capture_output=True, timeout=40).stdout
    report["source_head"] = run(["git", "rev-parse", "HEAD"]).decode().strip()
    report["sqlite_logical_before"] = database_state(args.restore_data / "state.sqlite3")
    process = events = None
    try:
        report["containers_before"] = run(docker + ["ps", "-aq", "--no-trunc"]).decode().splitlines()
        with (args.output / "docker-events.jsonl").open("w") as log:
            events = subprocess.Popen(docker + ["events", "--filter", "type=container", "--format", "{{json .}}"],
                env=env, stdout=log, stderr=subprocess.DEVNULL)
        with (args.output / "restore.log").open("w") as log:
            process = subprocess.Popen(report["command"], cwd=ROOT, env=env, stdout=log, stderr=log)
        deadline = time.monotonic() + 90
        while True:
            log = (args.output / "restore.log").read_text()
            assert process.poll() is None, log
            if "LISTENING " + URL in log:
                break
            assert time.monotonic() < deadline, "Restore startup timed out"
            time.sleep(.1)
        print("Restored directory: formal launcher ready", flush=True)
        assert get("/health") == {"status": "ok"}
        assert get("/", raw=True) == (Path(env["MARKER_WEB_DIR"]) / "index.html").read_bytes()
        for path, sha in previous["same_origin_assets"].items():
            assert digest(get(path, raw=True)) == sha
        report["same_origin_assets"] = previous["same_origin_assets"]
        pid = expected["preview"]["id"]
        sid = expected["session"]["id"]
        actual = {"preview": get("/v1/previews/" + pid), "session": get("/v1/sessions/" + sid),
                  "messages": get(f"/v1/sessions/{sid}/messages"), "catalog": get("/workbench-sessions.json"), "assets": {}}
        assert get(f"/v1/sessions/{sid}/previews") == [expected["preview"]]
        for item in expected["preview"]["snapshot"]["artifacts"]:
            body = get(item["download_url"], raw=True)
            actual["assets"][item["name"]] = {"bytes": len(body), "sha256": digest(body)}
        manifest_body = get(expected["preview"]["snapshot"]["manifest_url"], raw=True)
        actual["assets"]["manifest.json"] = {"bytes": len(manifest_body), "sha256": digest(manifest_body)}
        assert actual == expected
        report["restored_http"] = actual
        source_response = get(f"/v1/previews/{pid}/source-version")
        assert source_response["preview_id"] == pid
        source = source_response["source"]
        commit = expected["preview"]["source_commit_id"]
        assert source["source_commit_id"] == commit and source["parent_commit_id"] is None
        assert source["model_uid"] == expected["session"]["model_uid"]
        repo = args.restore_data / "model-sources" / (source["model_uid"] + ".git")
        git = ["git", "--git-dir", str(repo)]
        assert run(git + ["rev-list", "--parents", "-n", "1", commit]).decode().strip() == commit
        git_files = {}
        for item in source["files"]:
            body = run(git + ["show", commit + ":" + item["name"]])
            assert len(body) == item["byte_length"] and digest(body) == item["sha256"]
            git_files[item["name"]] = body
            if item["name"].startswith("source/"):
                assert actual["assets"][item["name"]] == {"bytes": len(body), "sha256": digest(body)}
        reproduction = json.loads(git_files["reproduction.json"])
        assert reproduction["session_id"] == sid and reproduction["preview_id"] == pid
        assert reproduction["model_uid"] == source["model_uid"]
        assert reproduction["manifest_sha256"] == digest(manifest_body)
        assert reproduction["source_bundle_sha256"] == json.loads(manifest_body)["source"]["sha256"]
        assert json.loads(git_files["parameters.json"]) == expected["preview"]["parameters"]
        report["git_asset_pairing"] = {"source_version": source, "reproduction": reproduction,
                                      "source_files_match_archived_bytes": True, "parameters_match": True}
        from playwright.sync_api import sync_playwright, expect
        with TemporaryDirectory(prefix="m40-browser-", dir="/tmp") as browser_tmp, sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path="/usr/bin/chromium", env={**env, "TMPDIR": browser_tmp},
                args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
            try:
                context = browser.new_context(viewport={"width": 1560, "height": 980})
                requests, denied, errors = [], [], []
                def guard(route):
                    request = route.request
                    if urlsplit(request.url).netloc != "127.0.0.1:3000" or request.method != "GET":
                        denied.append({"url": request.url, "method": request.method})
                        route.abort()
                    else:
                        requests.append(request.url)
                        route.continue_()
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
                item.locator("button.preview-card").click()
                model = page.locator("#viewer-model-" + pid)
                expect(model.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=30000)
                expect(model.locator(".model-canvas")).to_have_attribute("data-preview-id", pid)
                page.screenshot(path=args.output / "restored-history-model.png")
                assert not denied and not errors
                assert any("model.glb" in url for url in requests)
                report["browser"] = {"version": browser.version, "origin": URL, "preview_id": pid,
                    "history_commit": commit, "model_ready": True, "requests": requests, "denied": denied, "errors": errors}
            finally:
                browser.close()
        report["checks_passed"] = True
    except BaseException:
        report["status"] = "failed"
        report["failure"] = traceback.format_exc()
        raise
    finally:
        try:
            if process is not None:
                if process.poll() is None:
                    process.send_signal(signal.SIGTERM)
                code = process.wait(timeout=45)
                report["stop"] = {"pid": process.pid, "exit_code": code}
                assert code == 0
            if events is not None:
                events.terminate()
                events.wait(timeout=10)
            report["containers_after"] = run(docker + ["ps", "-aq", "--no-trunc"]).decode().splitlines()
            assert report["containers_before"] == report["containers_after"]
            with socket.socket() as probe:
                assert probe.connect_ex(("127.0.0.1", 3000)) != 0
            assert not list(args.restore_data.rglob("*.sock"))
            report["sqlite_logical_after"] = database_state(args.restore_data / "state.sqlite3")
            assert report["sqlite_logical_before"] == report["sqlite_logical_after"]
            assert original == files(args.original_data)
            assert digest(args.package.read_bytes()) == PACKAGE_SHA
            assert files(args.restore_data / "model-sources") == {
                name.removeprefix("model-sources/"): sha for name, sha in original.items() if name.startswith("model-sources/")}
            report.update(original_files_unchanged=True, package_unchanged=True, source_git_unchanged=True,
                          listener_and_sockets_closed=True)
            if report.get("checks_passed"):
                report["status"] = "passed"
                print("Restored identity, Git, 10 artifacts and browser history match; original unchanged", flush=True)
        except BaseException:
            report["status"] = "failed_cleanup"
            report["cleanup_failure"] = traceback.format_exc()
            raise
        finally:
            (args.output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Replay both release-era v6 layouts from independent, stopped SQLite directories."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from shutil import copytree
import sqlite3
import tempfile

from playwright.sync_api import sync_playwright

from single_host_deployment import ROOT, Deployment, archives, result


FEATURES = {"preview_supplements", "local_releases"}


def inspect(data):
    database = (data / "state.sqlite3").resolve()
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        version, = db.execute("PRAGMA user_version").fetchone()
        schema = dict(db.execute("SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL"))
        rows = {name: db.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
                for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    return version, schema, rows


def digest_file(path):
    return sha256(path.read_bytes()).hexdigest() if path.exists() else None


def persistent_files(data):
    return {name: digest_file(data / name) for name in
            ("state.sqlite3", "state.sqlite3-wal", "workbench-sessions.json")}


def check_schema(before, after):
    _, old_schema, old_rows = before
    version, schema, rows = after
    assert version == 9 and FEATURES | {"preview_source_commits", "source_branches",
                                          "source_branch_attempt_heads", "source_branch_preview_parents"} <= rows.keys()
    assert all(schema.get(name) == sql for name, sql in old_schema.items())
    assert all(rows.get(name) == contents for name, contents in old_rows.items())
    assert all(not contents for name, contents in rows.items() if name not in old_rows)
    for name in FEATURES:
        prefix = "immutable_local_release" if name == "local_releases" else "immutable_preview_supplement"
        assert {prefix + "_update", prefix + "_delete"} <= schema.keys()


def check_http(playwright, url, data, rows, serve_catalog):
    api = playwright.request.new_context(base_url=url)
    try:
        assert result(api.get("/health")) == {"status": "ok"}
        if (data / "workbench-sessions.json").exists():
            catalog = json.loads((data / "workbench-sessions.json").read_bytes())
            if serve_catalog:
                assert result(api.get("/workbench-sessions.json")) == catalog
            for item in catalog["sessions"]:
                assert result(api.get(f"/v1/sessions/{item['id']}"))["id"] == item["id"]
        queued, cursor = [], 0
        while cursor is not None:
            page = result(api.get(f"/v1/print-queue?after={cursor}&limit=20"))
            for item in page["items"]:
                files = archives(api, item)
                queued.append({"id": item["id"], "archive_digests": {
                    name: sha256(contents).hexdigest() for name, contents in files.items()}})
            cursor = page["next_after"]
        releases, cursor = [], None
        while True:
            query = "" if cursor is None else f"?before={cursor}"
            page = result(api.get("/v1/releases" + query))
            for item in page["items"]:
                response = api.get(item["download_url"])
                assert response.ok, (response.status, response.text())
                digest = sha256(response.body()).hexdigest()
                assert digest == item["binding"]["model_3mf"]["sha256"]
                releases.append({"id": item["id"], "semver": item["semver"], "3mf_sha256": digest})
            cursor = page["next_before"]
            if cursor is None:
                break
        materials = []
        for preview_id, material_id, event_id, _, body, digest, media_type in rows["preview_supplements"]:
            if body is None:
                continue
            response = api.get(f"/v1/previews/{preview_id}/supplements/{material_id}/asset")
            assert response.ok and response.headers["content-type"] == media_type
            assert response.body() == body and sha256(body).hexdigest() == digest
            materials.append({"event_id": event_id, "content_type": media_type, "sha256": digest})
        return {"queue": queued, "releases": releases, "supplement_assets": materials}
    finally:
        api.dispose()


def check_source(playwright, work, output, label, source, version, required, forbidden):
    restored = work / label
    if source is not None:
        source = source.resolve()
        before = inspect(source)
        assert before[0] == version, (before[0], version)
        assert all(before[2][name] for name in required)
        assert forbidden.isdisjoint(before[2]), (forbidden, before[2].keys())
        original = persistent_files(source)
        copytree(source, restored)
        assert persistent_files(restored) == original
    else:
        before = 0, {}, {}
    command = None
    if label not in {"from-empty", "from-trial-backup"}:
        # These cases exercise the release binary's actual migration and read APIs.
        command = [ROOT / "target/release/marker-api", "--data-dir", restored, "--bind", "127.0.0.1:0"]
    deployment = Deployment(restored, output, command)
    try:
        url = deployment.start(label)
        after = inspect(restored)
        check_schema(before, after)
        http = check_http(playwright, url, restored, after[2], command is None)
        deployment.stop()
        url = deployment.start(label + "-restart")
        assert inspect(restored) == after
        assert check_http(playwright, url, restored, after[2], command is None) == http
    finally:
        deployment.stop()
    if source is not None:
        assert persistent_files(source) == original
        assert digest_file(restored / "workbench-sessions.json") == original["workbench-sessions.json"]
    blob_count = {name: sum(isinstance(field, bytes) for row in rows for field in row)
                  for name, rows in before[2].items()}
    return {"from_schema": version, "to_schema": after[0],
            "preserved_row_counts": {name: len(rows) for name, rows in before[2].items()},
            "preserved_blob_counts": {name: count for name, count in blob_count.items() if count},
            "all_prior_schema_objects_and_rows_identical": True,
            "new_tables": sorted(after[2].keys() - before[2].keys()),
            "stable_after_restart": True, **http}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--v5", type=Path, required=True)
    parser.add_argument("--supplements-v6", type=Path, required=True)
    parser.add_argument("--release-v6", type=Path, required=True)
    parser.add_argument("--trial-backup", type=Path, help="Optional stopped backup of this environment's existing 5173")
    parser.add_argument("--scratch-parent", type=Path, default=Path("/tmp"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    cases = {
        "from-v5": (args.v5, 5, {"print_queue", "conversation_messages"}, FEATURES),
        "from-supplements-v6": (args.supplements_v6, 6,
                                {"preview_supplements", "print_queue", "conversation_messages"}, {"local_releases"}),
        "from-release-v6": (args.release_v6, 6, {"local_releases", "print_queue", "slice_artifacts"},
                            {"preview_supplements"}),
        "from-empty": (None, 0, set(), set()),
    }
    if args.trial_backup:
        cases["from-trial-backup"] = (args.trial_backup, 6, {"print_queue"}, {"preview_supplements"})
    with tempfile.TemporaryDirectory(prefix="schema8-", dir=args.scratch_parent) as scratch, sync_playwright() as pw:
        results = {label: check_source(pw, Path(scratch).resolve(), args.output, label, *case)
                   for label, case in cases.items()}
    (args.output / "schema8-migration.json").write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Fork a real published public model and advance both branches over the release API."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4

from playwright.sync_api import sync_playwright

from annotation_release_workbench import git_files, seed_predecessor
from combined_schema_migration import check_schema, inspect
from local_release_workbench import bytes_at
from single_host_deployment import Deployment, result, wait_for


def edit(api, deploy, path, base, depth):
    status = result(api.get(path))
    payload = {
        "expected_input_revision": status["input_revision"], "base_preview_id": base,
        "parameter": {"parameter_id": "recess_depth_mm", "value": depth},
    }

    def submit():
        response = api.post(path + "/parameter-edits", data=payload)
        if response.status == 409 and response.json()["error"]["code"] == "agent_busy":
            return None
        return result(response, 201)

    attempt = wait_for("Managed Agent cleanup did not settle", submit)
    attempt_path = f"/v1/attempts/{attempt['id']}"

    def archived():
        current = result(api.get(attempt_path))
        assert current["state"] != "failed", current["state"]
        return current["parameter_edit"]["result_preview_id"] if current["state"] == "completed" else None

    preview = wait_for("Managed CAD edit did not complete", archived, timeout=95)
    snapshot = result(api.get(f"/v1/previews/{preview}"))
    assert snapshot["parameters"]["edited_recess_depth_mm"] == depth
    wait_for("Completed Agent was not removed", lambda: deploy.inspect_agent(attempt["id"]) is None)
    return snapshot, attempt


def refuse(response, code, status=409):
    assert result(response, status)["error"]["code"] == code


def verify(playwright, workspace, output, baseline, web):
    data = workspace / "data"
    sid, base, message, release, queue, _, files = seed_predecessor(playwright, baseline, data, output)
    previous = inspect(data)
    assert previous[0] == 8
    saved_git = git_files(data)
    parent_path = f"/v1/sessions/{sid}"
    preview_path = f"/v1/previews/{base['id']}"
    deploy = Deployment(data, output)
    deploy.env["MARKER_WEB_DIR"] = str(web)
    try:
        api = playwright.request.new_context(base_url=deploy.start("fork-candidate"))
        check_schema(previous, inspect(data))
        assert git_files(data) == saved_git
        annotations = result(api.get(preview_path + "/annotations"))
        assert annotations
        c1, preceding = edit(api, deploy, parent_path, base["id"], 2.10)
        payload = {"request_id": str(uuid4()), "release_id": release["id"]}
        created = result(api.post(parent_path + "/forks", data=payload), 201)
        child = created["session"]
        child_path = f"/v1/sessions/{child['id']}"
        fork = created["branch"]
        root = result(api.get(parent_path + "/source-branch"))["branch"]
        assert fork["forked_from"] == {"session_id": sid, "preview_id": base["id"],
                                       "release_id": release["id"], "source_commit_id": base["source_commit_id"]}
        assert root["head_preview_id"] == c1["id"]
        assert child["current_preview_id"] == base["id"] and not child["current_attempt_id"]
        assert result(api.get(child_path + "/previews")) == [base]
        assert result(api.get(child_path + "/messages")) == []
        assert result(api.post(parent_path + "/forks", data=payload)) == created

        parent_tip, _ = edit(api, deploy, parent_path, c1["id"], 2.40)
        assert result(api.get(child_path + "/source-branch"))["branch"] == fork
        child_tip, _ = edit(api, deploy, child_path, base["id"], 2.65)
        assert parent_tip["cad_identity"]["geometry_sha256"] != child_tip["cad_identity"]["geometry_sha256"]
        refuse(api.post(parent_path + "/attempts", data={
            "expected_input_revision": 4, "base_preview_id": base["id"], "goal": "old history",
        }), "source_branch_head_conflict")
        refuse(api.post(child_path + "/attempts", data={
            "expected_input_revision": 1, "base_preview_id": parent_tip["id"], "goal": "foreign base",
        }), "invalid_reference", 422)
        refuse(api.post(f"/v1/attempts/{preceding['id']}/checkpoint", data={
            "input_revision": preceding["input_revision"], "checkpoint": {},
        }), "stale_attempt")
        api.dispose()
        deploy.stop()

        api = playwright.request.new_context(base_url=deploy.start("fork-restarted"))
        repo = data / "model-sources" / f"{fork['repository_uid']}.git"
        for path, branch, tip, parent_commit in (
            (parent_path, root, parent_tip, c1["source_commit_id"]),
            (child_path, fork, child_tip, base["source_commit_id"]),
        ):
            head = result(api.get(path + "/source-branch"))["branch"]
            assert head["git_ref"] == branch["git_ref"] and head["head_preview_id"] == tip["id"]
            assert head["head_commit_id"] == tip["source_commit_id"]
            lineage = result(api.get(f"/v1/previews/{tip['id']}/source-version"))["source"]
            assert lineage["parent_commit_id"] == parent_commit
            assert subprocess.check_output(["git", "--git-dir", repo, "rev-parse", branch["git_ref"]],
                                           text=True).strip() == tip["source_commit_id"]
        assert result(api.get(child_path + "/previews")) == [base, child_tip]
        assert result(api.get(parent_path + "/messages")) == [message]
        assert result(api.get(preview_path + "/annotations")) == annotations
        assert result(api.get(f"/v1/releases/{release['id']}")) == release
        assert bytes_at(api, release["download_url"]) == files["sliced.3mf"]
        assert result(api.get("/v1/print-queue"))["items"] == [queue]
        api.dispose()
    finally:
        deploy.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-api", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    parser.add_argument("--scratch-parent", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="marker-forks-", dir=args.scratch_parent) as scratch, sync_playwright() as pw:
        verify(pw, Path(scratch), args.output, args.baseline_api.resolve(), args.web_dir.resolve())
    print(json.dumps({"status": "passed", "schema_upgrade": "8 to 9", "independent_git_heads": True,
                      "published_3mf_unchanged": True, "readable_after_restart": True}))


if __name__ == "__main__":
    main()

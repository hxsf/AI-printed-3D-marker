"""Only the checked-in public A STEP. Offline example + real API and native sections."""
import argparse
from base64 import b64decode
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import http_contract
from cad_snapshot_contract import encode, fixture_dir


def uid():
    return str(uuid4())


def native_rejections():
    # Exercise the real reader independently of the allowlist. These bytes
    # are generated here, never selected by a caller or written to a store.
    sys.path.insert(0, str(http_contract.ROOT / "examples"))
    from step_origin import cq, one_solid

    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "negative.step"
        for kind in ("malformed", "two solids"):
            if kind == "malformed":
                path.write_bytes(b"ISO-10303-21;\nHEADER;\n")
            else:
                pair = cq.Compound.makeCompound([cq.Solid.makeBox(1, 1, 1),
                                                cq.Solid.makeBox(1, 1, 1, (3, 0, 0))])
                pair.exportStep(str(path))
                assert len(cq.importers.importStep(str(path)).solids().vals()) == 2
            try:
                one_solid(path)
            except ValueError as error:
                print("PASS native rejection", kind, error)
            else:
                raise AssertionError(kind)


def browser_replay(client, chromium, pid, before, sid, preview, digest):
    from playwright.sync_api import expect, sync_playwright

    glb = next(x for x in preview["snapshot"]["artifacts"] if x["name"] == "model.glb")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        try:
            page = browser.new_page(base_url=client.url, viewport={"width": 1440, "height": 900}, locale="zh-CN")
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"/?project={pid}&session={before}")
            row = page.locator(f'.directory-session[data-session="{sid}"]')
            with page.expect_response(client.url + glb["download_url"]) as loaded:
                row.click()
            assert loaded.value.ok and sha256(loaded.value.body()).hexdigest() == glb["sha256"]
            for action in ("select", "reload"):
                if action == "reload":
                    page.reload()
                expect(row).to_have_attribute("aria-current", "page")
                model = page.locator(".viewer .model-stage[data-state=ready] .model-canvas")
                expect(model).to_have_attribute("data-preview-id", preview["id"], timeout=20000)
                message = page.get_by_role("article", name="已发送消息").filter(has_text="STEP 精确截线")
                message.get_by_label("已发送附件", exact=True).get_by_role("button").click()
                replay = page.get_by_label("只读剖面回放", exact=True)
                expect(replay).to_have_attribute("data-section-digest", digest)
                expect(replay.locator(".snap-point")).to_have_count(1)
                print("PASS Chromium", browser.version, action, preview["id"], glb["sha256"], digest)
            assert not errors, errors
        finally:
            browser.close()


def counts(client):
    with sqlite3.connect(f"file:{client.data_dir}/state.sqlite3?mode=ro", uri=True) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        return {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("sessions", "project_sessions", "attempts", "previews",
                              "preview_snapshots", "snapshot_artifacts", "preview_source_commits")}


def offline(client, pid, other, submission, step, old_assets):
    client.stop(client.api)
    (client.data_dir / ".step-origin-test").touch()

    def stage(content, owner=pid, token=submission, error=None):
        result = subprocess.run([http_contract.BIN_DIR / "examples/step_origin", owner, token],
                                cwd=client.data_dir, input=content, capture_output=True, timeout=40)
        if error:
            assert result.returncode and error in result.stderr.decode(), result.stderr
        else:
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)

    baseline = counts(client)
    workspaces = set((client.data_dir / "workspaces").rglob("*"))
    for bad in (b"", step[:200], step + step, b"x" * (512 * 1024 + 1), b"/tmp/file.step",
                b"https://example.invalid/input", b"import os", old_assets["model.stl"]):
        stage(bad, error="bounded public STEP")
    assert counts(client) == baseline
    print("PASS rejected 8 inputs before staging", baseline)
    stage(step, other["project_id"], uid(), "project_busy")
    # Force a late storage failure, after earlier asset inserts on the same transaction.
    with sqlite3.connect(client.data_dir / "state.sqlite3") as db:
        db.execute("""CREATE TRIGGER fail_origin BEFORE INSERT ON snapshot_artifacts
                      WHEN NEW.name='origin.step' BEGIN SELECT RAISE(ABORT,'late failure'); END""")
    stage(step, error="internal_error")
    with sqlite3.connect(client.data_dir / "state.sqlite3") as db:
        db.execute("DROP TRIGGER fail_origin")
    assert counts(client) == baseline and set((client.data_dir / "workspaces").rglob("*")) == workspaces
    print("PASS project busy and late failure leave no new session, assets or workspaces")
    row = stage(step)
    after = counts(client)
    assert after["preview_source_commits"] == baseline["preview_source_commits"]
    assert after["sessions"] == baseline["sessions"] + 1
    assert stage(step) == row
    stage(step, other["project_id"], error="submission_conflict")
    assert counts(client) == after
    print("PASS staged session, repeat and cross-project conflict", row)
    client.start_api()
    return row


def verify(client, chromium=None, ingest=offline):
    request = client.request

    def get(path):
        return request("GET", path)

    def inventory(preview):
        files = {}
        for item in preview["snapshot"]["artifacts"]:
            data = request("GET", item["download_url"], raw=True)
            assert len(data) == item["byte_length"] and sha256(data).hexdigest() == item["sha256"]
            files[item["name"]] = data
        return files

    def create():
        return request("POST", "/v1/projects", dict(submission_id=uid(), start={"kind": "blank"}), 201)

    project, other = create(), create()
    pid, before = project["project_id"], project["default_session_id"]
    members = f"/v1/projects/{pid}/sessions"
    original = f"/v1/sessions/{before}"
    busy = client.start(get("/v1/sessions/" + other["default_session_id"]), 0)
    attempt = client.start(get(original), 0)
    archived = request("POST", f"/v1/attempts/{attempt['id']}/previews",
                       dict(client.preview_body(attempt), complete=True), 201)
    previous = [get(original + suffix) for suffix in ("", "/events", "/previews", "/messages")]
    old_assets = inventory(archived)
    assert archived["source_commit_id"]
    step = (fixture_dir() / "model.step").read_bytes()
    assert old_assets["model.step"] == step
    submission = uid()
    row = ingest(client, pid, other, submission, step, old_assets)
    after = counts(client)
    sid, origin = row["session_id"], row["origin"]
    assert sid != before and row["project_id"] == pid
    assert origin["kind"] == "frozen_step" and origin["read_only"]
    assert origin["sha256"] == sha256(step).hexdigest() and origin["byte_length"] == len(step)
    assert get(members + "/" + sid) == row
    assert get(members)["items"][0] == row and get(members)["default_session_id"] == before
    request("GET", f"/v1/projects/{other['project_id']}/sessions/{sid}", expected=404)
    client.reject("POST", members, dict(submission_id=submission, name=row["name"]), "submission_conflict")
    path = f"/v1/sessions/{sid}"
    [p] = get(path + "/previews")
    preview = "/v1/previews/" + p["id"]
    assert p["id"] == origin["preview_id"] == get(path)["current_preview_id"]
    assert p["id"] != archived["id"] and p["cad_identity"] != archived["cad_identity"]
    assert p["binding_status"] == "bound" and p["base_preview_id"] is None
    assert p["source_python"] == "" and not p.get("source_commit_id")
    assert get(preview + "/source-version")["source"] is None
    assert not get(preview + "/editable-parameters")["parameters"]
    assets = inventory(p)
    assert assets["origin.step"] == step and assets["model.glb"][:4] == b"glTF"
    manifest = json.loads(assets["manifest.json"])
    assert manifest["source"]["sha256"] == origin["sha256"]
    assert sha256(assets["manifest.json"]).hexdigest() == origin["manifest_sha256"]
    assert sha256(assets["model.brep"]).hexdigest() == p["cad_identity"]["geometry_sha256"]
    # A caller cannot submit the same geometry-only bundle through the regular
    # producer endpoint, or graft an unrelated Python commit onto this origin.
    replay = dict(manifest_base64=encode(assets["manifest.json"]),
                  source_files={}, artifacts={k: encode(assets[k]) for k in manifest["artifacts"]})
    client.reject_snapshot_without_effects(busy, dict(input_revision=1, snapshot=replay), "invalid_snapshot")
    fake = dict(kind="archive", source_project_id=pid, source_session_id=sid, preview_id=p["id"],
                source_commit_id=archived["source_commit_id"], manifest_sha256=origin["manifest_sha256"])
    client.reject("POST", "/v1/projects", dict(submission_id=uid(), start=fake), "invalid_reference", 422)
    print("PASS native assets", {name: [len(data), sha256(data).hexdigest()] for name, data in assets.items()})

    face = json.loads(assets["geometry-index.json"])["faces"][0]
    ref = dict(preview_id=p["id"], kind="face", entity_id="solid/" + face["element_id"])
    note = client.annotate(p, ref)
    client.reject("POST", f"/v1/previews/{archived['id']}/annotations",
                  dict(reference=ref, text="Wrong preview"), "invalid_reference", 422)
    query = dict(operation="section", section_id=uid(), revision=1, origin_mm=[0, 0, 3], normal=[0, 0, 1])
    answer = request("POST", preview + "/cad-review", query)
    section = answer["result"]
    assert answer["preview_id"] == p["id"] and section["identity"] == p["cad_identity"]
    brep = section["brep"]
    assert sha256(b64decode(brep["data_base64"], validate=True)).hexdigest() == brep["sha256"]
    edge = next(e for e in section["edges"] if e["geometry_type"] == "LINE" and abs(e["length_mm"] - 48) < 1e-7)
    assert all(abs(e[2] - 3) < 1e-7 for e in (edge["start_mm"], edge["end_mm"]))
    source = dict(kind="section_contour", section_id=query["section_id"], name="Z=3",
                  revision=1, brep_sha256=brep["sha256"], endpoint="start",
                  edge_ordinal=edge["brep_edge_ordinal"], view=dict(x=0, y=0, zoom=1, flipped=False),
                  plane=dict(origin=query["origin_mm"], normal=query["normal"],
                             horizontal_axis=[1, 0, 0], vertical_axis=[0, 1, 0]))
    attachment = dict(id=uid(), preview_id=p["id"], source=source)
    msg = dict(submission_id=uid(), text="STEP 精确截线", attachments=[attachment])
    saved = request("POST", path + "/messages", msg, 201)
    frozen = dict(section, brep=dict(sha256=brep["sha256"], byte_length=brep["byte_length"]))
    assert saved["attachments"][0]["source"]["section"] == frozen
    print("PASS exact edge", source["edge_ordinal"], edge["length_mm"], brep["sha256"])
    client.reject("POST", original + "/messages", msg, "invalid_reference", 422)
    edit = dict(expected_input_revision=1, base_preview_id=p["id"], goal="replace")
    client.reject("POST", original + "/attempts", edit, "invalid_reference", 422)
    for base in (None, p["id"]):
        client.reject("POST", path + "/attempts", dict(edit, base_preview_id=base), "frozen_step")
    client.reject("POST", path + "/parameter-edits",
                  dict(expected_input_revision=1, base_preview_id=p["id"],
                       parameter=dict(parameter_id="recess_depth_mm", value=2.4)),
                  "parameters_unsupported", 422)

    client.stop(client.api)
    client.start_api()
    if chromium:
        browser_replay(client, chromium, pid, before, sid, p, brep["sha256"])
    assert get(preview + "/annotations") == [note]
    assert get(f"/v1/previews/{archived['id']}/annotations") == []
    assert get(path + "/messages") == [saved]
    reopened = get(members + "/" + sid)
    assert reopened["origin"] == origin
    if "step_import" in row:
        assert reopened["step_import"] == row["step_import"]
        assert get(f"/v1/projects/{pid}/step-sessions/{submission}") == row["step_import"]
    assert get(preview) == p and inventory(get(preview)) == assets
    assert request("POST", preview + "/cad-review", query) == answer
    assert [get(original + suffix) for suffix in ("", "/events", "/previews", "/messages")] == previous
    assert inventory(get(original + "/previews")[0]) == old_assets
    assert counts(client) == after
    print("PASS restart, original session and all", len(old_assets), "assets unchanged", archived["source_commit_id"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    parser.add_argument("--chromium", help="Also verify selection, GLB and endpoint replay after reload")
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    client = http_contract.HttpContract(methodName="runTest")
    client.api_args = ("--cad-python", sys.executable, "--single-worker", "--web-dir", str(http_contract.ROOT / "web/dist"))
    client.request_timeout = 40
    native_rejections()
    try:
        client.setUp()
        verify(client, args.chromium)
    finally:
        client.doCleanups()

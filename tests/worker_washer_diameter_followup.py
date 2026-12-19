"""Send a new local diameter command while a historical thickness question is open.

python3 -B tests/worker_washer_diameter_followup.py target/debug web/dist /usr/bin/chromium
"""
import json
import math
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from first_project_parameters_browser import open_history
from message_source_dialogue_browser import assert_dispatch, composer_send, download_archive, source_context
from project_sessions_http import snapshots, submit
from single_host_deployment import record_web_crypto
from worker_claim_recovery import local_page, worker
from worker_model_job_browser import unlock
from worker_provider_followup import A, CREATE, jobs, loopback
from worker_provider_parameter import COMPLETE, settled
from worker_provider_recovery import api, message


ASK = "想调整厚度"
COMMAND = "把孔径改为 8.8 mm"


def fixture(data, *_):
    if data["text"] == COMPLETE:
        return CREATE
    if data["text"] == ASK:
        return dict(ask=dict(need="source_washer_thickness"))
    return "no_action"


def verify_child(page, tmp, old, child, source):
    import cadquery as cq

    parent, commit = old["source_commit_id"], child["source_commit_id"]
    assert child["base_preview_id"] == old["id"] and source["parent_commit_id"] == parent
    repo = tmp / "data/model-sources" / (child["model_uid"] + ".git")
    parents = subprocess.check_output(["git", "-C", repo, "rev-list", "--parents", "-1", commit], text=True)
    assert parents.split() == [commit, parent]
    assert child["parameters"] == dict(old["parameters"], hole_diameter_mm=8.8)
    assets, files = download_archive(page, child)
    diff = json.loads(files["diff/diff.json"])
    assert diff["before"] == old["cad_identity"] and diff["after"] == child["cad_identity"]
    change, = diff["changes"]
    removed = math.pi * (4.4**2 - 4**2) * 4
    assert change["regions"]["added"] is None
    assert math.isclose(change["regions"]["removed"]["volume_mm3"], removed, abs_tol=1e-7)

    def read_brep(name, volume):
        brep = tmp / "readback.brep"
        brep.write_bytes(files[name])
        shape = cq.Shape.importBrep(str(brep))
        assert shape.isValid() and len(shape.Solids()) == 1
        assert math.isclose(shape.Volume(), volume, abs_tol=1e-7)
        return shape

    read_brep("diff/removed/model.brep", removed)
    shape = read_brep("model.brep", (40**2 - math.pi * 4.4**2) * 4)
    wall, = [face for face in shape.Faces() if face.geomType() == "CYLINDER"]
    assert math.isclose(wall._geomAdaptor().Radius(), 4.4) and math.hypot(wall.Center().x, wall.Center().y) < 1e-6
    box = shape.BoundingBox()
    assert all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip((box.xlen, box.ylen, box.zlen), (40, 40, 4)))
    print("PASS", parent, "->", commit, "40 x 40 x 4 Ø8.8", removed, "mm³ removed, BREP",
          assets["model.brep"]["sha256"], flush=True)


def check(browser, bins, web, tmp, unlocked):
    with loopback(tmp, fixture) as (endpoint, calls, _, _), api(bins, web, tmp, endpoint + A) as (_, get, url), \
            worker(bins, tmp, url) as proc:
        sid = get("/v1/projects", submit(start=dict(kind="blank")), 201)["default_session_id"]
        root = "/v1/sessions/" + sid
        path = root + "/messages"
        first = get(path, message(COMPLETE), 201)["source_dispatch"]["attempt_id"]
        settled(proc, tmp, first)
        old, = get(root + "/previews")
        body = submit(text="把孔径改为 10.2 mm", attachments=[], source_context=source_context(old, 1))
        second = assert_dispatch(get(path, body, 201), old)
        settled(proc, tmp, second)
        frozen = snapshots(get, sid)
        _, (latest, _) = frozen
        assert old["source_commit_id"] != latest["source_commit_id"]
        assert old["parameters"]["hole_diameter_mm"] == 8 and latest["parameters"]["hole_diameter_mm"] == 10.2

        page = local_page(browser, url)
        record_web_crypto(page.context)
        page.goto("/?session=" + sid)
        unlock(page, tmp)
        open_history(page, old)
        prompt, asked = composer_send(page, sid, ASK)
        question = assert_dispatch(asked, old)
        need = get("/v1/attempts/" + question)["source_dialogue"]["clarification"]
        assert need["need"] == "source_washer_thickness"
        expect(page.locator(".conversation-reply").last).to_contain_text(need["message"])
        if not unlocked:
            page.reload()
            open_history(page, old)
        context = source_context(old, 3, question)
        wrong_access = submit(text=COMMAND, attachments=[], source_context=context)
        for headers, status, code in [
            ({"x-workbench-access": "invalid"}, 403, "provider_locked"),
            ({"x-provider-version": "stale"}, 409, "provider_changed"),
        ]:
            assert get(path, wrong_access, status, extra=headers)["error"]["code"] == code
        for change, status, code in [
            (dict(source_commit_id=latest["source_commit_id"]), 422, "source_target_mismatch"),
            (source_context(latest, 3, question), 409, "source_clarification_stale"),
            (dict(expected_input_revision=2), 409, "revision_conflict"),
        ]:
            wrong = submit(text=COMMAND, attachments=[], source_context={**context, **change})
            assert get(path, wrong, status)["error"]["code"] == code
        if not unlocked:
            # Answers and incomplete requests cannot switch the pending parameter.
            for text in ("8.8 mm", "8.8", "把孔径改大一点", "孔径改为 mm", "孔径改为 8..8 mm",
                         "孔径改为 8.8 mm，厚度改为 5 mm"):
                body = submit(text=text, attachments=[], source_context=context)
                saved = page.request.post(path, data=body)
                assert saved.status == 201 and saved.json()["source_dispatch"] == dict(status="no_action")
                assert get(path, body) == saved.json()
        assert get(root)["current_attempt_id"] == question and len(jobs(tmp)) == 2
        assert [data["text"] for _, data in calls] == [COMPLETE, ASK]

        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith(path)) as sent:
            payload, receipt = composer_send(page, sid, COMMAND)
        for header in ("x-provider-version", "x-workbench-access"):
            assert (header in sent.value.headers) == unlocked
        assert payload["source_context"] == context == receipt["source_context"]
        aid = assert_dispatch(receipt, old)
        assert "decision" not in receipt["source_dispatch"] and len(calls) == 2
        assert get(path, payload) == receipt
        settled(proc, tmp, aid)
        assert get(path, prompt) == asked and get(path, payload) == receipt
        assert get(path, dict(payload, text="把孔径改为 9 mm"), 409)["error"]["code"] == "submission_conflict"
        stale = submit(text=COMMAND, attachments=[], source_context=source_context(old, 4, question))
        assert get(path, stale, 409)["error"]["code"] == "source_clarification_stale"
        assert len(calls) == 2 and set(jobs(tmp)) == {
            (first, "initial_square_washer", "settled"), (second, "washer_hole", "settled"),
            (aid, "washer_hole", "settled"),
        }
        after = snapshots(get, sid)
        assert after[:-1] == frozen
        child, source = after[-1]
        assert child["attempt_id"] == aid and get(root)["current_preview_id"] == child["id"]
        print("PASS unlocked", unlocked, "zero edit calls, one job", aid, flush=True)
        verify_child(page, tmp, old, child, source)
        page.close()


if __name__ == "__main__":
    bins, web, chromium = (Path(arg).resolve() for arg in sys.argv[1:])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--disable-background-networking", "--disable-sync"])
        for unlocked in (False, True):
            with TemporaryDirectory(prefix="washer-followup-") as directory:
                check(browser, bins, web, Path(directory).resolve(), unlocked)
        browser.close()

"""Manual parameter request replay with the real API and a temporary public B archive.

python3 -B tests/worker_parameter_receipts.py target/debug web/dist
"""
from pathlib import Path
import json
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from project_sessions_http import ROOT, api, race, submit
from worker_claim_recovery import jobs


def check(bins, web, tmp):
    options = ("--single-worker", "--web-dir", web, "--cad-python", sys.executable)
    data = tmp / "data"
    with api(bins, data, *options) as (get, url):
        catalog = tmp / "catalog.json"
        subprocess.run([sys.executable, ROOT / "web/scripts/seed-review.py", "--create-project", "--api", url,
                        "--bin-dir", bins, "--registry", catalog], check=True, stdout=subprocess.DEVNULL)
        sid = json.loads(catalog.read_bytes())["sessions"][0]["id"]
        root = "/v1/sessions/" + sid
        edits = root + "/parameter-edits"
        before = get(root)
        baseline = get(root + "/events")
        values = dict(parameter_id="recess_depth_mm", value=2.4)
        body = submit(expected_input_revision=before["input_revision"], base_preview_id=before["current_preview_id"],
                      parameter=values)
        for invalid in (None, 123, "", "invalid", "ABCDEF12-3456-4789-9012-123456789012",
                        "00000000-0000-0000-0000-000000000000"):
            assert get(edits, dict(body, submission_id=invalid), 422)["error"]["code"] == "bad_input"
        for invalid in (dict(body, attempt_id=sid), dict(body, parameter=dict(values, extra=1))):
            assert get(edits, invalid, 422)["error"]["code"] == "bad_input"
        workspaces = set((data / "workspaces" / sid).iterdir())
        with sqlite3.connect(data / "state.sqlite3") as db:
            db.execute("""CREATE TRIGGER break_binding BEFORE UPDATE ON events
                          WHEN NEW.kind='attempt_started' AND json_extract(NEW.payload,'$.submission_id') IS NOT NULL
                          BEGIN SELECT RAISE(ABORT, 'test receipt rollback'); END;""")
            assert get(edits, body, 500)["error"]["code"] == "internal_error"
            db.execute("DROP TRIGGER break_binding")
        assert get(root) == before and get(root + "/events") == baseline and not jobs(tmp)
        assert set((data / "workspaces" / sid).iterdir()) == workspaces
        print("PASS reject malformed UUID and unknown fields, roll back binding failure with no workspace or job")
        results = race(get, [(edits, body)] * 8)
        code, accepted = results[-1]
        assert code == 201 and results[:-1] == [(200, accepted)] * 7
        aid = accepted["id"]
        assert jobs(tmp) == [(aid, "queued")]
        event = accepted["acceptance_event"]
        assert get(root + "/events") == baseline + [event]
        assert event["payload"]["submission_id"] == accepted["submission_id"] == body["submission_id"]
        assert get("/v1/attempts/" + aid)["submission_id"] == accepted["submission_id"]
        for changed in (dict(parameter=dict(values, value=2.41)), dict(parameter=dict(values, parameter_id="x")),
                        dict(base_preview_id=sid), dict(expected_input_revision=3)):
            assert get(edits, {**body, **changed}, 409)["error"]["code"] == "submission_conflict"
        assert get(edits.replace(sid, str(uuid4())), body, 409)["error"]["code"] == "submission_conflict"
        assert get(edits, dict(body, submission_id=str(uuid4())), 409)["error"]["code"] == "worker_job_pending"
        assert jobs(tmp) == [(aid, "queued")]
        stop = f"{root}/attempts/{aid}/stop"
        cancelled = get(stop, dict(input_revision=3))
        assert cancelled["status"] == "cancelled" and get(edits, body) == accepted
        print("PASS one 201 + seven 200, changed bindings rejected, queued once, cancellation replay", aid)

    with api(bins, data, *options) as (get, _):
        next_body = dict(body, expected_input_revision=3, submission_id=str(uuid4()))
        following = get(edits, next_body, 201)
        late = get(root + "/events")
        assert get(edits, body) == accepted and get(edits, next_body) == following
        assert get(root + "/events") == late and get(root)["current_attempt_id"] == following["id"]
        assert get("/v1/attempts/" + aid)["worker_job"]["phase"] == "cancelled"
        assert get(stop, dict(input_revision=3)) == cancelled
        assert jobs(tmp) == [(aid, "settled"), (following["id"], "queued")]
        get(f"{root}/attempts/{following['id']}/stop", dict(input_revision=4))
        legacy = {k: v for k, v in body.items() if k != "submission_id"}
        assert get(edits, legacy, 409)["error"]["code"] == "revision_conflict"
        print("PASS restart, old receipt does not affect successor", following["id"], "legacy revision check")


if __name__ == "__main__":
    with TemporaryDirectory() as work:
        check(*(Path(arg).resolve() for arg in sys.argv[1:]), Path(work))

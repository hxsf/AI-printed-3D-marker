"""Race queued model withdrawal against the real single-worker API on loopback.

Run python3 -B tests/worker_model_job_http.py target/debug web/dist
"""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from cad_snapshot_contract import bundle
from fixtures.initial_project_decision import COMPLETE
from project_sessions_http import ROOT, api, race, snapshots, submit
from worker_provider_recovery import message

CLAIM = "/v1/worker/jobs/claim"
DENIED = "worker_job_not_queued"


def blank(get):
    row = get("/v1/projects", submit(start=dict(kind="blank")), 201)
    return row["default_session_id"], f"/v1/projects/{row['project_id']}/sessions"


def phase(get, sid, aid, expected):
    public = {"phase": expected, "can_stop": expected == "queued"}
    attempt = get("/v1/attempts/" + aid)
    session = get("/v1/sessions/" + sid)
    assert session["current_attempt_id"] == aid and attempt["session_id"] == sid
    assert attempt["worker_job"] == session["worker_job"] == public
    assert "worker_id" not in attempt and "journal_id" not in attempt
    return attempt


def check(get, tmp):
    sid, members = blank(get)
    sibling = get(members, submit(), 201)["session_id"]
    root, other = "/v1/sessions/" + sid, "/v1/sessions/" + sibling
    body = message(COMPLETE)
    original = get(root + "/messages", body, 201)
    aid = original["source_dispatch"]["attempt_id"]
    stop = f"{root}/attempts/{aid}/stop"
    revision = dict(input_revision=1)
    before = phase(get, sid, aid, "queued")
    initial = get(root + "/events")

    def invalid():
        for path, payload, status, code in (
            (stop.replace(sid, sibling), revision, 422, "invalid_reference"),
            (stop.replace(aid, str(uuid4())), revision, 404, "not_found"),
            (stop, {}, 422, "bad_input"),
            (stop, [1], 422, "bad_input"),
            (stop, dict(input_revision="1"), 422, "bad_input"),
            (stop, dict(input_revision=True), 422, "bad_input"),
            (stop, dict(input_revision=0), 409, "stale_attempt"),
            (stop, dict(input_revision=2), 409, "stale_attempt"),
            (stop, dict(revision, force=True), 422, "bad_input"),
        ):
            assert get(path, payload, status)["error"]["code"] == code

    invalid()
    assert get(other + "/messages", message(COMPLETE), 409)["error"]["active_session_id"] == sid
    # Force the last insert in the disposable store to fail: no partial release or event.
    with sqlite3.connect(tmp / "state.sqlite3") as db:
        db.execute("""CREATE TRIGGER fail_stop BEFORE INSERT ON events WHEN NEW.kind='attempt_finished'
                      BEGIN SELECT RAISE(ABORT, 'test cancellation rollback'); END;""")
        assert get(stop, revision, 500)["error"]["code"] == "internal_error"
        db.execute("DROP TRIGGER fail_stop")
    assert phase(get, sid, aid, "queued") == before and get(root + "/events") == initial
    assert get(members)["active_session_id"] == sid and get(other + "/messages") == []

    receipts = race(get, [(stop, revision)] * 6)
    code, saved = receipts[0]
    assert code == 200 and receipts == [(code, saved)] * 6
    visible, terminal = get(root + "/events?after=" + str(initial[-1]["id"]))
    assert saved == dict(revision, session_id=sid, attempt_id=aid, status="cancelled", event_id=visible["id"])
    assert visible["payload"]["code"] == "worker_job_cancelled" and "已取消排队" in visible["payload"]["message"]
    assert terminal["kind"] == "attempt_finished" and terminal["payload"]["outcome"] == "cancelled"
    stopped = phase(get, sid, aid, "cancelled")
    assert stopped["state"] == "failed" and stopped["checkpoint"] == before["checkpoint"]
    assert get(root)["state"] == "idle" and get(members)["active_session_id"] is None
    assert get(root + "/messages", body) == original and get(root + "/messages") == [original]
    assert get(root + "/previews") == []

    successor = get(other + "/messages", message(COMPLETE), 201)["source_dispatch"]["attempt_id"]
    snapshot = [get(base + "/events") for base in (root, other)]
    invalid()
    assert get(stop, revision) == saved
    assert get(members)["active_session_id"] == sibling
    for path, fields in (
        ("events", dict(stage="cad_build", message="late")),
        ("checkpoint", dict(checkpoint=dict(late=True))),
        ("finish", dict(outcome="failed")),
        ("resume", {}),
        ("previews", dict(snapshot=bundle(), complete=True)),
    ):
        assert get(f"/v1/attempts/{aid}/{path}", dict(revision, **fields), 409)["error"]["code"] == "stale_attempt"
    assert get(root + "/previews") == [] and [get(base + "/events") for base in (root, other)] == snapshot
    assert get("/v1/attempts/" + aid) == stopped and phase(get, sibling, successor, "queued")
    print("PASS exact binding, atomic rollback, 6 duplicate stops, sibling admission and late writes fenced")
    return stop, saved, sibling, successor


def races(get, stop, saved, sid, aid):
    root = "/v1/sessions/" + sid
    owner = {"worker_id": str(uuid4())}
    assert get(stop, dict(input_revision=1)) == saved
    phase(get, sid, aid, "queued")
    assert get(CLAIM, owner)["job"]["id"] == aid
    phase(get, sid, aid, "reserved")
    # Cancelling behind another project's reservation must leave the one
    # global slot and the original owner's journal handshake untouched.
    other, members = blank(get)
    background = "/v1/sessions/" + other
    waiting = get(background + "/messages", message(COMPLETE), 201)["source_dispatch"]["attempt_id"]
    phase(get, other, waiting, "queued")
    get(f"{background}/attempts/{waiting}/stop", dict(input_revision=1))
    assert get(members)["active_session_id"] is None
    assert get(CLAIM, owner)["job"]["id"] == aid
    phase(get, sid, aid, "reserved")
    tally = {"withdrawn": 0, "reserved": 0}
    for revision in range(1, 13):
        if revision > 1:
            msg = get(root + "/messages", message(COMPLETE, revision - 1), 201)
            aid = msg["source_dispatch"]["attempt_id"]
        cancel = f"{root}/attempts/{aid}/stop"
        data = dict(input_revision=revision)
        claim = f"/v1/worker/jobs/{aid}"
        confirm = dict(owner, **data, journal_id=str(uuid4()))
        # The initial reservation forces the claim-first ordering. Race fresh
        # jobs from an empty slot and a third client attempting confirmation.
        calls = [(cancel, data), (CLAIM, owner), (claim + "/confirm", confirm)]
        results = race(get, calls if revision % 2 else calls[::-1])
        reservation, = [value["job"] for status, value in results if "resumed" in value and status == 200]
        if reservation is None:
            tally["withdrawn"] += 1
            assert [status for status, _ in results] == [200, 200, 409]
            assert any(row.get("status") == "cancelled" for _, row in results)
            assert results[-1][1]["error"]["code"] == "worker_owner_mismatch"
            phase(get, sid, aid, "cancelled")
            assert get(claim + "/complete", dict(owner, **data), 409)["error"]["code"] == "worker_owner_mismatch"
            continue
        tally["reserved"] += 1
        assert reservation["id"] == aid
        assert any(code == 409 and result["error"]["code"] == DENIED for code, result in results)
        assert not any(row.get("status") == "cancelled" for _, row in results)
        # A reservation alone is sufficient to forbid cancellation, including
        # while the original journal is obtaining or replaying its grant.
        granted, denied = race(get, [(cancel, data), (claim + "/confirm", confirm)])
        assert granted[0] == 200 and granted[1]["journal_id"] == confirm["journal_id"]
        assert denied[0] == 409 and denied[1]["error"]["code"] == DENIED
        phase(get, sid, aid, "authorized")
        assert get(claim + "/complete", dict(owner, **data), 409)["error"]["code"] == "worker_job_running"
        assert get(CLAIM, owner)["job"]["id"] == aid
        get(f"/v1/attempts/{aid}/finish", dict(data, outcome="failed"))
        phase(get, sid, aid, "settling")
        assert get(cancel, data, 409)["error"]["code"] == "stale_attempt"
        get(claim + "/complete", dict(owner, **data))
        phase(get, sid, aid, "failed")
        assert get(cancel, data, 409)["error"]["code"] == "stale_attempt"
    assert get(CLAIM, owner)["job"] is None
    assert len([e for e in get(root + "/events") if e["payload"].get("code") == "worker_job_cancelled"]) == tally["withdrawn"]
    print("PASS restart and /claim, /confirm, /stop races", tally)


def boundaries(get, url, bins, tmp):
    sid, members = blank(get)
    root = "/v1/sessions/" + sid
    generic = get(root + "/attempts", dict(goal="fixture", expected_input_revision=0), 201)
    assert get(f"{root}/attempts/{generic['id']}/stop", dict(input_revision=1), 409)["error"]["code"] == DENIED
    assert get("/v1/attempts/" + generic["id"])["state"] == "running"
    assert "worker_job" not in get(root)
    get(f"/v1/attempts/{generic['id']}/finish", dict(input_revision=1, outcome="failed"))
    step_path = members.removesuffix("/sessions") + "/step-sessions/" + str(uuid4())
    data = (ROOT / "artifacts/cad-sample/b-counterbore/model.step").read_bytes()
    put = Request(url + step_path, data, {"Content-Type": "model/step"}, method="PUT")
    with build_opener(ProxyHandler({})).open(put, timeout=10) as response:
        step = json.load(response)
    assert step["state"] == "queued"
    path = f"/v1/sessions/{step['session_id']}/attempts/{step['attempt_id']}/stop"
    assert get(path, dict(input_revision=1), 409)["error"]["code"] == DENIED
    assert "worker_job" not in get("/v1/attempts/" + step["attempt_id"])
    assert get(step_path) == step
    with build_opener(ProxyHandler({})).open(Request(url + step_path, method="DELETE"), timeout=10) as response:
        assert json.load(response)["state"] == "cancelled"

    catalog = tmp / "catalog.json"
    subprocess.run([sys.executable, ROOT / "web/scripts/seed-review.py", "--create-project", "--api", url,
                    "--bin-dir", bins, "--registry", catalog], check=True, stdout=subprocess.DEVNULL)
    sid = json.loads(catalog.read_bytes())["sessions"][0]["id"]
    root = "/v1/sessions/" + sid
    archived = snapshots(get, sid)
    base = archived[-1][0]["id"]
    edit = get(root + "/parameter-edits", dict(expected_input_revision=2, base_preview_id=base,
               parameter=dict(parameter_id="recess_depth_mm", value=2.4)), 201)
    phase(get, sid, edit["id"], "queued")
    get(f"{root}/attempts/{edit['id']}/stop", dict(input_revision=3))
    phase(get, sid, edit["id"], "cancelled")
    assert "孔深 2.4 mm" in get(root + "/events")[-2]["payload"]["message"]
    assert snapshots(get, sid) == archived and get(root)["current_preview_id"] == base
    print("PASS generic attempt and STEP excluded, manual B cancellation retained both published archives")


if __name__ == "__main__":
    binaries, web_dir = [Path(arg).resolve() for arg in sys.argv[1:]]
    options = ("--single-worker", "--web-dir", web_dir, "--cad-python", sys.executable,
               "--worker-initial-project-decision", ROOT / "tests/fixtures/initial_project_decision.py")
    with TemporaryDirectory(prefix="model-job-") as folder:
        data_dir = Path(folder) / "data"
        with api(binaries, data_dir, *options) as (request, _):
            replay = check(request, data_dir)
        with api(binaries, data_dir, *options) as (request, origin):
            races(request, *replay)
            boundaries(request, origin, binaries, Path(folder))

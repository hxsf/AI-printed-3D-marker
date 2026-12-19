"""One project, one API and one Worker from a refused first plan to a historical edit.

python3 -B tests/worker_washer_journey_http.py target/debug web/dist
"""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from urllib.request import ProxyHandler, Request, build_opener

from message_source_dialogue_browser import source_context
from project_sessions_http import snapshots, submit
from worker_claim_recovery import events, worker
from worker_provider_dimensions_http import check_shape
from worker_provider_followup import A, ASK, CREATE, SIDE, jobs, loopback
from worker_provider_parameter import settled
from worker_provider_recovery import api, message


WRONG = "做个边长40毫米、厚5毫米、中心开8毫米通孔的方垫片"
HEIGHT, BORE = "厚 5 毫米", "9.25"
CHANGE = "想调整厚度"
DIMS = dict(side_mm=40, thickness_mm=5, hole_diameter_mm=9.25)


def model(data, *_):
    return {
        WRONG: CREATE,  # Valid geometry, but the returned thickness is 4 mm.
        SIDE: ASK,
        HEIGHT: ASK,
        BORE: dict(create=dict(dimensions=DIMS)),
        CHANGE: dict(ask=dict(need="source_washer_thickness")),
        "8.8 mm": dict(edit=dict(parameter_id="hole_diameter_mm", value=8.8)),
    }.get(data["text"], "no_action")


def check(bins, web, tmp):
    with loopback(tmp, model) as (endpoint, calls, _, _), api(bins, web, tmp, endpoint + A) as (_, get, url), \
            worker(bins, tmp, url) as proc:
        project = get("/v1/projects", submit(start=dict(kind="blank")), 201)
        sid = project["default_session_id"]
        root = "/v1/sessions/" + sid
        path = root + "/messages"
        records = []

        def send(text, *, base=None, question=None, local=False):
            revision = get(root)["input_revision"]
            body = message(text, revision)
            if base:
                body["source_context"] = source_context(base, revision, question)
            elif question:
                body["source_context"]["clarification_of"] = question
            receipt = get(path, body, 201)
            records.append((body, receipt))
            dispatch = receipt["source_dispatch"]
            assert dispatch["status"] == "accepted"
            if local:
                assert "decision" not in dispatch
            elif base:
                assert dispatch["decision"] == "provider_parameter"
            return dispatch["attempt_id"]

        def attempt(aid):
            return get("/v1/attempts/" + aid)

        failed = send(WRONG)
        row = attempt(failed)
        assert row["state"] == "failed" and row["checkpoint"] is None and "worker_job" not in row
        assert any("模型尺寸与消息不一致" in e["payload"].get("message", "")
                   for e in get(root + "/events") if e["attempt_id"] == failed)
        assert get("/v1/projects/" + project["project_id"] + "/sessions")["active_session_id"] is None
        assert get(path, records[0][0]) == records[0][1] and len(calls) == 1
        q1 = send(SIDE)
        q2 = send(HEIGHT, question=q1)
        assert all(attempt(q)["state"] == "awaiting_input" for q in (q1, q2))
        assert not jobs(tmp) and not snapshots(get, sid)
        assert not [e for e in events(tmp) if e["event"] == "cad_started"]
        print("PASS wrong thickness and pending questions, zero CAD", flush=True)

        first = send(BORE, question=q2)
        context = calls[-1][1]["clarification"]
        assert context["earlier_text"] == SIDE and context["text"] == HEIGHT
        settled(proc, tmp, first)
        (old, source), = snapshots(get, sid)
        assert old["attempt_id"] == first and source["parent_commit_id"] is None
        check_shape(tmp, get, old, DIMS)
        current = send("把孔径改为 10.2 mm", base=old, local=True)
        settled(proc, tmp, current)
        frozen = snapshots(get, sid)
        assert len(frozen) == 2
        latest, latest_source = frozen[-1]
        assert latest_source["parent_commit_id"] == old["source_commit_id"]
        assert latest["attempt_id"] == current and get(root)["current_preview_id"] == latest["id"]
        check_shape(tmp, get, latest, dict(DIMS, hole_diameter_mm=10.2))

        # An unlocked reply remains a thickness answer even if the provider picks the hole.
        prior = send(CHANGE, base=old)
        assert attempt(prior)["source_dialogue"]["clarification"]["need"] == "source_washer_thickness"
        rejected = attempt(send("8.8 mm", base=old, question=prior))
        assert rejected["state"] == "failed" and "worker_job" not in rejected
        assert calls[-1][1]["clarification"]["text"] == CHANGE and len(jobs(tmp)) == 2

        question = send(CHANGE, base=old)
        assert attempt(question)["source_dialogue"]["clarification"]["need"] == "source_washer_thickness"
        expected = [WRONG, SIDE, HEIGHT, BORE, CHANGE, "8.8 mm", CHANGE]
        assert [d["text"] for _, d in calls] == expected
        declared = {p["id"]: p["value"] for p in calls[-1][1]["parameters"]}
        assert declared == dict(hole_diameter_mm=9.25, thickness_mm=5)
        # A locked tab sends no provider headers. This reply cannot change the hole.
        ctx = source_context(old, get(root)["input_revision"], question)
        bare = submit(text="8.8 mm", attachments=[], source_context=ctx)
        req = Request(url + path, json.dumps(bare).encode(), {"Content-Type": "application/json"})
        with build_opener(ProxyHandler({})).open(req, timeout=15) as response:
            saved = json.load(response)
            assert response.status == 201 and saved["source_dispatch"] == dict(status="no_action")
        records.append((bare, saved))
        assert get(root)["current_attempt_id"] == question and attempt(question)["state"] == "awaiting_input"
        assert len(jobs(tmp)) == 2 and len(calls) == len(expected)

        # Same question and same value, this time explicitly naming the diameter in an unlocked tab.
        edit = send("把孔径改为 8.8 mm", base=old, question=question, local=True)
        assert records[-1][0]["source_context"] == ctx
        settled(proc, tmp, edit)
        for body, receipt in records:
            assert get(path, body) == receipt
        assert len(calls) == len(expected) and get(path) == [receipt for _, receipt in records]
        assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == [first, current, edit]
        assert set(jobs(tmp)) == {(first, "initial_square_washer", "settled"),
                                  (current, "washer_hole", "settled"), (edit, "washer_hole", "settled")}
        after = snapshots(get, sid)
        assert after[:-1] == frozen
        child, version = after[-1]
        assert child["attempt_id"] == edit and get(root)["current_preview_id"] == child["id"]
        assert child["base_preview_id"] == old["id"] and version["parent_commit_id"] == old["source_commit_id"]
        check_shape(tmp, get, child, dict(DIMS, hole_diameter_mm=8.8))
        print("PASS", len(records), "submissions replayed,", len(calls), "HTTPS calls,",
              "3 CAD starts, two original archives unchanged")

    with api(bins, web, tmp) as (_, get, _):
        assert snapshots(get, sid) == after and get(path) == [receipt for _, receipt in records]
        assert get(root)["current_preview_id"] == child["id"]
        print("PASS API restart with Worker stopped, all three archives and receipts unchanged")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="washer-journey-") as directory:
        check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(directory).resolve())

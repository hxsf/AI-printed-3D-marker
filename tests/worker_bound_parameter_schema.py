"""Selected archive -> bound reply via loopback HTTPS -> production Worker and BREP.

Run python3 -B tests/worker_bound_parameter_schema.py target/debug web/dist
with the dependencies of worker_provider_parameter.py. No browser is started.
"""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from project_sessions_http import snapshots, submit
from worker_claim_recovery import events, jobs, worker
from worker_provider_dimensions_http import check_shape
from worker_provider_followup import A, CREATE, DIMENSIONS, loopback
from worker_provider_parameter import COMPLETE, settled
from worker_provider_recovery import api, message


THICKNESS = dict(ask=dict(need="source_washer_thickness"))
GENERAL = dict(ask=dict(need="source_washer_parameter"))


def edit(value, parameter="thickness_mm"):
    return dict(edit=dict(parameter_id=parameter, value=value))


def adjust(amount, parameter="thickness_mm", current=4, operation="increase"):
    return dict(adjust=dict(parameter_id=parameter, operation=operation, current_value=current,
                            unit="mm", amount=amount))


def check(bins, web, tmp):
    schemas = []

    def model(data, schema, *_):
        # Deliberately allow replies outside the advertised schema.
        schemas.append(schema)
        return reply

    with loopback(tmp, model) as (endpoint, calls, _, _), \
            api(bins, web, tmp, endpoint + A) as (_, get, url), worker(bins, tmp, url) as proc:
        sid = get("/v1/projects", submit(start=dict(kind="blank")), 201)["default_session_id"]
        root = "/v1/sessions/" + sid
        path = root + "/messages"
        reply = old = None
        builds = []

        def send(text, decision, state, prior=None, *, narrow=False):
            nonlocal reply
            reply = decision
            data = message(text, get(root)["input_revision"])
            if old:
                data["source_context"].update(base_preview_id=old["id"], source_commit_id=old["source_commit_id"])
            if prior:
                data["source_context"]["clarification_of"] = prior["id"]
            count, before = len(calls), jobs(tmp)
            receipt = get(path, data, 201)
            assert get(path, data) == receipt and len(calls) == count + (decision is not None)
            aid = receipt["source_dispatch"]["attempt_id"]
            row = get("/v1/attempts/" + aid)
            if old and decision is not None:
                sent = calls[-1][1]
                assert sent["text"] == text and sent["parameters"] == declared
                choices = schemas[-1]["properties"]["decision"]["anyOf"]
                actions = {k: v for c in choices for k, v in c.get("properties", {}).items()}
                assert dict(type="string", enum=["no_action"]) in choices
                assert actions["ask"]["properties"]["need"]["enum"] == [
                    "source_washer_parameter", "source_washer_thickness"]
                ids = [p["id"] for p in declared]
                if narrow:
                    assert set(actions) == {"edit", "ask"}
                    assert sent["clarification"]["question"] == prior["source_dialogue"]["clarification"]["message"]
                    ids = ["thickness_mm"]
                else:
                    assert set(actions) == {"edit", "adjust", "ask"}
                    assert actions["adjust"]["properties"]["parameter_id"]["enum"] == ids
                assert actions["edit"]["properties"]["parameter_id"]["enum"] == ids
            if state == "build":
                settled(proc, tmp, aid)
                builds.append(aid)
            else:
                assert row["state"] == state and "worker_job" not in row and jobs(tmp) == before, row
            return row

        def question():
            return send("想调整厚度", THICKNESS, "awaiting_input")

        send(COMPLETE, CREATE, "build")
        old, = get(root + "/previews")
        declared = get(f"/v1/previews/{old['id']}/editable-parameters")["parameters"]
        assert len(declared) == 3 and {p["id"]: p["value"] for p in declared} == DIMENSIONS
        # A separate, named diameter request still takes the local route.
        send("把孔径改为 8.8 mm", None, "build", question())
        frozen = snapshots(get, sid)
        assert frozen[-1][0]["parameters"]["hole_diameter_mm"] == 8.8
        assert get(root)["current_preview_id"] != old["id"]

        # A bare thickness reply cannot be redirected to any other declared field.
        for parameter, current in DIMENSIONS.items():
            for operation in ["increase", "decrease"]:
                send("5 mm", adjust(5, parameter, current, operation), "failed", question(), narrow=True)
        for wrong in [edit(5, "hole_diameter_mm"), edit(6), dict(edit=dict(**edit(5)["edit"], path="model.py"))]:
            send("5 mm", wrong, "failed", question(), narrow=True)
        send("5.25 毫米。", "no_action", "completed", question(), narrow=True)
        general = send("5 mm", GENERAL, "awaiting_input", question(), narrow=True)
        send("5 mm", edit(5), "failed", general)
        assert snapshots(get, sid) == frozen

        def verify(aid, height):
            child, source = snapshots(get, sid)[-1]
            assert child["attempt_id"] == aid and child["base_preview_id"] == old["id"]
            assert source["parent_commit_id"] == old["source_commit_id"]
            check_shape(tmp, get, child, dict(DIMENSIONS, thickness_mm=height))

        verify(send("5 mm", edit(5), "build", question(), narrow=True)["id"], 5)
        verify(send("把厚度增加 1.25 mm", adjust(1.25), "build", question())["id"], 5.25)

        # Ambiguous prose must still pass through explicit proposal confirmation.
        plan = send("按装配需要多留 1.75 mm", adjust(1.75), "awaiting_input")
        proposal = plan["parameter_proposal"]
        confirm = f"{root}/attempts/{plan['id']}/confirm-parameter"
        body = submit(proposal_id=proposal["proposal_id"], expected_input_revision=proposal["plan"]["input_revision"],
                      base_preview_id=old["id"], source_commit_id=old["source_commit_id"])
        count = len(calls)
        receipt = get(confirm, body, 201)
        assert get(confirm, body) == receipt and len(calls) == count
        builds.append(receipt["attempt_id"])
        settled(proc, tmp, builds[-1])
        verify(builds[-1], 5.75)
        assert snapshots(get, sid)[:2] == frozen
        assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == builds
        assert jobs(tmp) == [(aid, "settled") for aid in builds]
        print("PASS", len(calls), "HTTPS requests,", len(builds), "CAD starts, originals unchanged")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        check(*(Path(arg).resolve() for arg in sys.argv[1:]), Path(directory))

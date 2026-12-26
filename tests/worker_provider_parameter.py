"""Production Chromium Send -> local HTTPS Responses -> single Worker -> verified CAD.

Run python3 -B tests/worker_provider_parameter.py target/debug web/dist /usr/bin/chromium
"""
from concurrent.futures import ThreadPoolExecutor
from http.client import RemoteDisconnected
import json
import math
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from cad_snapshot_contract import bundle
from first_project_parameters_browser import cad, open_history
from fixtures.initial_project_decision import COMPLETE
from message_source_dialogue_browser import assert_dispatch, composer_send, download_archive, wait_attempt
from project_sessions_http import snapshots, submit
from single_host_deployment import record_web_crypto
from worker_claim_recovery import events, jobs, local_page, wait, worker
from worker_provider_followup import A, B, CREATE, configure, loopback, project
from worker_provider_recovery import api


DIRECT = "把厚度改为 5 mm"
ASK = "这版用来装配，想调整一下厚度"
ANSWER = "5.5 mm"
EDIT = dict(edit=dict(parameter_id="thickness_mm", value=5))
BAD = {
    "未知项 5 mm": dict(edit=dict(parameter_id="length_mm", value=5)),
    "厚 31 mm": dict(edit=dict(parameter_id="thickness_mm", value=31)),
    "厚 5.001 mm": dict(edit=dict(parameter_id="thickness_mm", value=5.001)),
    "厚 4 mm": dict(edit=dict(parameter_id="thickness_mm", value=4)),
    "厚 5": EDIT,
    "厚 7 mm": EDIT,
    "厚 5 mm，孔 10 mm": EDIT,
    "脚本 5 mm": dict(edit=dict(**EDIT["edit"], path="model.py")),
    "位置参数 5 mm": dict(edit=["thickness_mm", 5]),
    "错误追问": dict(ask=dict(need="initial_project_dimensions")),
    "非法创建": CREATE,
}


def fixture(data, schema, waiting, release):
    text = data["text"]
    if text == COMPLETE:
        assert data == dict(text=COMPLETE, clarification=None)
        return CREATE
    assert set(data) == {"text", "clarification", "parameters"}
    choices = schema["properties"]["decision"]["anyOf"]
    patch = choices[0]["properties"]["edit"]
    assert not patch["additionalProperties"] and set(patch["required"]) == {"parameter_id", "value"}
    bound = text in (ANSWER, "6 mm") and data["clarification"] is not None
    targets = ["thickness_mm"] if bound else [p["id"] for p in data["parameters"]]
    assert patch["properties"]["parameter_id"]["enum"] == targets
    assert any("adjust" in c.get("properties", {}) for c in choices) == (not bound)
    assert all("create" not in c.get("properties", {}) for c in choices)
    if text == ASK:
        return dict(ask=dict(need="source_washer_thickness"))
    if text == ANSWER:
        return dict(edit=dict(parameter_id="thickness_mm", value=5.5))
    if text == "6 mm":
        return dict(edit=dict(parameter_id="hole_diameter_mm", value=6))
    if text in BAD:
        return BAD[text]
    if text == "迟到 5 mm":
        waiting.set()
        assert release.wait(12)
    return EDIT if text in (DIRECT, "迟到 5 mm") else "no_action"


def settled(proc, tmp, aid):
    wait(proc, lambda: (aid, "settled") in jobs(tmp) and any(
        e.get("attempt_id") == aid and e.get("event") == "job_settled" for e in events(tmp)), seconds=70)
    assert [e["event"] for e in events(tmp) if e.get("attempt_id") == aid] == [
        "cad_started", "cad_exited", "job_settled"]


def verify(tmp, get, page, original, before, child, height):
    import cadquery as cq

    assert child["base_preview_id"] == original["id"]
    assert child["parameters"] == dict(original["parameters"], thickness_mm=height)
    parent = original["source_commit_id"]
    commit = child["source_commit_id"]
    repo = tmp / "data/model-sources" / (child["model_uid"] + ".git")

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args]).decode().strip()

    source = get("/v1/previews/" + child["id"] + "/source-version")["source"]
    assert source["parent_commit_id"] == parent and source["source_commit_id"] == commit
    assert git("rev-parse", commit + "^") == parent
    assert git("diff", "--name-only", parent, commit, "--", "source/*.py") == "source/dimensions.py"
    assets, files = download_archive(page, child)
    for name in ("source/dimensions.py", "source/model.py", "source/editable_parameters.py"):
        assert files[name] == before[name].replace(b"THICKNESS_MM = 4\n", f"THICKNESS_MM = {height}\n".encode())
    diff = json.loads(files["diff/diff.json"])
    assert diff["before"] == original["cad_identity"] and diff["after"] == child["cad_identity"]
    change, = diff["changes"]
    added = change["regions"]["added"]
    area = 40 * 40 - math.pi * 4**2
    assert change["regions"]["removed"] is None
    assert math.isclose(added["volume_mm3"], area * (height - 4), abs_tol=1e-6)
    for name, depth in [("model.brep", height), ("diff/added/model.brep", height - 4)]:
        path = tmp / "check.brep"
        path.write_bytes(files[name])
        shape = cq.Shape.importBrep(str(path))
        assert shape.isValid() and len(shape.Solids()) == 1
        box = shape.BoundingBox()
        assert all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip((box.xlen, box.ylen, box.zlen), (40, 40, depth)))
        wall, = [face for face in shape.Faces() if face.geomType() == "CYLINDER"]
        assert math.isclose(wall._geomAdaptor().Radius(), 4) and math.hypot(wall.Center().x, wall.Center().y) < 1e-6
        assert math.isclose(shape.Volume(), area * depth, abs_tol=1e-6)
    print("PASS", parent, "->", commit, "40 x 40 x", height, "Ø8", added["volume_mm3"],
          "mm³ added, BREP", assets["model.brep"]["sha256"], flush=True)


def unsupported(get, tmp, calls):
    root = "/v1/sessions/" + get("/v1/sessions", {}, 201)["id"]
    aid = get(root + "/attempts", dict(expected_input_revision=0, base_preview_id=None, goal="public fixture"), 201)["id"]
    base = get(f"/v1/attempts/{aid}/previews", dict(input_revision=1, complete=True, snapshot=bundle()), 201)
    context = dict(expected_input_revision=1, base_preview_id=base["id"], source_commit_id=base["source_commit_id"])
    for text in ("把厚度改为 5 mm", "把孔径改为 8.8 mm"):
        body = submit(text=text, attachments=[], source_context=context)
        receipt = get(root + "/messages", body, 201)
        assert receipt["source_dispatch"] == dict(status="no_action") and get(root + "/messages", body) == receipt
    assert get(root)["input_revision"] == 1 and not calls and not jobs(tmp)
    print("PASS ordinary Send on public non-washer archives only saves the message", flush=True)


def online(page, tmp, get, proc, endpoint, calls, waiting, release):
    unsupported(get, tmp, calls)
    page.goto("/")
    sid, members = project(page)
    root = "/v1/sessions/" + sid
    path = root + "/messages"
    headers = configure(page, endpoint + A, (tmp / "fixture-access").read_text())
    for text in [COMPLETE, "把孔径改为 8.8 mm"]:
        payload, receipt = composer_send(page, sid, text)
        aid = receipt["source_dispatch"]["attempt_id"]
        settled(proc, tmp, aid)
        page.locator(".sent-message").filter(has_text=text).locator("button.preview-card").click(timeout=30_000)
        assert get(path, payload, extra=headers) == receipt
    originals = snapshots(get, sid)
    (old, _), (current, _) = originals
    assert old["parameters"]["hole_diameter_mm"] == 8 and current["parameters"]["hole_diameter_mm"] == 8.8
    assert len(calls) == 1 and len(jobs(tmp)) == 2
    open_history(page, old)
    archives = [download_archive(page, p)[1] for p in (old, current)]
    declared = get(f"/v1/previews/{old['id']}/editable-parameters")
    assert declared["manual_rebuild_available"] and len(declared["parameters"]) == 3
    assert {p["id"]: p["value"] for p in declared["parameters"]} == CREATE["create"]["dimensions"]
    assert get(root)["current_preview_id"] == current["id"]
    # A visible latest candidate alone must not stand in for a selected archive.
    unbound = submit(text=DIRECT, attachments=[], source_context=dict(
        expected_input_revision=get(root)["input_revision"], base_preview_id=None, source_commit_id=None))
    assert get(path, unbound, 201, extra=headers)["source_dispatch"] == dict(status="disabled")
    assert len(calls) == 1 and len(jobs(tmp)) == 2
    direct, done = composer_send(page, sid, DIRECT)
    aid = assert_dispatch(done, old)
    assert done["source_dispatch"]["decision"] == "provider_parameter"
    assert get(path, direct, extra=headers) == done
    assert calls[-1][1] == dict(text=DIRECT, parameters=declared["parameters"], clarification=None)
    goal = json.loads(get("/v1/attempts/" + aid)["goal"])
    assert goal["parameter"] == EDIT["edit"] and goal["source_commit_id"] == old["source_commit_id"]
    assert goal["edits"] == [dict(kind="replace", path="dimensions.py",
                                  before="THICKNESS_MM = 4\n", after="THICKNESS_MM = 5\n")]
    settled(proc, tmp, aid)
    assert get(path, direct, extra=headers) == done and len(calls) == 2 and len(jobs(tmp)) == 3
    first, second, child = get(root + "/previews")
    assert [download_archive(page, p)[1] for p in (first, second)] == archives
    assert child["attempt_id"] == aid
    page.locator(".sent-message").filter(has_text=DIRECT).locator("button.preview-card").click(timeout=25_000)
    verify(tmp, get, page, old, archives[0], child, 5)

    open_history(page, old)
    payload, receipt = composer_send(page, sid, ASK)
    question = assert_dispatch(receipt, old)
    assert get(path, payload, extra=headers) == receipt
    ask = wait_attempt(page, question, "awaiting_input", timeout=10)["source_dialogue"]["clarification"]
    assert ask["need"] == "source_washer_thickness"
    expect(page.locator(".conversation-reply").last).to_contain_text(ask["message"])
    assert get(root)["current_preview_id"] == child["id"] and len(jobs(tmp)) == 3
    assert calls[-1][1] == dict(text=ASK, parameters=declared["parameters"], clarification=None)

    def message(text, **context):
        bound = dict(payload["source_context"], expected_input_revision=get(root)["input_revision"])
        return submit(text=text, attachments=[], source_context={**bound, **context})

    for context, code, status in [
        (dict(source_commit_id=current["source_commit_id"]), "source_target_mismatch", 422),
        (dict(base_preview_id=current["id"], source_commit_id=current["source_commit_id"],
              clarification_of=question), "source_clarification_stale", 409),
        (dict(expected_input_revision=2, clarification_of=question), "revision_conflict", 409),
    ]:
        assert get(path, message(ANSWER, **context), status, extra=headers)["error"]["code"] == code
    denied = get(path, message(ANSWER, clarification_of=question), 403,
                 extra={**headers, "x-workbench-access": "unauthorized"})
    assert denied["error"]["code"] == "provider_locked"
    assert len(calls) == 3 and len(get(path)) == 5 and len(jobs(tmp)) == 3
    # A tab without either provider header cannot turn this answer into a local bore change.
    local = page.request.post(path, data=message(ANSWER, clarification_of=question))
    assert local.status == 201 and local.json()["source_dispatch"] == dict(status="no_action")
    assert len(calls) == 3 and len(jobs(tmp)) == 3
    answer, saved = composer_send(page, sid, ANSWER)
    assert answer["source_context"]["clarification_of"] == question
    aid = assert_dispatch(saved, old)
    assert get(path, answer, extra=headers) == saved
    assert calls[-1][1] == dict(text=ANSWER, clarification=dict(text=ASK, question=ask["message"]),
                                 parameters=declared["parameters"])
    settled(proc, tmp, aid)
    assert get(path, answer, extra=headers) == saved and get(path, payload, extra=headers) == receipt
    assert len(calls) == 4 and len(jobs(tmp)) == 4
    child = get(root + "/previews")[-1]
    assert child["attempt_id"] == aid
    page.locator(".sent-message").filter(has_text=ANSWER).locator("button.preview-card").click(timeout=25_000)
    verify(tmp, get, page, old, archives[0], child, 5.5)
    assert get(path, message(ANSWER, clarification_of=question), 409,
               extra=headers)["error"]["code"] == "source_clarification_stale"
    print("PASS historical binding, rejection before HTTPS, local diameter, one bound ask and replay", flush=True)

    for text in [*BAD, "感谢"]:
        body = message(text)
        record = get(path, body, 201, extra=headers)
        attempt = get("/v1/attempts/" + assert_dispatch(record, old))
        assert attempt["state"] == ("failed" if text in BAD else "completed")
        assert get(path, body, extra=headers) == record and len(jobs(tmp)) == 4
        assert get(members)["active_session_id"] is None
    # A valid hole value cannot answer a question specifically bound to thickness.
    asked = assert_dispatch(get(path, message(ASK), 201, extra=headers), old)
    switched = get(path, message("6 mm", clarification_of=asked), 201, extra=headers)
    assert get("/v1/attempts/" + assert_dispatch(switched, old))["state"] == "failed" and len(jobs(tmp)) == 4
    prompt = get(path, message(ASK), 201, extra=headers)
    old_ask = assert_dispatch(prompt, old)
    before = len(calls)
    new = configure(page, endpoint + B)
    reply = message(ANSWER, clarification_of=old_ask)
    assert get(path, reply, 409, extra=headers)["error"]["code"] == "provider_changed"
    blocked = get(path, reply, 201, extra=new)
    assert get("/v1/attempts/" + assert_dispatch(blocked, old))["state"] == "failed"
    assert len(calls) == before
    body = message("迟到 5 mm")
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(get, path, body, 201, extra=new)
        try:
            assert waiting.wait(8)
            stored = get(path, body, extra=new)
            configure(page, endpoint + A)
        finally:
            release.set()
        assert pending.result(timeout=10) == stored
    assert get("/v1/attempts/" + assert_dispatch(stored, old))["state"] == "failed"
    assert len(calls) == before + 1 and len(jobs(tmp)) == 4 and get(members)["active_session_id"] is None
    assert snapshots(get, sid)[:2] == originals
    print("PASS malformed, undeclared, unchanged, ungrounded, bounds, stale settings, late edit", flush=True)
    assert [download_archive(page, p)[1] for p in (old, current)] == archives
    return sid, old, archives[0], answer, saved


def interrupt(bins, web, tmp, endpoint, waiting, release, sid, old):
    waiting.clear()
    release.clear()
    root = "/v1/sessions/" + sid
    with api(bins, web, tmp, endpoint) as (server, get, _), ThreadPoolExecutor(1) as pool:
        body = submit(text="迟到 5 mm", attachments=[], source_context=dict(
            expected_input_revision=get(root)["input_revision"], base_preview_id=old["id"],
            source_commit_id=old["source_commit_id"]))
        pending = pool.submit(get, root + "/messages", body, 201)
        try:
            assert waiting.wait(8)
            stored = get(root + "/messages", body)
            assert len(jobs(tmp)) == 4 and not pending.done()
            server.kill()
            assert server.wait(timeout=10) == -9
        finally:
            release.set()
        try:
            pending.result(timeout=5)
        except (RemoteDisconnected, ConnectionResetError):
            return body, stored
        raise AssertionError("Provider unexpectedly finished before API termination")


def offline(page, tmp, get, proc, interrupted, sid, old, before, answer, saved):
    root = "/v1/sessions/" + sid
    request, stored = interrupted
    aid = assert_dispatch(stored, old)
    assert get(root + "/messages", request) == stored and get(root)["state"] == "idle"
    assert get("/v1/attempts/" + aid)["state"] == "failed"
    assert any(e["attempt_id"] == aid and e["payload"].get("code") == "provider_interrupted"
               for e in get(root + "/events"))
    assert get(root + "/messages", answer) == saved and len(jobs(tmp)) == 4
    print("PASS interrupted historical edit releases the session, no retry or job", flush=True)
    page.goto("/?session=" + sid)
    open_history(page, old)
    body, receipt = composer_send(page, sid, "把厚度改为 5 mm")
    assert body["source_context"]["base_preview_id"] == old["id"]
    assert receipt["source_dispatch"]["status"] == "disabled" and len(jobs(tmp)) == 4
    panel = page.get_by_role("region", name="参数", exact=True)
    if not panel.count():
        cad.choose(page, "添加控件", "参数")
    panel.get_by_role("button", name="打开参数草稿", exact=True).click()
    field = panel.get_by_role("textbox", name="thickness_mm", exact=True)
    expect(field).to_have_value("4")
    with page.expect_response(lambda r: r.url.endswith(root + "/parameter-edits")) as sent:
        field.fill("5.25")
    assert sent.value.status == 201, sent.value.text()
    job = sent.value.json()
    assert job["base_preview_id"] == old["id"]
    settled(proc, tmp, job["id"])
    child = get(root + "/previews")[-1]
    assert child["attempt_id"] == job["id"]
    expect(panel.locator(".parameter-panel")).to_have_attribute("data-parameter-preview", child["id"], timeout=20_000)
    verify(tmp, get, page, old, before, child, 5.25)
    assert get(root + "/messages", body) == receipt and len(jobs(tmp)) == 5
    print("PASS after restart without Key, messages saved, manual thickness draft bound to history")


def intent_guard(browser, bins, web, tmp, sid, old, before):
    # Use the same selected Ø8 x 4 mm ancestor after another candidate became current.
    root = "/v1/sessions/" + sid
    messages = root + "/messages"
    increase = "把厚度增加 1 mm"
    delta = dict(parameter_id="thickness_mm", operation="increase", unit="mm", current_value=4, amount=1)
    proposed = dict(edit=dict(parameter_id="thickness_mm", value=5.75))

    def model(data, schema, *_):
        choices = schema["properties"]["decision"]["anyOf"]
        adjust, = [c["properties"]["adjust"] for c in choices if "adjust" in c.get("properties", {})]
        assert not adjust["additionalProperties"] and set(adjust["required"]) == set(delta)
        fields = adjust["properties"]
        assert fields["parameter_id"]["enum"] == [p["id"] for p in data["parameters"]]
        assert fields["operation"]["enum"] == ["increase", "decrease"] and fields["unit"]["enum"] == ["mm"]
        assert fields["amount"] == fields["current_value"] == {"type": "number"}
        return decision

    with loopback(tmp, model) as (endpoint, calls, _, _), api(bins, web, tmp, endpoint + A) as (_, get, url), \
            worker(bins, tmp, url) as proc:
        page = local_page(browser, url)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        record_web_crypto(page.context)
        page.goto("/?session=" + sid)
        headers = configure(page, endpoint + A, (tmp / "fixture-access").read_text())
        open_history(page, old)
        frozen = snapshots(get, sid)
        assert frozen[-1][0]["parameters"]["thickness_mm"] == 5.25
        declared = get(f"/v1/previews/{old['id']}/editable-parameters")["parameters"]
        assert {p["id"]: p["value"] for p in declared} == CREATE["create"]["dimensions"]
        initial = jobs(tmp)
        receipts = []
        decision = None

        def send(text, reply, clarification=None):
            nonlocal decision
            decision = reply
            count = len(calls)
            body, receipt = composer_send(page, sid, text)
            aid = assert_dispatch(receipt, old)
            assert receipt["source_dispatch"]["decision"] == "provider_parameter"
            assert body["source_context"].get("clarification_of") == clarification
            assert get(messages, body, extra=headers) == receipt and len(calls) == count + 1
            assert calls[-1][1]["text"] == text and calls[-1][1]["parameters"] == declared
            receipts.append((body, receipt))
            card = page.locator(".sent-message").filter(has=page.get_by_text(text, exact=True)).last
            return aid, card

        def blocked(text, reply, reason, *, clarification=None, ask=False):
            aid, card = send(text, reply, clarification)
            attempt = get("/v1/attempts/" + aid)
            assert attempt["state"] == ("awaiting_input" if ask else "failed") and "worker_job" not in attempt
            assert json.loads(attempt["goal"])["text"] == text
            if ask:
                assert attempt["source_dialogue"]["clarification"]["need"] == "source_washer_parameter"
            expect(card.locator(".conversation-reply").first).to_contain_text(reason, timeout=15_000)
            expect(card.get_by_role("button", name="取消排队")).to_have_count(0)
            session = get(root)
            assert session["state"] == "idle" and "worker_job" not in session
            assert session["current_preview_id"] == frozen[-1][0]["id"] and jobs(tmp) == initial
            assert not any(e.get("attempt_id") == aid for e in events(tmp))
            assert not (tmp / "worker/attempts" / aid).exists()
            assert not (tmp / "worker/journals" / (aid + ".json")).exists()
            print("PASS Send", text, reply, aid, attempt["state"], "no job or CAD", flush=True)
            return aid

        blocked(DIRECT, dict(edit=dict(parameter_id="hole_diameter_mm", value=5)), "参数与要求不符")
        blocked(increase, dict(edit=dict(parameter_id="thickness_mm", value=1)), "目标值和增减方向")
        blocked("thickness_mm -= 1 mm", dict(adjust=delta), "目标值和增减方向")
        blocked("thickness_mm += 1 mm", dict(adjust=dict(delta, current_value=5.25)), "原值与所选版本不符")
        blocked("increase thickness by 1 mm", dict(adjust=dict(delta, unit="cm")), "单位与参数声明不符")
        question = blocked("这块试试 5.75 mm", proposed, "thickness_mm = 5.75 mm", ask=True)
        blocked("确认", proposed, "带 mm", clarification=question)
        question = blocked("按装配需要多留 1.75 mm", dict(adjust=dict(delta, amount=1.75)),
                           "从 4 mm 增加 1.75 mm 至 5.75 mm", ask=True)
        assert snapshots(get, sid) == frozen

        for text, reply, height, prior in [
            ("thickness_mm = 5.75 mm", proposed, 5.75, question),
            (increase, dict(adjust=delta), 5, None),
        ]:
            aid, card = send(text, reply, prior)
            settled(proc, tmp, aid)
            card.locator("button.preview-card").click(timeout=25_000)
            child = get(root + "/previews")[-1]
            assert child["attempt_id"] == aid
            verify(tmp, get, page, old, before, child, height)
            open_history(page, old)
        assert len(jobs(tmp)) == len(initial) + 2
        assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"][-2:] == [
            r["source_dispatch"]["attempt_id"] for _, r in receipts[-2:]]
        after = snapshots(get, sid)
        assert len(after) == len(frozen) + 2 and after[:-2] == frozen
        direct = next(p for p, _ in frozen if p["parameters"]["thickness_mm"] == 5)
        assert download_archive(page, direct)[1]["model.brep"] == download_archive(page, child)[1]["model.brep"]
        for body, receipt in receipts:
            assert get(messages, body, extra=headers) == receipt
        assert len(calls) == len(receipts) and len(jobs(tmp)) == len(initial) + 2 and snapshots(get, sid) == after
        assert download_archive(page, old)[1] == before and not errors, errors
        print("PASS explicit confirmation and +1 mm from frozen 4 mm, replay preserves all prior versions", flush=True)
        page.close()


if __name__ == "__main__":
    bins, web, chromium = (Path(arg).resolve() for arg in sys.argv[1:])
    with TemporaryDirectory(prefix="marker-source-") as directory, sync_playwright() as pw:
        tmp = Path(directory).resolve()
        browser = pw.chromium.launch(executable_path=chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
            "--disable-background-networking", "--disable-sync"])
        with loopback(tmp, fixture) as (endpoint, calls, waiting, release):
            for url_path in (endpoint + A, None):
                with api(bins, web, tmp, url_path) as (_, get, url), worker(bins, tmp, url) as proc:
                    page = local_page(browser, url)
                    errors = []
                    page.on("pageerror", lambda e: errors.append(str(e)))
                    record_web_crypto(page.context)
                    if url_path:
                        result = online(page, tmp, get, proc, endpoint, calls, waiting, release)
                    else:
                        offline(page, tmp, get, proc, interrupted, *result)
                    assert not errors, errors
                    page.close()
                if url_path:
                    interrupted = interrupt(bins, web, tmp, url_path, waiting, release, *result[:2])
                    count = len(calls)
            assert len(calls) == count
        intent_guard(browser, bins, web, tmp, *result[:3])
        browser.close()

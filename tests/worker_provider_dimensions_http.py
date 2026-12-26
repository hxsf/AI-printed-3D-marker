"""Online first washers through the production API, loopback HTTPS and real Worker.

Run python3 -B tests/worker_provider_dimensions_http.py target/debug web/dist
with the same dependencies as worker_provider_followup.py. No browser is started.
"""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from project_sessions_http import snapshots, submit
from worker_claim_recovery import events, jobs, wait, worker
from worker_provider_followup import A, ASK, DIMENSIONS, SIDE, THICKNESS, HOLE, loopback
from worker_provider_recovery import api, message


def brep(tmp, get, sid, aid, dims):
    (preview, source), = snapshots(get, sid)  # download and hash every artifact
    assert preview["attempt_id"] == aid and preview["base_preview_id"] is None
    assert source["parent_commit_id"] is None
    check_shape(tmp, get, preview, dims)


def check_shape(tmp, get, preview, dims):
    import cadquery as cq

    assert preview["parameters"] == dict(dims, units="mm")
    artifact, = [a for a in preview["snapshot"]["artifacts"] if a["name"] == "model.brep"]
    path = tmp / "download.brep"
    content = get(artifact["download_url"], raw=True)
    assert sha256(content).hexdigest() == artifact["sha256"]
    path.write_bytes(content)
    shape = cq.Shape.importBrep(str(path))
    assert shape.isValid() and len(shape.Solids()) == 1
    side, height, radius = dims["side_mm"], dims["thickness_mm"], dims["hole_diameter_mm"] / 2
    box = shape.BoundingBox()
    wall, = [f for f in shape.Faces() if f.geomType() == "CYLINDER"]
    assert math.hypot(wall.Center().x, wall.Center().y) < 1e-6
    actual = (box.xlen, box.ylen, box.zlen, wall._geomAdaptor().Radius(), wall.BoundingBox().zlen, shape.Volume())
    expected = (side, side, height, radius, height, (side**2 - math.pi * radius**2) * height)
    assert all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip(actual, expected)), actual
    print("PASS BREP", preview["attempt_id"], dims, artifact["sha256"], flush=True)


def check(bins, web, tmp):
    receipts, accepted, rejected = [], [], []
    delayed = "9.25"

    def model(data, schema, waiting, release):
        if data["text"] == delayed:
            waiting.set()
            assert release.wait(12)
        return reply

    with loopback(tmp, model) as (endpoint, calls, waiting, release), \
            api(bins, web, tmp, endpoint + A) as (_, get, url), worker(bins, tmp, url) as proc:
        reply = None

        def exercise(*texts, ok=False, project=None, **changes):
            nonlocal reply
            dims = dict(DIMENSIONS, **changes)
            if project is None:
                project = get("/v1/projects", submit(start=dict(kind="blank")), 201)
            sid = project["default_session_id"]
            root = "/v1/sessions/" + sid
            members = "/v1/projects/" + project["project_id"] + "/sessions"
            path = root + "/messages"
            start = get(root)["input_revision"]
            prior = None
            for rev, text in enumerate(texts):
                final = rev == len(texts) - 1
                reply = dict(create=dict(dimensions=dims)) if final else ASK
                body = message(text, start + rev)
                if prior:
                    body["source_context"]["clarification_of"] = aid
                if text == delayed:
                    with ThreadPoolExecutor(1) as pool:
                        pending = pool.submit(get, path, body, 201)
                        try:
                            assert waiting.wait(6)
                            receipt = get(path, body)
                            assert "worker_job" not in get(root)
                        finally:
                            release.set()
                        assert pending.result(timeout=10) == receipt
                else:
                    receipt = get(path, body, 201)
                assert get(path, body) == receipt
                receipts.append((path, body, receipt))
                assert len(calls) == len(receipts)
                assert calls[-1] == (A + "/responses", dict(text=text, clarification=prior))
                aid = receipt["source_dispatch"]["attempt_id"]
                row = get("/v1/attempts/" + aid)
                if final and ok:
                    accepted.append(aid)
                    wait(proc, lambda: (aid, "settled") in jobs(tmp), seconds=75)
                    assert get("/v1/attempts/" + aid)["state"] == "completed"
                    brep(tmp, get, sid, aid, dims)
                else:
                    rejected.append(aid)
                    assert "worker_job" not in row and get(root + "/previews") == []
                    assert "worker_job" not in get(root) and get(members)["active_session_id"] is None
                    assert jobs(tmp) == [(a, "settled") for a in accepted]
                    if final:
                        assert row["state"] == "failed" and row["checkpoint"] is None, row
                        progress, = [e["payload"] for e in get(root + "/events")
                                     if e["attempt_id"] == aid and e["kind"] == "progress"]
                        assert progress["stage"] == "scripted_reply" and "未创建模型" in progress["message"]
                        assert "尺寸" in progress["message"] and "中心通孔直径" in progress["message"]
                    else:
                        assert row["state"] == "awaiting_input"
                        question = row["initial_project"]["clarification"]
                        assert question["need"] == "initial_project_dimensions"
                        prior = dict(text=text, question=question["message"])
                        if rev:
                            prior["earlier_text"] = texts[0]
            return project

        five = "做个边长40毫米、厚5毫米、中心开8毫米通孔的方垫片"
        partial = "方垫片边长40毫米，厚4毫米"
        corrected = "厚度改成5毫米，孔径8毫米"
        through = "仅供螺丝穿过，孔径8毫米"
        retry = exercise(five)
        for chain in [
            (SIDE, THICKNESS, "孔径 9 毫米"),
            ("做一个边长40、厚4的中心通孔方垫片",),
            ("方垫片，厚4，孔径8",),
            ("方垫片，边长40，孔径8",),
            ("方垫片，边长40，厚8，孔径4",),
            ("方垫片，边长40，厚4，孔径8或9",),
            ("方垫片，边长40，厚4.001毫米，孔径8",),
            ("方垫片，边长40，厚4厘米，孔径8",),
            ("方垫片，边长40，厚4，孔半径8",),
            ("做一个 40×39×4 mm 方垫片，孔径8",),
            ("8",),
            (SIDE, "4", HOLE),
            (SIDE, THICKNESS, "9"),
            ("方垫片边长41", THICKNESS, HOLE),
            (SIDE, "厚5", HOLE),
            (SIDE, "厚5", "厚4，孔径8"),
            ("方垫片边长40、厚4", "厚度8"),
            (partial, corrected),  # The model kept the old thickness.
            (partial, "仅供螺丝穿过"),
            (partial, "要与螺纹配合，孔径8毫米"),
            (partial, "仅供螺丝穿过，孔径8毫米，另攻螺纹"),
            (partial, "仅供M8螺丝穿过"),
        ]:
            exercise(*chain)
        # Even a plausible reply matching the last number cannot settle a conflict.
        exercise(partial, "厚度5毫米，孔径8毫米", thickness_mm=5)
        exercise(partial, "厚4，厚度改成5毫米，孔径8毫米", thickness_mm=5)
        exercise(partial, "边长改为42毫米，厚度改为5毫米，孔径8毫米", side_mm=42, thickness_mm=5)
        exercise(partial, corrected, thickness_mm=5, hole_diameter_mm=9)
        exercise(partial, through, thickness_mm=5)
        assert not jobs(tmp) and not [e for e in events(tmp) if e["event"] == "cad_started"]
        print("PASS missing, conflicting, swapped, unsupported and unbound dimensions, zero CAD", flush=True)
        # Only a fresh submission with a matching decision can recover this session.
        exercise(five, project=retry, ok=True, thickness_mm=5)
        exercise("做边长51.2毫米厚3.6毫米中心孔直径7.4毫米的方垫片", ok=True,
                 side_mm=51.2, thickness_mm=3.6, hole_diameter_mm=7.4)
        exercise("做一个 40×40×4 mm 方垫片，孔径 8 mm", ok=True)
        exercise("方垫片边长40毫米，中心孔直径8毫米", "5.50 mm", ok=True, thickness_mm=5.5)
        exercise(SIDE, "厚4.25毫米", delayed, ok=True, thickness_mm=4.25, hole_diameter_mm=9.25)
        exercise(partial, corrected, ok=True, thickness_mm=5)
        exercise(partial, through, ok=True)
        exercise(partial, "把厚度改为5毫米", "8毫米", ok=True, thickness_mm=5)
        for path, body, receipt in receipts:
            assert get(path, body) == receipt
        assert len(calls) == len(receipts) and jobs(tmp) == [(a, "settled") for a in accepted]
        assert [e["attempt_id"] for e in events(tmp) if e["event"] == "cad_started"] == accepted
        for aid in rejected:
            assert not (tmp / "worker/attempts" / aid).exists()
            assert not (tmp / "worker/journals" / (aid + ".json")).exists()
        print("PASS", len(receipts), "unique requests, replay during HTTPS and after settlement,",
              len(rejected), "attempts without CAD,", len(accepted), "single launches")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="marker-dimensions-") as directory:
        check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path(directory).resolve())

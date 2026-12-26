"""Exercise the trusted FreeCAD host on real loopback saved picks and local-only trials."""

from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import json
import multiprocessing
import os
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from pcb_inspect_http import PcbTools, frozen, rearchive, run, saved_face, seed
from freecad_pcb import expected_parts, files, read

from cad_samples.freecad_pcb.archive import fingerprint, write_snapshot
from cad_samples.freecad_pcb.host import read_trial_artifact, run_trial
from cad_samples.mesh import read_glb
from cad_samples.snapshot import load_snapshot


def contender(tools, port, job, output):
    # Keep the real kernel call. Each process counts how many times it reached it.
    with patch("cad_samples.freecad_pcb.write_snapshot", wraps=write_snapshot) as builds:
        result = run_trial(tools, api_port=port, job=job, output_root=output)
        return os.getpid(), builds.call_count, result


def race(tools, port, job, output):
    ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(2, mp_context=ctx, initializer=ctx.Barrier(2).wait, initargs=(45,)) as pool:
        responses = [pool.submit(contender, tools, port, job, output) for _ in range(2)]
        a, b = [future.result(timeout=120) for future in responses]
    assert a[0] != b[0] and a[1] + b[1] == 1, (a[:2], b[:2])
    assert a[2] == b[2], (a[2], b[2])
    return a[2]


def check_candidate(output, job, result, parent, x):
    rid = job["request_id"]
    assert result["request_id"] == rid and result["job_sha256"] == fingerprint(job)
    assert result["status"] == "preview_only" and result["confirmation_required"]
    assert result["write_supported"] is False and result["parent"] == parent
    assert result["snapshot"] == f"{rid}/candidate/snapshot"
    assert result["before_mm"] == 20 and result["after_mm"] == x
    assert result["clearance"]["passes"] and result["clearance"]["overlap_mm3"] == 0
    assert abs(result["clearance"]["gap_mm"] - (18 - x)) < 1e-7
    snapshot = output / result["snapshot"]
    manifest, _, shape = load_snapshot(snapshot)
    assert manifest["identity"] == result["version"]["identity"]
    assert manifest["base_preview_id"] == parent["identity"]["preview_id"]
    assert result["candidate_id"] == manifest["identity"]["preview_id"]
    for actual, expected in zip(shape.Solids(), expected_parts(x), strict=True):
        assert actual.cut(expected).Volume() < 1e-7 and expected.cut(actual).Volume() < 1e-7
    for name, descriptor in result["artifacts"].items():
        data = read_trial_artifact(output, request_id=rid, name=name)
        assert data == (snapshot / name).read_bytes() and not (snapshot / name).stat().st_mode & 0o222
        assert descriptor == {"sha256": sha256(data).hexdigest(), "bytes": len(data)}
    assert {"model.glb", "model.stl", "model.brep", "diff/diff.json", "provenance.json"} <= result["artifacts"].keys()
    glb, _ = read_glb(snapshot / "model.glb")
    assert glb["asset"]["extras"]["identity"] == manifest["identity"]
    stl = (snapshot / "model.stl").read_bytes()
    assert len(stl) == 84 + 50 * int.from_bytes(stl[80:84], "little") > 84
    assert read(snapshot / "readback.json")["board_x_mm"] == x
    diff = read(snapshot / "diff/diff.json")
    assert diff["before"] == parent["identity"] and diff["after"] == manifest["identity"]
    assert [row["part_id"] for row in diff["changes"]] == ["Board", "Panel"]
    proof = read(snapshot / "provenance.json")
    assert proof["mark"]["inspection"] == job["inspection"]
    assert proof["mark"]["request_id"] == rid and proof["mark"]["job_sha256"] == fingerprint(job)
    assert proof["parent"] == parent and proof["expected_old_mm"] == 20
    assert proof["delta_mm"] == result["delta_mm"] == {
        name: [x - 20 if name in ("Board", "KnobHole", "Recess", "Stop") else 0, 0, 0]
        for name in ("Board", "KnobHole", "Recess", "Stop", "Housing", "CableOpening")}


def verify(client):
    with TemporaryDirectory() as tmp:
        root, output = Path(tmp) / "producer", Path(tmp) / "trials"
        tools = PcbTools(root)
        original = files(root)
        catalog = tools.inspect()
        prepared = seed.prepare(root / "base/snapshot", root / "base/source")
        sid, preview = seed.archive(client.url, prepared)
        port = urlsplit(client.url).port
        route, _, _, click, save = saved_face(client, sid, preview, catalog["selections"]["Board"])
        pick = client.request("POST", route, save(click))
        before = frozen(client)

        def job(dx=-4, **values):
            return {"request_id": str(uuid4()), "inspection": pick, "expected_old_mm": 20,
                    "delta_x_mm": dx, "sweep_size_mm": [18, 6, 6], "minimum_gap_mm": 1, **values}

        def trial(request):
            return run_trial(tools, api_port=port, job=request, output_root=output)

        def refused(request, reason):
            result = trial(request)
            assert result["status"] == "rejected" and result["reason"] == reason, result
            assert "snapshot" not in result and "artifacts" not in result
            directory = output / request["request_id"]
            if directory.exists():
                assert {p.name for p in directory.iterdir()} <= {"result.json"}
            return result

        with patch("cad_samples.freecad_pcb.write_snapshot", wraps=write_snapshot) as builds:
            assert trial(job(sweep_size_mm=None, minimum_gap_mm=None))["missing"] == ["sweep_size_mm", "minimum_gap_mm"]
            assert trial(job(minimum_gap_mm=None))["missing"] == ["minimum_gap_mm"]
            refused(job(sweep_size_mm=[1, 1, 1]), "stale_clearance_basis")
            refused(job(sweep_size_mm=None, minimum_gap_mm=0), "stale_clearance_basis")
            refused(job(minimum_gap_mm=True), "stale_clearance_basis")
            refused(job(expected_old_mm=None), "invalid_request")
            refused(job(expected_old_mm=16), "stale_parameter")
            refused(job(inspection={**pick, "anchor_mm": [20, 13, 12.6]}), "stale_selection")
            refused(job(output_root="elsewhere"), "invalid_request")
            assert trial(job(request_id="../other"))["reason"] == "invalid_request"
            builds.assert_not_called()

        short = job(-1)
        blocked = refused(short, "insufficient_clearance")
        overlap = blocked["clearance"]["overlap_mm3"]
        assert blocked["after_mm"] == 19 and abs(overlap - 7.72566611769) < 1e-7
        first = job()
        accepted = race(tools, port, first, output)
        check_candidate(output, first, accepted, catalog["source_version"], 16)
        first_dir = output / first["request_id"]
        saved = files(first_dir)
        with patch("cad_samples.freecad_pcb.write_snapshot", wraps=write_snapshot) as builds:
            assert trial(short) == blocked and trial(dict(reversed(first.items()))) == accepted
            assert trial({**first, "delta_x_mm": -5})["reason"] == "submission_conflict"
            builds.assert_not_called()

        correction = job(-5)
        second = trial(correction)
        check_candidate(output, correction, second, catalog["source_version"], 15)
        assert second["candidate_id"] != accepted["candidate_id"] and files(first_dir) == saved
        assert trial(first) == accepted
        for name in ("model.FCStd", "../source/model.py", "model.step", "/etc/passwd"):
            with client.assertRaises(ValueError):
                read_trial_artifact(output, request_id=first["request_id"], name=name)

        # Damage an isolated copy only. Neither a lost host nor an altered
        # artifact authorizes a replacement build for this UUID.
        damaged = copytree(output, Path(tmp) / "damaged")
        bad_glb = damaged / accepted["snapshot"] / "model.glb"
        bad_glb.chmod(0o600)
        bad_glb.write_bytes(b"truncated")
        with patch("cad_samples.freecad_pcb.write_snapshot", wraps=write_snapshot) as builds:
            with client.assertRaises(ValueError):
                read_trial_artifact(damaged, request_id=first["request_id"], name="model.glb")
            lost = run_trial(None, api_port=port, job=first, output_root=output)
            corrupt = run_trial(tools, api_port=port, job=first, output_root=damaged)
            assert lost["reason"] == "host_unavailable" and corrupt["reason"] == "verification_failed"
            builds.assert_not_called()

        # A crash after durable admission cannot turn a retry into another CAD job.
        interrupted = job()
        with patch("cad_samples.freecad_pcb.host.preview_selected", side_effect=SystemExit):
            with client.assertRaises(SystemExit):
                trial(interrupted)
        refused(interrupted, "execution_uncertain")
        assert frozen(client) == before and files(root) == original

        def switch_after_build(*args, **kwargs):
            built = write_snapshot(*args, **kwargs)
            assert built[1]["clearance"]["passes"]
            rearchive(client, sid, preview, prepared)
            return built

        with patch("cad_samples.freecad_pcb.write_snapshot", switch_after_build):
            refused(job(), "stale_selection")
        after_switch = frozen(client)
        refused(job(), "stale_selection")
        for artifact in preview["snapshot"]["artifacts"]:
            data = client.request("GET", artifact["download_url"], raw=True)
            assert sha256(data).hexdigest() == artifact["sha256"]
        assert trial(first) == accepted and files(first_dir) == saved
        assert files(root) == original and frozen(client) == after_switch
        assert {p.parent.name for p in output.glob("*/candidate")} == {first["request_id"], correction["request_id"]}
        print(json.dumps({"status": "passed", "x19_overlap_mm3": overlap, "concurrent_builds": 1,
                          "x16_gap_mm": accepted["clearance"]["gap_mm"],
                          "x15_gap_mm": second["clearance"]["gap_mm"], "parent_x_mm": 20,
                          "unchanged_first": True, "worker_jobs": 0}))


if __name__ == "__main__":
    run(verify, __doc__)

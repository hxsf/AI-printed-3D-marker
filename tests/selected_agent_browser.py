"""Run the opt-in CLI, send two real browser messages and review the bound child.

Only the language proposal is an offline replay. Drop the real second response
after commit. No test handler provides an API receipt, a CAD file or a session.
"""
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import cadquery as cq
from OCP.StlAPI import StlAPI_Reader
from OCP.TopoDS import TopoDS_Shape
from playwright.sync_api import expect

from selected_local import SCRIPT, arguments, chromium, client, launcher, stopped
from selected_local_browser import ASK, QUESTION, pick
from selected_cad_browser import review, tab
from pcb_chat_http import counts, post
from pcb_chat_journey import read_trial_artifact, state
from freecad_pcb import files
from cad_samples.mesh import read_glb
from cad_samples.snapshot import digest


def read(path):
    return json.loads(path.read_bytes())


def events(log, prefix):
    return [json.loads(line.removeprefix(prefix)) for line in log.read_text().splitlines()
            if line.startswith(prefix)]


@contextmanager
def session(args, directory, *, provider_files=None):
    work = directory / "fresh"
    assert not work.exists() and digest(launcher.EXAMPLE) == launcher.FCSTD
    command = [sys.executable, "-B", str(SCRIPT), "--api-bin", str(args.api_bin),
               "--web-dir", str(args.web_dir), "--work-dir", str(work)]
    mode = "responses-v1" if provider_files else "replay-v1"
    if provider_files:
        access, ca = provider_files
        command += ["--responses", "--provider-access-file", str(access), "--provider-ca-file", str(ca)]
    else:
        command += ["--demo"]
    stdout, log = directory / "stdout", directory / "stderr"
    with stdout.open("wb") as out, log.open("wb") as err, subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=out, stderr=err) as process:
        try:
            deadline = time.monotonic() + 100
            while True:
                lines = stdout.read_text().splitlines()
                if lines and lines[-1].startswith("http://127.0.0.1:"):
                    break
                assert process.poll() is None and time.monotonic() < deadline, lines
                time.sleep(.1)
            assert any(mode in line for line in lines)
            receipt = read(work / "receipt.json")
            sid = receipt["session_id"]
            path = "/v1/sessions/" + sid
            url = launcher.loopback("http://" + urlsplit(lines[-1]).netloc)
            assert lines[-1] == url + receipt["workbench_path"] == url + "/?session=" + sid
            launcher.verify_archive(url, receipt, live=True, selected_mode=mode if provider_files else None)
            c = client(url)
            c.data_dir = work / "data"
            assert not c.request("GET", path + "/messages")
            base, = c.request("GET", path + "/previews")
            source = work / "producer/base"
            before = counts(c)
            assert before == dict(attempts=1, previews=1, remote_worker_jobs=0,
                                  model_approvals=0, slice_jobs=0, print_queue=0)
            assert digest(source / "snapshot/model.FCStd") == launcher.FCSTD
            assert digest(source / "snapshot/model.brep") == launcher.BREP
            assert digest(source / "snapshot/manifest.json") == receipt["manifest_sha256"]
            original = files(source)
            print("root", receipt["project_id"], sid, base["id"], receipt["source_commit_id"],
                  receipt["manifest_sha256"], before)
            yield SimpleNamespace(work=work, output=work / "trials", c=c, sid=sid, path=path,
                                  base=base, project=receipt["project_id"], log=log, source=source)
            assert read(work / "receipt.json") == receipt and files(source) == original
            assert digest(launcher.EXAMPLE) == launcher.FCSTD and counts(c) == before
            launcher.verify_archive(url, receipt, live=True, selected_mode=mode if provider_files else None)
        except BaseException:
            if not provider_files:
                print(log.read_text()[-2800:])
            raise
        finally:
            process.terminate()
            try:
                process.wait(timeout=90)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
    assert process.returncode == 0
    stopped(url)
    print("original bytes and formal state unchanged, launcher stopped")


def audit(f, request=None):
    events_seen = events(f.log, "selected-native ")
    assert all(e["outcome"] == "ok" for e in events_seen)
    startup = Counter(e["stage"] for e in events_seen if e["request_id"] in (None, "startup"))
    assert startup == Counter(native_inspect=1, freecad_process=1, recompute=1), startup
    calls = Counter(e["stage"] for e in events_seen if e["request_id"] not in (None, "startup"))
    if request is None:
        assert not calls and not f.output.exists()
    else:
        assert all(e["request_id"] in (None, "startup", request) for e in events_seen)
        assert calls == Counter(reproject=1, native_inspect=2, edit=1, verify=1, freecad_process=1, recompute=3), calls
    return dict(startup=startup, trial=calls)


def stages(f, message, rid):
    rows = [e for e in events(f.log, "selected-agent ") if e["submission_id"] == message["submission_id"]]
    assert all(e["request_id"] == rid and e["mode"] == "replay-v1" for e in rows)
    return [(e["stage"], e["outcome"], e["calls"]) for e in rows]


def verify_files(f, result):
    rid = result["request_id"]
    meta = result["candidate"]
    candidate = meta["candidate_id"]
    assert meta["request_id"] == rid and candidate == meta["identity"]["preview_id"]
    assert meta["identity"]["version"] == "partdesign-v2" and meta["identity"]["part_id"] == "Body"
    assert meta["parent"] == dict(identity=f.base["cad_identity"],
                                  manifest_sha256=f.base["snapshot"]["manifest_sha256"])
    assert result["lineage"] == dict(root_id=f.base["id"], parent_id=f.base["id"],
                                     before_mm=15, after_mm=17, step_mm=2, total_mm=2)
    assert result["decision"]["driver_id"] == "Pocket.Length" and result["decision"]["op"] == "add"
    assert result["decision"]["operand_mm"] == 2 and result["confirmation_required"] is True
    assert meta["before_mm"] == 15 and meta["after_mm"] == meta["pocket_depth_mm"] == 17
    assert meta["floor_z_mm"] == -17 and abs(meta["removed_mm3"] - 3266.5746301) < 1e-4
    assert not {"gap_mm", "left_top_mm", "added_mm3"} & meta.keys()

    saved = f.output / rid / "candidate/snapshot"
    assert digest(saved / "manifest.json") == meta["manifest_sha256"]
    assert read(saved / "manifest.json")["identity"] == meta["identity"]
    proof, native = read(saved / "provenance.json"), read(saved / "readback.json")
    assert proof["mark"]["request_id"] == rid and proof["mark"]["source_version"] == proof["parent"]
    assert proof["mark"]["root_version"] == proof["parent"] and proof["parent"]["fcstd_sha256"] == launcher.FCSTD
    assert proof["mark"]["selection"]["reference"] == read(f.source / "snapshot/provenance.json")["pocket_floor_reference"]
    assert proof["mark"]["selection"]["normal"] == [0, 0, 1] and proof["mark"]["selection"]["anchor_mm"][2] == -15
    assert digest(saved / "model.FCStd") == native["native_file_sha256"] != launcher.FCSTD
    assert native["pocket_depth_mm"] == 17 and native["floor_z_mm"] == -17
    fixed = proof["native_checks"]
    assert fixed["pad_mm"] == 100 and fixed["pocket001_mm"] == 50 and fixed["pocket002_type"] == "ThroughAll"
    assert sum(fixed["constraint_counts"].values()) == 57
    assert read(saved / "section/section.json")["status"] == "intersected"

    check = f.work / "downloaded"
    check.mkdir()
    assert {d["name"] for d in meta["artifacts"]} == {"model.glb", "model.stl", "model.brep", "geometry-index.json"}
    for item in meta["artifacts"]:
        name = item["name"]
        assert item["download_url"] == f.path + "/pcb-trials/" + rid + "/artifacts/" + name
        data = f.c.request("GET", item["download_url"], raw=True, media_type=item["media_type"])
        assert data == read_trial_artifact(f.output, request_id=rid, name=name)
        assert len(data) == item["byte_length"] and sha256(data).hexdigest() == item["sha256"]
        (check / name).write_bytes(data)
    glb, _ = read_glb(check / "model.glb")
    index = read(check / "geometry-index.json")
    assert glb["asset"]["extras"]["identity"] == index["identity"] == meta["identity"]
    assert "parts" not in index and all(x["reference"]["part_id"] == "Body"
                                        for group in ("faces", "edges") for x in index[group])
    assert digest(check / "model.brep") == meta["identity"]["geometry_sha256"]
    stl = TopoDS_Shape()
    assert StlAPI_Reader().Read(stl, str(check / "model.stl"))
    triangles = len(cq.Shape.cast(stl).Faces())
    assert triangles > 0 and (check / "model.stl").stat().st_size == 84 + 50 * triangles

    before = cq.Shape.importBrep(str(f.source / "snapshot/model.brep"))
    after = cq.Shape.importBrep(str(check / "model.brep"))
    for shape, thickness in ((before, 85), (after, 83)):
        assert shape.isValid() and (len(shape.Solids()), len(shape.Faces()), len(shape.Edges())) == (1, 23, 63)
        line, = shape.intersect(cq.Edge.makeLine((0, 0, -110), (0, 0, 1))).Edges()
        assert abs(line.Length() - thickness) < 1e-5 and abs(line.BoundingBox().zmin + 100) < 1e-5
    removed = before.cut(after)
    assert after.cut(before).Volume() < 1e-4 and abs(removed.Volume() - meta["removed_mm3"]) < 1e-4
    print("shape", before.Volume(), after.Volume(), "removed", removed.Volume(), "STL triangles", triangles,
          "native", native["native_file_sha256"], "manifest", meta["manifest_sha256"])
    return meta


def run(f):
    site = read(f.source / "snapshot/provenance.json")["pocket_floor_reference"]
    with chromium() as browser, tab(browser, f) as chat:
        picked = pick(chat.page, f.base, site)
        print("selected", picked["reference"])
        row, ask = chat.send(ASK)
        qid = ask["request_id"]
        assert ask["status"] == "awaiting_input" and ask["missing"] == ["operand_mm"] and ask["question"] == QUESTION
        assert ask["decision"] == {"kind": "ask", "missing": ["operand_mm"]} and "candidate" not in ask
        assert chat.sent[-1]["attachments"][0]["id"] == picked["id"]
        expect(row).to_contain_text(QUESTION)
        first = stages(f, chat.sent[-1], qid)
        assert first == [("inspect", "projected", 1), ("decide", "ask", 1), ("online_provider", "offline_only", 0)]
        print("ask only", first, audit(f))
        row, result = chat.send("2 毫米", reply=qid, lose=True)
        rid = result["request_id"]
        assert rid == chat.lost["pcb_trial"]["request_id"] and result["status"] == "preview_only", result
        second = stages(f, chat.sent[-1], rid)
        assert second == [("inspect", "projected", 1), ("decide", "edit", 1),
                          ("online_provider", "offline_only", 0), ("replay", "returned", 1)], second
        print("answer + retry", second, audit(f, rid))
        meta = verify_files(f, result)
        shown = review(chat.page, f, row, rid, 17, meta=meta)
        expect(row).to_contain_text("槽底 Z -17 mm")
        expect(row).to_contain_text("去料 3266.575 mm³")
        print("opened and downloaded", json.dumps(shown))
        before = files(f.output)
        assert post(f.c, chat.path, chat.sent[-1]) == (200, chat.lost)
        assert stages(f, chat.sent[-1], rid) == second + [("replay", "returned", 1)]
        assert state(f, rid) == result and len(f.c.request("GET", chat.path)) == 2
        assert files(f.output) == before and len(list(f.output.glob("*/candidate"))) == 1
        print("settled retry, no new work", audit(f, rid))


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    with TemporaryDirectory() as tmp, session(arguments(__doc__), Path(tmp)) as fixture:
        run(fixture)

"""Real producer, parent archive, socket framing, loopback pick client and FreeCAD.

The tests stand in for API authorization, the immutable confirmation lookup and
the saved-pick response. They never hand an uploaded document to FreeCAD.
"""

from base64 import b64decode, b64encode
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from functools import partial
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
import zipfile

import cadquery as cq

import selected_native_export as first
from selected_import_docs import make_documents
from selected_import_native import CASES, uid

from cad_samples.freecad_pcb import bridge
from cad_samples.freecad_pcb.archive import fingerprint, frozen, pin
from cad_samples.freecad_pcb.host import read_trial_artifact
from cad_samples.selected_drivers import continuation as cont, rect
from cad_samples.snapshot import digest


def wire(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":")).encode()


@contextmanager
def channel(owner, output, *, mode, port=1234):
    caller, host = socket.socketpair()

    def serve():
        with host:
            bridge.serve(host, owner, api_port=port, output_root=output, pocket_continuation=mode)

    with caller, caller.makefile("rb") as responses:
        caller.settimeout(60)
        thread = Thread(target=serve)
        thread.start()

        def send(job):
            raw = wire(job)
            caller.sendall(raw + b"\n")
            line = responses.readline(8 * 1024**2)
            if not line.endswith(b"\n"):
                raise AssertionError("Missing private reply")
            packet = json.loads(line)
            if packet.pop("wire_sha256") != sha256(raw).hexdigest():
                raise AssertionError("Wire digest mismatch")
            return packet

        try:
            yield send
        finally:
            caller.shutdown(socket.SHUT_WR)
            thread.join(15)
            if thread.is_alive():
                raise AssertionError("Private host did not stop")


@contextmanager
def saved_pick_server(pick):
    """The real _current client must send only the original annotation identifiers."""
    requests = []
    route = f"/v1/sessions/{pick['session_id']}/pcb-inspect"
    expected = {k: pick[k] for k in ("message_id", "attachment_id", "reference", "manifest_sha256")}

    class SavedPick(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(size))
            requests.append((self.path, body))
            if self.path != route or body != expected:
                self.send_error(409)
                return
            payload = wire(pick)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), SavedPick) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .05})
        thread.start()
        try:
            yield server.server_port, requests
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def live(folder, data):
    # Reuse the real first-generation import and edit fixture, enabling only
    # the new channel mode and adding the API's saved annotation identifiers.
    with patch.object(first, "channel", partial(channel, mode="live-v1")):
        with first.imported(folder, data) as (owner, pick, send, projection):
            pick["message_id"] = 1
            pick["normal"] = [0., 0., 1.]
            pick["reference"] = {"preview_id": pick["source_context"]["base_preview_id"], "kind": "face",
                                 "entity_id": "Body/" + pick["cad_reference"]["element_id"]}
            pick["anchor_mm"][0] += 1.25
            pick["anchor_mm"][1] -= .75
            yield owner, pick, send, projection


def next_job(project_id, pick, packet, step=1., confirmation=None):
    result, files, pair = packet["result"], packet["files"], packet["native"]
    proof = json.loads(b64decode(files["provenance.json"]))
    before = result["after_mm"]
    origin = dict(kind="candidate", request_id=result["request_id"], candidate_id=result["candidate_id"],
                  manifest_sha256=result["version"]["manifest_sha256"])
    archive = dict(root_version=proof["mark"]["root_version"], version=result["version"],
                   confirmation_id=confirmation or uid(), floor_reference=proof["pocket_floor_reference"],
                   manifest_base64=pair["manifest_base64"], fcstd_base64=pair["fcstd_base64"],
                   brep_base64=files["model.brep"], index_base64=files["geometry-index.json"])
    # Stand in for the API's validated preceding edge. The manifest being
    # checked cannot supply its own expected base.
    if result["parent"] != archive["root_version"]:
        archive["source_base_preview_id"] = result["parent"]["identity"]["preview_id"]
    decision = dict(kind="edit", driver_id="Pocket.Length", op="add", operand_mm=step,
                    selection_id=fingerprint([project_id, pick, origin, archive["confirmation_id"], uid()]))
    edge = dict(root_id=pick["source_context"]["base_preview_id"], parent_id=result["candidate_id"],
                before_mm=before, step_mm=step, after_mm=round(before + step, 2),
                total_mm=round(before + step - pick["driver"]["value_mm"], 2))
    return deepcopy(dict(kind=cont.KIND, project_id=project_id, request_id=uid(), inspection=pick,
                         origin=origin, expected_old_mm=before, decision=decision, lineage=edge,
                         parent_archive=archive))


def files_at(folder):
    return {p.relative_to(folder): digest(p) for p in folder.rglob("*") if p.is_file()}


@contextmanager
def observe_worker(job):
    """Observe the actual fixed process at its boundary, without replacing the worker."""
    parent = job["parent_archive"]
    original = b64decode(parent["fcstd_base64"])
    expected = parent["version"]["fcstd_sha256"]
    assert sha256(original).hexdigest() == expected
    run = subprocess.run
    seen = []

    def observe(command, **kw):
        assert command == ["/usr/bin/python3", "-I", "-B", str(rect.WORKER)]
        work = Path(kw["cwd"])
        assert {p.name for p in work.iterdir()} == {"parent.FCStd", "parent.sha256"}
        assert (work / "parent.FCStd").read_bytes() == original
        assert (work / "parent.sha256").read_text() == expected
        seen.append(json.loads(kw["input"]))
        result = run(command, **kw)
        assert (work / "parent.FCStd").read_bytes() == original
        return result

    with patch.object(subprocess, "run", side_effect=observe):
        yield seen


class Continuation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with TemporaryDirectory() as tmp:
            cls.old = Path(tmp)
            alpha, beta = (path.read_bytes() for path in make_documents(cls.old / "inputs"))
            cls.alpha, cls.beta = alpha, beta
            with live(cls.old / "service", alpha) as (owner, pick, send, projection):
                cls.project, cls.sid, cls.pick = owner.project_id, owner.session_id, deepcopy(pick)
                cls.root_data = (owner.tools._base / "model.FCStd").read_bytes()
                cls.parent = send(first.edit(pick, 2.))
                prior = files_at(cls.old / "service")
                cls.sibling = send(first.edit(pick, 1.5))
                now = files_at(cls.old / "service")
                if not prior.items() <= now.items() or projection.call_count != 2:
                    raise AssertionError("The sibling replaced an earlier artifact")
                cls.parent_job = next_job(cls.project, pick, cls.parent)
                # Keep a newer, equally deep sibling via another upstream edge.
                # The host directories and all live registrations go away below.
                confirmed = cls.parent_job["parent_archive"]["confirmation_id"]
                q = send(next_job(cls.project, pick, cls.parent, 1, confirmed))
                cls.chain_job = next_job(cls.project, pick, q, .5)
                before = files_at(cls.old / "service")
                other = send(next_job(cls.project, pick, cls.sibling, 1.5))
                cls.other_job = next_job(cls.project, pick, other, .5)
                if not before.items() <= files_at(cls.old / "service").items():
                    raise AssertionError("The newer branch modified an earlier file")
        if cls.old.exists():
            raise AssertionError("The original producer or upload survived")

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.output = self.work / "trials"
        self.resume = bridge.PocketResume(self.project, self.sid)

    def reject(self, packet, job):
        self.assertEqual(set(packet), {"result"})
        self.assertEqual(packet["result"], dict(request_id=job["request_id"], status="rejected",
                                                reason="verification_failed"))

    def check_child(self, output, packet, job, volume, remaining):
        self.assertEqual(set(packet), {"result", "files", "native"}, str(packet["result"].get("reason")))
        q, files, pair = packet["result"], packet["files"], packet["native"]
        parent = job["parent_archive"]
        p, root = parent["version"], parent["root_version"]
        pick, rid = job["inspection"], job["request_id"]
        edge = job["lineage"]
        before, after = edge["before_mm"], edge["after_mm"]
        dims = pick["binding"]["dims100"]
        area = dims[5] * dims[6] / 10000
        self.assertEqual(set(files), set(bridge.EVIDENCE))
        self.assertEqual(set(pair), {"schema", "fcstd_base64", "manifest_base64"})
        self.assertEqual(pair["schema"], "rect-pocket-native/v1")
        self.assertEqual(q["status"], "preview_only")
        self.assertIs(q["confirmation_required"], True)
        self.assertIs(q["write_supported"], False)
        self.assertEqual(q["request_id"], rid)
        self.assertEqual(q["parent"], p)
        self.assertEqual(q["origin"], job["origin"])
        self.assertEqual(q["root_id"], root["identity"]["preview_id"])
        self.assertNotEqual(q["root_id"], edge["root_id"])
        self.assertEqual(q["parent_id"], p["identity"]["preview_id"])
        for field in ("before_mm", "after_mm", "step_mm", "total_mm"):
            self.assertEqual(q[field], edge[field])
        self.assertEqual(q["pocket_depth_mm"], after)
        self.assertEqual(q["floor_z_mm"], -after)
        self.assertAlmostEqual(q["removed_mm3"], area * (after - before), delta=1e-4)
        snapshot = output / rid / "candidate/snapshot"
        version = pin(snapshot)
        self.assertEqual(q["version"], version)
        self.assertEqual(version["identity"]["model_uid"], p["identity"]["model_uid"])
        self.assertEqual(version["identity"]["version"], "rect-pocket-v2")
        self.assertEqual(q["candidate_id"], version["identity"]["preview_id"])
        for previous in (p, root):
            for key in ("fcstd_sha256", "manifest_sha256"):
                self.assertNotEqual(version[key], previous[key])
            for key in ("preview_id", "geometry_sha256"):
                self.assertNotEqual(version["identity"][key], previous["identity"][key])
        native = first.decoded(pair["fcstd_base64"], 32768)
        raw = first.decoded(pair["manifest_base64"], 65536)
        self.assertEqual(raw, (snapshot / "manifest.json").read_bytes())
        self.assertEqual(native, (snapshot / "model.FCStd").read_bytes())
        self.assertEqual(sha256(native).hexdigest(), version["fcstd_sha256"])
        self.assertEqual(sha256(raw).hexdigest(), version["manifest_sha256"])
        self.assertNotEqual(version["fcstd_sha256"], pick["binding"]["input_sha256"])
        manifest, index, shape = frozen(snapshot, version, binding=pick["binding"])
        self.assertEqual(manifest["base_preview_id"], p["identity"]["preview_id"])
        self.assertAlmostEqual(shape.Volume(), volume, delta=1e-4)
        self.assertEqual(len(shape.Solids()), 1)
        for name, content in files.items():
            self.assertEqual(b64decode(content), read_trial_artifact(output, request_id=rid, name=name))
        with self.assertRaises(ValueError):
            read_trial_artifact(output, request_id=rid, name="model.FCStd")
        proof = json.loads(b64decode(files["provenance.json"]))
        mark = proof["mark"]
        self.assertEqual(mark["source_version"], p)
        self.assertEqual(mark["root_version"], root)
        self.assertEqual(mark["origin"], job["origin"])
        self.assertEqual(proof["parent"], p)
        self.assertEqual(proof["root_fcstd_sha256"], root["fcstd_sha256"])
        self.assertEqual(proof["binding"], pick["binding"])
        self.assertEqual(proof["expected_old_mm"], before)
        self.assertEqual(proof["native_checks"], {"dependents": [], "dims100": [*dims[:7], round(before * 100)]})
        self.assertEqual(mark["inspection"], {k: pick[k] for k in cont._PICK})
        self.assertEqual(mark["selection"]["reference"], parent["floor_reference"])
        self.assertEqual(mark["selection"]["normal"], [0., 0., 1.])
        self.assertEqual(mark["selection"]["anchor_mm"], [*pick["anchor_mm"][:2], -before])
        self.assertNotEqual(mark["selection"]["reference"], pick["cad_reference"])
        self.assertEqual(proof["pocket_floor_reference"], rect.floor(shape, index, after, dims=dims)[0])
        self.assertEqual(mark["request_id"], rid)
        self.assertNotEqual(q["selection_id"], job["decision"]["selection_id"])
        self.assertEqual(q["selection_id"], mark["decision"]["selection_id"])
        self.assertEqual(mark["job_sha256"], q["job_sha256"])
        self.assertEqual(q["job_sha256"], fingerprint(cont._task(job, mark["selection"])))
        diff = json.loads(b64decode(files["diff/diff.json"]))
        self.assertEqual((diff["before"], diff["after"]), (p["identity"], version["identity"]))
        regions = diff["changes"][0]["regions"]
        self.assertIsNone(regions["added"])
        self.assertAlmostEqual(regions["removed"]["volume_mm3"], q["removed_mm3"], delta=1e-4)
        self.assertAlmostEqual(regions["removed"]["bbox_mm"]["max"][2], -before, delta=1e-5)
        self.assertAlmostEqual(regions["removed"]["bbox_mm"]["min"][2], -after, delta=1e-5)
        # Independently compare the exact incoming solid to the reopened child
        # and the exported change region. Equal volumes alone do not locate the cut.
        old = cq.Shape.importBrep(BytesIO(first.decoded(parent["brep_base64"], 65536)))
        cut = old.cut(shape)
        region = cq.Shape.importBrep(str(snapshot / "diff/removed/model.brep"))
        self.assertAlmostEqual(cut.Volume(), area * (after - before), delta=1e-4)
        for extra in (shape.cut(old), region.cut(cut), cut.cut(region)):
            self.assertAlmostEqual(extra.Volume(), 0, delta=1e-4)
        self.assertEqual(manifest["source"]["sha256"], cont._source_hash(root["fcstd_sha256"], after))
        if "source_base_preview_id" in parent:
            self.assertNotIn(parent["source_base_preview_id"], json.dumps(proof))
            previous = (json.loads(b64decode(parent["manifest_base64"])),
                        json.loads(b64decode(parent["index_base64"])), old)
            # The incoming manifest cannot self-certify its base during final verification.
            with self.assertRaisesRegex(ValueError, "Invalid direct parent measurement"):
                cont.verify_continuation(previous, mark, (snapshot, version),
                                         source_base_preview_id=root["identity"]["preview_id"])
        for secret in (parent["confirmation_id"], parent["fcstd_base64"], parent["index_base64"],
                       "source_base_preview_id", "parent_archive", "parent.FCStd", str(output)):
            self.assertNotIn(secret.encode(), wire(packet))
            self.assertNotIn(secret.encode(), (snapshot / "provenance.json").read_bytes())
            self.assertNotIn(secret.encode(), (output / rid / "result.json").read_bytes())

        saved = files_at(output)
        measured = first.measure_copy(native, expected_sha256=version["fcstd_sha256"])
        for record, extra in zip(measured, (0, .5, .5), strict=True):
            self.assertAlmostEqual(record[7], after + extra)
            self.assertAlmostEqual(record[-2], volume - area * extra, delta=1e-4)
            self.assertAlmostEqual(record[-1], remaining - extra)
        self.assertEqual(files_at(output), saved)
        print("FreeCAD", before, "→", after, "mm, step/total", edge["step_mm"], edge["total_mm"],
              "BREP removed", round(cut.Volume(), 5), "volume", volume, "floor", remaining,
              "parent", p["fcstd_sha256"], "child", version["fcstd_sha256"], flush=True)

    def exercise(self, tools, send, job, projection, output, volume, remaining):
        seen = len(tools.diagnostics)
        previous = projection.call_count
        with observe_worker(job) as calls:
            packet = send(job)
        self.assertEqual(set(packet), {"result", "files", "native"}, str(packet["result"].get("reason")))
        before = round(job["expected_old_mm"] * 100)
        after = round(job["lineage"]["after_mm"] * 100)
        self.assertEqual(calls, [[[*job["inspection"]["binding"]["dims100"][:7], before], after]])
        events = tools.diagnostics[seen:]
        self.assertTrue(all(e["request_id"] == job["request_id"] and e["outcome"] == "ok" for e in events))
        counts = Counter(e["stage"] for e in events)
        self.assertEqual(counts, dict(restore=1, reproject=1, native_inspect=1, freecad_process=1,
                                      edit=1, verify=1, recompute=3))
        self.assertEqual(projection.call_count, previous + 1)
        with (patch.object(cont, "_restore") as restore, patch.object(subprocess, "run") as worker,
              patch.object(cont, "_project") as projection_brep):
            self.assertEqual(send(job), packet)
            restore.assert_not_called()
            worker.assert_not_called()
            projection_brep.assert_not_called()
        self.assertEqual(projection.call_count, previous + 1)
        self.assertEqual(tools.diagnostics[seen:], events)
        print("Private line bytes", len(wire(job)) + 1, "events", dict(counts), "replay +0", flush=True)
        self.check_child(output, packet, job, volume, remaining)
        return packet

    def test_cold_selected_parent_despite_later_sibling(self):
        self.assertFalse(self.old.exists())
        self.assertEqual(self.parent["result"]["after_mm"], 6)
        self.assertEqual(self.sibling["result"]["after_mm"], 5.5)
        job = self.parent_job
        self.assertGreater(len(wire(job)), 65536)
        before = fingerprint([self.parent, self.sibling, job])
        with (saved_pick_server(self.pick) as (port, requests),
              channel(self.resume, self.output, mode="resume-v1", port=port) as send,
              patch.object(bridge, "_current", wraps=bridge._current) as api):
            q = self.exercise(self.resume, send, job, api, self.output, 45200, 5)
            self.assertEqual(len(requests), 1)
            self.assertEqual({d.name for d in self.output.iterdir() if d.is_dir()}, {job["request_id"]})
            self.assertEqual(fingerprint([self.parent, self.sibling, job]), before)
            self.assertFalse(self.old.exists())
            missing = next_job(self.project, self.pick, q)
            del missing["parent_archive"]["source_base_preview_id"]
            for crossed in (missing, first.edit(self.pick, 1),
                            {**job, "parent_archive": {**job["parent_archive"], "confirmation_id": uid()}}):
                self.reject(send(crossed), crossed)
            # The same confirmed P can produce a second independent branch.
            sibling = next_job(self.project, self.pick, self.parent, .5, job["parent_archive"]["confirmation_id"])
            branch = send(sibling)
            self.assertEqual(branch["result"]["after_mm"], 6.5)
            self.assertEqual(branch["result"]["parent"], self.parent["result"]["version"])
            self.assertEqual(send(job), q)
            seen = list(self.resume.diagnostics)
            rid = job["request_id"]
            for path in (self.output / f".{rid}.claim", self.output / rid / "result.json",
                         self.output / rid / "candidate/snapshot/model.FCStd"):
                with first.substitute(path, None):
                    self.reject(send(job), job)
            self.assertEqual(self.resume.diagnostics, seen)
            self.assertEqual(send(job), q)

    def test_cold_chain_replays_every_edge_through_generation_eight(self):
        self.assertFalse(self.old.exists())
        job = self.chain_job
        self.assertEqual(self.parent_job["expected_old_mm"], 6)
        self.assertEqual(job["expected_old_mm"], self.other_job["expected_old_mm"])
        self.assertNotEqual(job["origin"], self.other_job["origin"])
        selected, other = (cq.Shape.importBrep(BytesIO(first.decoded(row["parent_archive"]["brep_base64"], 65536)))
                           for row in (job, self.other_job))
        self.assertAlmostEqual(selected.cut(other).Volume(), 0, delta=1e-4)
        self.assertAlmostEqual(other.cut(selected).Volume(), 0, delta=1e-4)
        self.assertEqual(job["parent_archive"]["source_base_preview_id"], self.parent["result"]["candidate_id"])
        self.assertEqual(self.other_job["parent_archive"]["source_base_preview_id"],
                         self.sibling["result"]["candidate_id"])
        self.assertNotIn("source_base_preview_id", self.parent_job["parent_archive"])
        versions = fingerprint([self.parent, self.sibling, self.chain_job, self.other_job])
        saved = []
        with (saved_pick_server(self.pick) as (port, requests),
              channel(self.resume, self.output, mode="resume-v1", port=port) as send,
              patch.object(bridge, "_current", wraps=bridge._current) as api):
            # The API owns the branch limit. Exercise the same bounded private
            # frame for every direct edge it can dispatch, including the last.
            for generation in range(3, 9):
                with self.subTest(generation=generation):
                    archive = job["parent_archive"]
                    self.assertEqual(set(archive), set(self.parent_job["parent_archive"]) | {"source_base_preview_id"})
                    self.assertLessEqual(len(wire(job)) + 1, cont.MAX_LINE)
                    self.assertEqual(job["expected_old_mm"], 7 + (generation - 3) * .5)
                    self.assertEqual(job["lineage"]["step_mm"], .5)
                    after = 7 + (generation - 2) * .5
                    self.assertEqual(job["lineage"]["total_mm"], after - 4)
                    child = self.exercise(self.resume, send, job, api, self.output, 48000 - 400 * after, 12 - after)
                    self.assertEqual(child["result"]["after_mm"], after)
                    self.assertAlmostEqual(child["result"]["removed_mm3"], 200, delta=1e-4)
                    saved.append((job, child))
                    if generation < 8:
                        job = next_job(self.project, self.pick, child, .5)
                        self.assertEqual(job["parent_archive"]["source_base_preview_id"],
                                         archive["version"]["identity"]["preview_id"])
            self.assertEqual(len(requests), 6)
            self.assertEqual(len(list(self.output.glob("*/candidate/snapshot"))), 6)
            events, files = list(self.resume.diagnostics), files_at(self.output)
            with patch.object(subprocess, "run") as worker:
                # A valid, equally deep sibling cannot reuse a completed request ID.
                crossed = {**self.other_job, "request_id": self.chain_job["request_id"]}
                self.reject(send(crossed), crossed)
                for original, child in reversed(saved):
                    self.assertEqual(send(original), child)
                worker.assert_not_called()
            self.assertEqual(self.resume.diagnostics, events)
            self.assertEqual(files_at(self.output), files)
            self.assertEqual(len(requests), 6)
            self.assertFalse(self.old.exists())
        self.assertEqual(fingerprint([self.parent, self.sibling, self.chain_job, self.other_job]), versions)
        print("Cold generations 3-8, independent reopen per edge, 6 historical replays +0",
              dict(Counter(e["stage"] for e in events)), flush=True)

    def test_live_beta_keeps_root_and_parent(self):
        with live(self.work, self.beta) as (owner, pick, send, projection):
            parent = send(first.edit(pick, CASES[1][2]))
            before = files_at(self.work)
            job = next_job(owner.project_id, pick, parent)
            prior_id = parent["result"]["request_id"]
            with (first.substitute(self.work / "producer", None), first.substitute(self.output / prior_id, None),
                  first.substitute(self.output / f".{prior_id}.claim", None)):
                q = self.exercise(owner.tools, send, job, projection, self.output, 23637, 3.25)
                self.assertFalse((self.output / prior_id).exists())
                self.assertFalse((self.work / "producer").exists())
            self.assertTrue(before.items() <= files_at(self.work).items())
            self.assertEqual(send(job), q)
            # A sealed continuation can itself be selected. No other upstream
            # or missing registration can stand in for the producer's pin.
            third = next_job(owner.project_id, pick, q, .5)
            bad = deepcopy(third)
            bad["parent_archive"]["source_base_preview_id"] = self.sibling["result"]["candidate_id"]
            previous = projection.call_count
            self.reject(send(bad), bad)
            self.assertEqual(projection.call_count, previous)
            before = files_at(self.work)
            with (first.substitute(self.output / job["request_id"], None),
                  first.substitute(self.output / f".{job['request_id']}.claim", None)):
                self.exercise(owner.tools, send, third, projection, self.output, 23523, 2.75)
            self.assertTrue(before.items() <= files_at(self.work).items())
            self.assertEqual(send(job), q)
            swapped = next_job(owner.project_id, pick, self.parent)
            self.reject(send(swapped), swapped)
            with patch.object(owner, "_children", {}):
                self.reject(send(job), job)
            wrong_parent = deepcopy(job)
            wrong_parent["origin"]["request_id"] = uid()
            wrong_parent["request_id"] = uid()
            self.reject(send(wrong_parent), wrong_parent)
            root_request = {**first.edit(pick, .5), "request_id": job["request_id"]}
            self.reject(send(root_request), root_request)

    def test_live_only_registers_fully_sealed_continuations(self):
        with live(self.work, self.alpha) as (owner, pick, send, _):
            p = send(first.edit(pick, 2.))
            job = next_job(owner.project_id, pick, p)
            pins = dict(owner._children)
            self.assertEqual(set(pins), {p["result"]["request_id"]})
            # A complete local receipt with a failed native seal grants no pin.
            with patch.object(bridge, "sealed_continuation", side_effect=ValueError) as seal:
                self.reject(send(job), job)
                seal.assert_called_once()
            self.assertTrue((self.output / job["request_id"] / "result.json").exists())
            self.assertEqual(owner._children, pins)
            # Incomplete worker claims cannot be registered or replayed as successes.
            failed = next_job(owner.project_id, pick, p, .5, job["parent_archive"]["confirmation_id"])
            with patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(1, "fixed worker")) as run:
                self.reject(send(failed), failed)
                self.reject(send(failed), failed)
                run.assert_called_once()
            self.assertFalse((self.output / failed["request_id"] / "result.json").exists())
            self.assertEqual(owner._children, pins)

    def test_wrong_upstream_and_swapped_archives_stop_before_freecad(self):
        job, other = self.chain_job, self.other_job
        a, b = job["parent_archive"], other["parent_archive"]
        root = a["root_version"]["identity"]["preview_id"]
        current = a["version"]["identity"]["preview_id"]
        base, sibling = a["source_base_preview_id"], b["source_base_preview_id"]
        self.assertEqual(len({root, current, base, sibling}), 4)
        self.assertEqual(job["expected_old_mm"], 7.)
        self.assertEqual(a["floor_reference"]["element_id"], b["floor_reference"]["element_id"])
        self.assertNotEqual(a["floor_reference"], b["floor_reference"])
        faults = []

        def altered(original=job, **changes):
            copy = deepcopy(original)
            copy["request_id"] = uid()
            copy["parent_archive"].update(changes)
            faults.append(copy)
            return copy

        missing = altered()
        del missing["parent_archive"]["source_base_preview_id"]
        for bad in (None, False, [], {}, "", uid(), "preview-" + "A" * 64, base + "\n", base[:-1],
                    root, current, sibling):
            altered(source_base_preview_id=bad)
        altered(self.parent_job, source_base_preview_id=root)
        altered(self.parent_job, source_base_preview_id=sibling)
        altered(other, source_base_preview_id=base)
        altered(extra=base)
        altered(ancestors=[base])
        altered()["source_base_preview_id"] = base
        for field in ("floor_reference", "manifest_base64", "index_base64"):
            altered(**{field: b[field]})
        for field in ("fcstd_base64", "brep_base64"):
            altered(**{field: self.parent_job["parent_archive"][field]})
        # Preserve the expected P edge but replace Q's manifest base and
        # update both outer digests, so a digest-only check would miss it.
        swapped = altered()
        raw = json.loads(b64decode(a["manifest_base64"]))
        raw["base_preview_id"] = sibling
        data = wire(raw)
        swapped["parent_archive"]["manifest_base64"] = b64encode(data).decode()
        swapped["parent_archive"]["version"]["manifest_sha256"] = sha256(data).hexdigest()
        swapped["origin"]["manifest_sha256"] = sha256(data).hexdigest()
        # Exactly one millimetre of stock can remain, checked here at admission only.
        limit = deepcopy(job)
        limit["decision"]["operand_mm"] = 4
        limit["lineage"].update(step_mm=4, after_mm=11, total_mm=7)
        self.assertEqual(cont._request(self.resume, self.resume, limit), (700, 1100, base))
        over_limit = []
        for step in (4.01, 5.):
            invalid = altered()
            invalid["decision"]["operand_mm"] = step
            invalid["lineage"].update(step_mm=step, after_mm=round(7 + step, 2), total_mm=round(3 + step, 2))
            over_limit.append(invalid["request_id"])
        with (channel(self.resume, self.output, mode="resume-v1") as send,
              patch.object(bridge, "_current", side_effect=lambda port, pick: pick == self.pick),
              patch.object(subprocess, "run") as worker):
            for index, wrong in enumerate(faults):
                with self.subTest(case=index):
                    self.reject(send(wrong), wrong)
            worker.assert_not_called()
        failures = {e["request_id"]: e["stage"] for e in self.resume.diagnostics if e["outcome"] == "failed"}
        for suspect in (missing, swapped):
            self.assertEqual(failures[suspect["request_id"]], "restore")
        self.assertTrue(set(over_limit).isdisjoint(e["request_id"] for e in self.resume.diagnostics))
        self.assertFalse(self.output.exists())
        print(len(faults), "invalid parent edges, archived inputs or increments, no CAD process", flush=True)

    def test_no_worker_for_wrong_source_or_damaged_archive(self):
        p = self.parent_job
        a = p["parent_archive"]
        brother = next_job(self.project, self.pick, self.sibling)
        b = brother["parent_archive"]
        self.assertEqual(a["floor_reference"]["element_id"], b["floor_reference"]["element_id"])
        self.assertEqual(a["floor_reference"]["element_id"], self.pick["cad_reference"]["element_id"])
        self.assertNotEqual(a["floor_reference"], b["floor_reference"])

        def change(path, value):
            result = deepcopy(p)
            result["request_id"] = uid()
            fields = path.split(".")
            target = result
            for key in fields[:-1]:
                target = target[key]
            target[fields[-1]] = value
            return result

        def substitute_member(result, field, name, data):
            # Keep all outer lengths and digests consistent to exercise the
            # actual generated-document, index and material checks.
            archive = result["parent_archive"]
            manifest = json.loads(b64decode(archive["manifest_base64"]))
            manifest["artifacts"][name] = dict(bytes=len(data), sha256=sha256(data).hexdigest())
            archive[field] = b64encode(data).decode("ascii")
            raw = wire(manifest)
            archive["manifest_base64"] = b64encode(raw).decode("ascii")
            result["origin"]["manifest_sha256"] = archive["version"]["manifest_sha256"] = sha256(raw).hexdigest()
            if field == "fcstd_base64":
                archive["version"]["fcstd_sha256"] = sha256(data).hexdigest()
            return result

        bad = [
            ("project_id", uid()), ("inspection.session_id", uid()), ("request_id", "../bad"),
            ("inspection.anchor_mm", [24, 14, -6]), ("inspection.normal", [0, 0, -1]),
            ("inspection.source_context.source_commit_id", "2" * 40),
            ("inspection.cad_reference", a["floor_reference"]), ("inspection.extra", "untrusted"),
            ("origin.candidate_id", brother["origin"]["candidate_id"]),
            ("origin.request_id", "bad"), ("origin.extra", "model.FCStd"),
            ("parent_archive.confirmation_id", None), ("parent_archive.floor_reference", self.pick["cad_reference"]),
            ("parent_archive.floor_reference", b["floor_reference"]), ("parent_archive.path", "/tmp/other"),
            ("parent_archive.version.identity.part_id", "Stock"),
            ("parent_archive.root_version.fcstd_sha256", "0" * 64),
            ("parent_archive.root_version.manifest_sha256", "0" * 64),
            ("parent_archive.version.fcstd_sha256", a["root_version"]["fcstd_sha256"]),
            ("parent_archive.version.fcstd_sha256", self.pick["binding"]["input_sha256"]),
            ("parent_archive.version.unexpected", True), ("parent_archive.version", a["root_version"]),
            ("expected_old_mm", 4), ("lineage.total_mm", 1), ("lineage.parent_id", uid()),
            ("decision.op", "set"), ("decision.driver_id", "Stock.Height"), ("decision.operand_mm", True),
            ("decision.path", "model.FCStd"), ("program", "untrusted"),
        ]
        faults = [(path, change(path, value)) for path, value in bad]
        for field, cap in (("fcstd_base64", 32768), ("manifest_base64", 65536),
                           ("index_base64", 65536), ("brep_base64", 65536)):
            for value in ("", "%%", a[field][:-4], b[field], b64encode(b"x" * (cap + 1)).decode("ascii")):
                faults.append((field, change("parent_archive." + field, value)))
        wrong_depth = change("expected_old_mm", 5.5)
        wrong_depth["lineage"].update(before_mm=5.5, after_mm=6.5, total_mm=2.5)
        faults.append(("coherent wrong old depth", wrong_depth))
        for step in (-1, 0, .001, 5.01, 6):
            faults.append(("step " + str(step), next_job(self.project, self.pick, self.parent, step)))
        limit = next_job(self.project, self.pick, self.parent, 5.)
        self.assertEqual(cont._request(self.resume, self.resume, limit),
                         (600, 1100, a["root_version"]["identity"]["preview_id"]))

        altered = BytesIO()
        with (zipfile.ZipFile(BytesIO(b64decode(a["fcstd_base64"]))) as src,
              zipfile.ZipFile(altered, "w", zipfile.ZIP_DEFLATED) as dest):
            for member in src.namelist():
                data = src.read(member)
                if member == "Document.xml":
                    data = data.replace(b"PartDesign::Pocket", b"PartDesign::Unknown")
                dest.writestr(member, data)
        for label, data in (("unsupported", altered.getvalue()), ("wrong old child", b64decode(b["fcstd_base64"])),
                            ("root", self.root_data), ("upload", self.alpha)):
            faults.append((label, substitute_member(change("request_id", uid()), "fcstd_base64", "model.FCStd", data)))

        index = json.loads(b64decode(a["index_base64"]))
        row = next(r for r in index["faces"] if r["reference"] == a["floor_reference"])
        for key in ("glb_node", "stl_triangle_start", "triangle_count"):
            row[key] += 1
            faults.append((key, substitute_member(
                change("request_id", uid()), "index_base64", "geometry-index.json", wire(index))))
            row[key] -= 1
        row["description"]["area_mm2"] += 1
        faults.append(("index disagrees with BREP", substitute_member(
            change("request_id", uid()), "index_base64", "geometry-index.json", wire(index))))
        # Also bind the sibling's BREP digest throughout the true P index.
        # The numeric descriptions still identify P. Only kernel readback can tell.
        result = change("request_id", uid())
        changed = result["parent_archive"]
        new_hash = b["version"]["identity"]["geometry_sha256"]
        changed["version"]["identity"]["geometry_sha256"] = new_hash
        changed["floor_reference"]["geometry_sha256"] = new_hash
        index = json.loads(b64decode(a["index_base64"]))
        index["identity"]["geometry_sha256"] = new_hash
        for row in index["faces"] + index["edges"]:
            row["reference"]["geometry_sha256"] = new_hash
        substitute_member(result, "index_base64", "geometry-index.json", wire(index))
        substitute_member(result, "brep_base64", "model.brep", b64decode(b["brep_base64"]))
        raw = json.loads(b64decode(changed["manifest_base64"]))
        raw["identity"]["geometry_sha256"] = new_hash
        changed["manifest_base64"] = b64encode(wire(raw)).decode()
        result["origin"]["manifest_sha256"] = changed["version"]["manifest_sha256"] = sha256(wire(raw)).hexdigest()
        faults.append(("sibling BREP at same ordinal", result))

        with (channel(self.resume, self.output, mode="resume-v1") as send,
              patch.object(bridge, "_current", side_effect=lambda port, proposal: proposal == self.pick),
              patch.object(subprocess, "run") as process):
            for number, (label, job) in enumerate(faults):
                with self.subTest(case=number, fault=label):
                    self.reject(send(job), job)
            with patch.object(bridge, "_current", return_value=False):
                self.reject(send(p), p)
            process.assert_not_called()
        self.assertFalse(self.output.exists())
        self.assertFalse({"edit", "freecad_process"} & {e["stage"] for e in self.resume.diagnostics})
        print(len(faults), "bad sources/archives, stale selection, +5 mm allowed by range only, no CAD process")

    def test_handoff_never_adopts_existing_claims_or_retries_failed_execution(self):
        job = deepcopy(self.parent_job)
        rid = job["request_id"]
        self.output.mkdir()
        (self.output / f".{rid}.claim").write_text("0" * 64 + "\n")
        with (channel(self.resume, self.output, mode="resume-v1") as send,
              patch.object(bridge, "_current", return_value=True) as projection,
              patch.object(subprocess, "run") as process):
            self.reject(send(job), job)
            projection.assert_not_called()
            process.assert_not_called()
            # A controlled process failure after the durable claim must not
            # leave a candidate or initiate another worker on replay.
            job["request_id"] = uid()
            process.side_effect = subprocess.CalledProcessError(1, "fixed worker")
            self.reject(send(job), job)
            self.reject(send(job), job)
            projection.assert_called_once()
            process.assert_called_once()
            self.assertFalse(list(self.output.rglob("candidate")))
            self.assertFalse(list(self.output.rglob("model.FCStd")))
            self.assertEqual(len((self.output / f".{job['request_id']}.claim").read_text().splitlines()), 1)

    def test_framing_and_duplicate_fields(self):
        def frame(raw, *, enabled=True):
            left, right = socket.socketpair()
            owner = self.resume if enabled else bridge.PocketImport(
                self.work / "producer", self.project, self.sid, first.VERIFIED_PACKAGE)

            def serve():
                with right:
                    bridge.serve(right, owner, api_port=1234, output_root=self.output,
                                 pocket_continuation="resume-v1" if enabled else None)

            with left:
                left.settimeout(20)
                thread = Thread(target=serve)
                thread.start()
                try:
                    left.sendall(raw)
                    left.shutdown(socket.SHUT_WR)
                    with left.makefile("rb") as incoming:
                        return incoming.readline(65536)
                except (BrokenPipeError, ConnectionResetError):
                    return b""
                finally:
                    thread.join(10)
                    self.assertFalse(thread.is_alive())

        raw = wire(self.parent_job)
        extended = wire(self.chain_job)
        key = b'"source_base_preview_id":'
        other = wire({"kind": "other", "request_id": uid()})
        cases = (raw, raw[:-2] + b"\n", raw.ljust(cont.MAX_LINE) + b"\n",
                 other.ljust(65536) + b"\n", wire({**self.parent_job, "kind": "other"}) + b"\n",
                 b'{"kind":null,' + raw[1:] + b"\n",
                 extended.replace(key, key + b"null," + key) + b"\n",
                 raw.replace(b'"parent_archive":{', b'"parent_archive":{"version":null,') + b"\n")
        with patch.object(bridge, "_current", return_value=False) as projection:
            for number, malformed in enumerate(cases):
                with self.subTest(frame=number):
                    self.assertEqual(frame(malformed), b"")
            self.assertEqual(frame(raw + b"\n", enabled=False), b"")
            projection.assert_not_called()
            self.assertEqual(json.loads(frame(other.ljust(65535) + b"\n"))["result"]["status"], "rejected")
            maximum = raw.ljust(cont.MAX_LINE - 1)
            response = json.loads(frame(maximum + b"\n"))
            self.assertEqual(response.pop("wire_sha256"), sha256(maximum).hexdigest())
            self.reject(response, self.parent_job)
            projection.assert_called_once()
        self.assertFalse(self.output.exists())

    def test_launcher_does_not_inherit_or_mix_modes(self):
        # Observe only environment and argv. No API, key lookup or HTTP server.
        class Intercepted(Exception):
            pass

        data, web = self.work / "data", self.work / "web"
        data.mkdir()
        web.mkdir()
        (data / "state.sqlite3").write_bytes(b"controlled launcher test")
        private = self.work / "access"
        private.write_bytes(b"temporary-test-access")
        private.chmod(0o600)
        live_owner = bridge.PocketImport(self.work / "producer", self.project, self.sid, first.VERIFIED_PACKAGE)

        def launch(tools, mode, **kw):
            options = dict(api_bin=Path("/usr/bin/false"), web_dir=web, data_dir=data,
                           project_id=self.project, output_root=self.output, agent_mode="responses-v1",
                           agent_session_id=self.sid, provider_access_file=private, pocket_continuation=mode)
            with bridge.local_api(tools, **{**options, **kw}):
                self.fail("Unexpected real launch")

        switch = "MARKER_SELECTED_POCKET_CONTINUATION"
        with (patch.dict(os.environ, {switch: "resume-v1", "MARKER_SELECTED_IMPORT": "other"}),
              patch.object(subprocess, "Popen", side_effect=Intercepted) as spawn):
            for owner, mode in ((live_owner, None), (live_owner, "live-v1"), (self.resume, "resume-v1")):
                with self.assertRaises(Intercepted):
                    launch(owner, mode)
                env = spawn.call_args.kwargs["env"]
                self.assertEqual(env.get(switch), mode)
                self.assertEqual(env["MARKER_SELECTED_IMPORT"], "rect-pocket-v1")
                self.assertEqual(env["MARKER_SELECTED_AGENT_SESSION_ID"], self.sid)
                self.assertEqual(env["MARKER_PCB_TRIAL_PROJECT_ID"], self.project)
                self.assertEqual(env["MARKER_PCB_TRIAL_TRANSPORT"], "socketpair-v1")
                self.assertEqual(env["MARKER_SELECTED_AGENT_MODE"], "responses-v1")
                self.assertIn("--single-worker", spawn.call_args.args[0])
                self.assertIn("127.0.0.1:0", spawn.call_args.args[0])
            spawn.reset_mock()
            for owner, mode in ((live_owner, "resume-v1"), (self.resume, "live-v1"), (self.resume, None),
                                (self.resume, "history-v1")):
                with self.assertRaises(ValueError):
                    launch(owner, mode)
            for kw in (dict(project_id=uid()), dict(agent_session_id=uid()), dict(provider_access_file=None),
                       dict(agent_mode="replay-v1"), dict(output_root=data / "trials"), dict(output_root=web / "x")):
                with self.assertRaises(ValueError):
                    launch(self.resume, "resume-v1", **kw)
            with first.substitute(data / "state.sqlite3", "symlink"), self.assertRaises(ValueError):
                launch(self.resume, "resume-v1")
            self.output.mkdir()
            (self.output / "unrelated").touch()
            with self.assertRaises(ValueError):
                launch(self.resume, "resume-v1")
            spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)

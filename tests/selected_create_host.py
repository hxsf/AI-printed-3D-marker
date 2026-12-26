"""No input document. Real Unix socket, FreeCAD, snapshot, selection and child seals.

The API's scoped IDs, saved-annotation reply and confirmation lookup are
controlled fixtures. The root and every parent file come from the real worker.
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import cadquery as cq

import selected_continuation_host as chain
import selected_native_export as first
from selected_import_native import pick_for, uid
from cad_samples.freecad_pcb import bridge
from cad_samples.freecad_pcb.archive import frozen, pin
from cad_samples.selected_drivers import rect


KIND = "rect-pocket-create-v1"
FEATURES = "662863474efd8eeb87a2077aa55dc9ead20cf2c634dad6c06c725a5bf8401ac0"
ALPHA = [8400, 5400, 1300, 2900, 1800, 2600, 1800, 400]
BETA = [7250, 4350, 950, 2600, 1500, 2050, 1350, 275]


def create_job(owner, dims):
    spec = sha256(chain.wire([KIND, dims])).hexdigest()
    return dict(kind=KIND, request_id=uid(), project_id=owner.project_id, session_id=owner.session_id,
                dims100=dims, input_sha256=spec)


def saved_pick(owner):
    pick = pick_for(owner.tools)
    context = dict(base_preview_id=uid(), source_commit_id="1" * 40, expected_input_revision=1)
    reference = dict(preview_id=context["base_preview_id"], kind="face",
                     entity_id="Body/" + pick["cad_reference"]["element_id"])
    pick.update(session_id=owner.session_id, message_id=1, attachment_id=uid(), source_context=context,
                intent="inspect", write_supported=False, cad_identity=owner.tools._version["identity"],
                feature="Pocket", normal=[0., 0., 1.], missing_measurements=["operand_mm"], reference=reference,
                driver=dict(name="Pocket.Length", value_mm=owner.tools.binding["dims100"][-1] / 100,
                            frame="assembly", axis="Z", dependents=[]))
    return pick


class CreateHost(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.owner = bridge.PocketImport(self.work / "producer", uid(), uid(), first.VERIFIED_PACKAGE, create=True)
        self.output = self.work / "trials"

    def produce(self, send, job, dims, target, parent=None):
        run = subprocess.run

        def observe(command, **kwargs):
            self.assertEqual(command, ["/usr/bin/python3", "-I", "-B", str(rect.WORKER)])
            self.assertEqual(json.loads(kwargs["input"]), [dims, target])
            work = Path(kwargs["cwd"])
            inventory = {"parent.FCStd", "parent.sha256"} if parent else set()
            self.assertEqual({p.name for p in work.iterdir()}, inventory)
            if parent:
                self.assertEqual((work / "parent.FCStd").read_bytes(), parent)
                self.assertEqual((work / "parent.sha256").read_text(), sha256(parent).hexdigest())
            return run(command, **kwargs)

        with patch.object(subprocess, "run", side_effect=observe) as worker:
            result = send(job)
            worker.assert_called_once()
        return result

    def measure(self, version, files, encoded, dims):
        """Pin both byte streams, reopen and edit a copy independently, then reread its saved state."""
        native = first.decoded(encoded, 32768)
        brep = first.decoded(files["model.brep"], 65536)
        self.assertEqual(sha256(brep).hexdigest(), version["identity"]["geometry_sha256"])
        shape = cq.Shape.importBrep(BytesIO(brep))
        self.assertTrue(shape.isValid())
        self.assertEqual((len(shape.Solids()), len(shape.Faces()), len(shape.Edges())), (1, 11, 24))
        length, width, stock, x, y, dx, dy, depth = (v / 100 for v in dims)
        area = dx * dy
        volume = length * width * stock - area * depth
        self.assertAlmostEqual(shape.Volume(), volume, delta=1e-4)
        readings = first.measure_copy(native, expected_sha256=version["fcstd_sha256"])
        for record, d in zip(readings, (depth, depth + .5, depth + .5), strict=True):
            expected = [length, width, stock, x, y, dx, dy, d, -d, -d, area, volume - area * (d - depth), stock - d]
            for actual, value in zip(record, expected, strict=True):
                self.assertAlmostEqual(actual, value, delta=1e-5)
        print("FreeCAD independent reopen", depth, "mm, volume", round(readings[0][-2], 6),
              "floor", round(readings[0][-1], 6), "copy +0.5 saved and reopened", flush=True)
        return native, shape

    def check_root(self, packet, job):
        owner, dims = self.owner, job["dims100"]
        self.assertEqual(set(packet), {"result", "snapshot"})
        tools, package = owner.tools, packet["snapshot"]
        self.assertIs(type(tools), rect.RectPocketTools)
        self.assertEqual(owner._prepared, (owner.project_id, owner.session_id, tools))
        root = pin(tools._base)
        self.assertEqual(packet["result"], dict(request_id=job["request_id"], status="prepared",
                                                input_sha256=job["input_sha256"], version=root))
        self.assertEqual(root["identity"]["model_uid"], "local-pocket-" + job["request_id"])
        self.assertEqual(tools.binding, dict(kind="rect-pocket-v1", chain_sha256=FEATURES,
                                             input_sha256=job["input_sha256"], dims100=dims))
        self.assertNotEqual(root["fcstd_sha256"], job["input_sha256"])
        self.assertEqual(set(package), {"manifest_base64", "artifacts", "source_files"})
        self.assertEqual(first.decoded(package["manifest_base64"], 65536),
                         (tools._base / "manifest.json").read_bytes())
        manifest, index, shape = frozen(tools._base, root, binding=tools.binding)
        self.assertIsNone(manifest["base_preview_id"])
        files = package["artifacts"]
        self.assertEqual(set(files), set(manifest["artifacts"]))
        required = {"model.FCStd", "section/section.brep", "section/section.json", *first.REVIEW}
        self.assertTrue(required <= files.keys())
        for name, entry in manifest["artifacts"].items():
            raw = first.decoded(files[name], entry["bytes"])
            self.assertEqual(sha256(raw).hexdigest(), entry["sha256"])
        self.assertEqual(first.decoded(package["source_files"]["model.py"], 128),
                         f'ROOT_SHA256 = "{root["fcstd_sha256"]}"\n'.encode())
        parent, old = self.measure(root, files, files["model.FCStd"], dims)
        self.assertFalse(self.output.exists())
        pick = saved_pick(owner)
        self.assertEqual(pick["cad_reference"], rect.floor(shape, index, dims[-1] / 100, dims=dims)[0])
        self.assertEqual(pick["anchor_mm"], [dims[0] / 200, dims[1] / 200, -dims[-1] / 100])
        return root, parent, old, pick

    def exercise(self, dims, *steps):
        owner = self.owner
        job = create_job(owner, dims)
        self.assertFalse(owner.root.exists() or self.output.exists())
        with (chain.channel(owner, self.output, mode="live-v1") as send,
              patch.object(rect, "parse", side_effect=AssertionError("Unexpected upload parser")) as parser):
            packet = self.produce(send, job, dims, dims[-1])
            root, parent, old, pick = self.check_root(packet, job)
            tools = owner.tools
            original = chain.files_at(owner.root)
            prior, before = root, dims[-1]
            child = None

            def current(port, query):
                return port == 1234 and query == pick

            with patch.object(bridge, "_current", side_effect=current) as api:
                for at, step in enumerate(steps, 1):
                    edit = (first.edit(pick, step / 100) if child is None else
                            chain.next_job(owner.project_id, pick, child, step / 100))
                    retained = chain.files_at(self.output)
                    after = before + step
                    child = self.produce(send, edit, [*dims[:7], before], after, parent)
                    self.assertEqual(api.call_count, at)
                    result, files = child["result"], child["files"]
                    self.assertEqual(result["status"], "preview_only")
                    self.assertTrue(result["confirmation_required"])
                    self.assertFalse(result["write_supported"])
                    self.assertEqual(result["parent"], prior)
                    self.assertEqual(result["origin"], edit.get("origin"))
                    self.assertEqual(result["root_id"], root["identity"]["preview_id"])
                    self.assertEqual(result["parent_id"], prior["identity"]["preview_id"])
                    self.assertEqual(result["total_mm"], (after - dims[-1]) / 100)
                    proof = json.loads(first.decoded(files["provenance.json"], 65536))
                    self.assertEqual(proof["binding"], tools.binding)
                    self.assertEqual(proof["root_fcstd_sha256"], root["fcstd_sha256"])
                    self.assertEqual(proof["mark"]["selection"]["anchor_mm"], [*pick["anchor_mm"][:2], -before / 100])
                    floor = edit["parent_archive"]["floor_reference"] if at > 1 else pick["cad_reference"]
                    self.assertEqual(proof["mark"]["selection"]["reference"], floor)
                    prior = pin(self.output / edit["request_id"] / "candidate/snapshot")
                    self.assertEqual(result["version"], prior)
                    manifest = first.decoded(child["native"]["manifest_base64"], 65536)
                    self.assertEqual(sha256(manifest).hexdigest(), prior["manifest_sha256"])
                    self.assertEqual(json.loads(manifest)["base_preview_id"], result["parent_id"])
                    parent, shape = self.measure(prior, files, child["native"]["fcstd_base64"], [*dims[:7], after])
                    cut = old.cut(shape)
                    self.assertAlmostEqual(cut.Volume(), dims[5] * dims[6] * step / 1e6, delta=1e-4)
                    self.assertAlmostEqual(shape.cut(old).Volume(), 0, delta=1e-4)
                    self.assertAlmostEqual(result["removed_mm3"], cut.Volume(), delta=1e-4)
                    self.assertTrue(retained.items() <= chain.files_at(self.output).items())
                    saved = chain.files_at(self.output)
                    events = list(tools.diagnostics)
                    self.assertEqual(send(edit), child)
                    self.assertEqual((tools.diagnostics, api.call_count), (events, at))
                    self.assertEqual(chain.files_at(self.output), saved)
                    print("BREP cut", round(cut.Volume(), 6), "mm³, replay +0", flush=True)
                    old, before = shape, after
            self.assertEqual(chain.files_at(owner.root), original)
            parser.assert_not_called()
            counts = Counter(e["stage"] for e in tools.diagnostics)
            self.assertTrue(all(e["outcome"] == "ok" for e in tools.diagnostics))
            self.assertEqual(counts["build_root"], 1)
            self.assertEqual(counts["edit"], len(steps))
            self.assertEqual(counts["freecad_process"], 1 + len(steps))
            self.assertEqual(counts["recompute"], 4 + 3 * len(steps))
            print("Root frame bytes", len(chain.wire(job)) + 1, "host calls", dict(counts), flush=True)
        with self.assertRaises(ValueError):
            owner.prepare(job)

    def test_alpha_and_confirmed_child(self):
        self.assertEqual(create_job(self.owner, ALPHA)["input_sha256"],
                         "8f2a2f8e3031ec5cd00f1a3d4b40109d93d4b6e275f7ff67cdc45fcc35b58fd9")
        self.exercise(ALPHA, 150, 50)

    def test_beta(self):
        self.assertEqual(create_job(self.owner, BETA)["input_sha256"],
                         "f758a79f0db96ea3ba0c4b48eb36ad89c756ad17293b66f8e08855a6d677a727")
        self.exercise(BETA, 75)

    def test_change_one_dimension_and_recenter(self):
        dims = ALPHA.copy()
        dims[5] += 2
        dims[3] -= 1
        self.exercise(dims, 25)

    def frames(self, owner, raw, mode="live-v1"):
        """Collect all replies, including a clean close on malformed or duplicate initialization."""
        caller, host = socket.socketpair()

        def serve():
            with host:
                bridge.serve(host, owner, api_port=1234, output_root=self.output, pocket_continuation=mode)

        with caller, caller.makefile("rb") as incoming, ThreadPoolExecutor(1) as pool:
            caller.settimeout(60)
            done = pool.submit(serve)
            caller.sendall(raw)
            caller.shutdown(socket.SHUT_WR)
            replies = incoming.read(8 * 1024**2 + 1)
            done.result(timeout=5)
            return replies

    def test_exact_frame_limit_and_single_root(self):
        # Maximum stock, exactly 1 mm on each side, one hundredth left to deepen.
        dims = [20000, 20000, 5000, 100, 100, 19800, 19800, 4899]
        job = create_job(self.owner, dims)
        raw = chain.wire(job).ljust(65535)
        second = chain.wire(create_job(self.owner, ALPHA))
        result = json.loads(self.frames(self.owner, raw + b"\n" + second + b"\n"))
        self.assertEqual(result["wire_sha256"], sha256(raw).hexdigest())
        self.assertEqual(result["result"]["request_id"], job["request_id"])
        self.assertEqual(result["result"]["input_sha256"], job["input_sha256"])
        self.assertEqual(self.owner.tools.binding["dims100"], dims)
        self.assertEqual(sum(e["stage"] == "freecad_process" for e in self.owner.tools.diagnostics), 1)
        with patch.object(subprocess, "run") as worker:
            self.assertEqual(self.frames(self.owner, raw + b"\n"), b"")
            worker.assert_not_called()

    def test_invalid_frames_do_not_start_cad(self):
        owner = self.owner
        job = create_job(owner, ALPHA)
        raw = chain.wire(job)
        faults = [dict(job, project_id=uid()), dict(job, session_id=uid()), dict(job, kind="other"),
                  dict(job, request_id="AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"), dict(job, request_id=1),
                  dict(job, input_sha256=job["input_sha256"].upper()), dict(job, input_sha256=FEATURES),
                  dict(job, input_sha256=sha256(raw).hexdigest()), dict(job, dims100=BETA)]
        faults.extend({k: v for k, v in job.items() if k != key} for key in job)
        faults.extend({**job, key: "extra"} for key in ("text", "dimensions", "path", "bytes_base64", "python",
                                                      "offset_mm", "axis", "binding", "chain_sha256", "files"))
        # Recompute every digest, even for invalid, off-center and half-grid dimensions.
        dims = [None, {}, ALPHA[:-1], ALPHA + [1], [8400., *ALPHA[1:]], [True, *ALPHA[1:]],
                [*ALPHA[:3], 2899, *ALPHA[4:]], [*ALPHA[:4], 1801, *ALPHA[5:]]]
        for length, width, thickness, dx, dy, d in (
                (8401, 5400, 1300, 2600, 1800, 400), (8400, 5400, 1300, 2600, 1799, 400),
                (998, 5400, 1300, 300, 1800, 400), (8400, 20002, 1300, 2600, 1800, 400),
                (8400, 5400, 299, 2600, 1800, 100), (8400, 5400, 5001, 2600, 1800, 400),
                (8400, 5400, 1300, 98, 1800, 400), (8400, 5400, 1300, 2600, 5202, 400),
                (8400, 5400, 1300, 2600, 1800, 9), (8400, 5400, 1300, 2600, 1800, 1200),
                (8400, 5400, 1300, 2600, 1800, 1300)):
            dims.append([length, width, thickness, (length - dx) // 2, (width - dy) // 2, dx, dy, d])
        faults.extend(create_job(owner, bad) for bad in dims)
        frames = [chain.wire(f) + b"\n" for f in faults]
        frames.extend((raw, raw.ljust(65536) + b"\n", b'{"dims100":[],' + raw[1:] + b"\n",
                       b'{"request_id":null,' + raw[1:] + b"\n"))
        upload = {k: v for k, v in job.items() if k != "dims100"}
        upload.update(kind="import-pocket-v1", bytes_base64="YQ==", input_sha256=sha256(b"a").hexdigest())
        frames.append(chain.wire(upload) + b"\n")
        ordinary = bridge.PocketImport(owner.root, owner.project_id, owner.session_id, first.VERIFIED_PACKAGE)
        resume = bridge.PocketResume(owner.project_id, owner.session_id)
        with patch.object(subprocess, "run") as worker, patch.object(rect, "parse") as parser:
            for i, frame in enumerate(frames):
                with self.subTest(frame=i):
                    self.assertEqual(self.frames(owner, frame), b"")
            for producer, mode in ((ordinary, None), (ordinary, "live-v1"), (resume, "resume-v1")):
                self.assertEqual(self.frames(producer, raw + b"\n", mode), b"")
            parser.assert_not_called()
            worker.assert_not_called()
        self.assertIsNone(owner.tools)
        self.assertIsNone(owner._prepared)
        self.assertFalse(owner.root.exists() or self.output.exists())
        print(len(frames), "invalid creation frames plus 3 disabled modes, zero builds", flush=True)

    def test_failed_package_never_registers(self):
        raw = chain.wire(create_job(self.owner, BETA)) + b"\n"
        with patch.object(self.owner, "_package", side_effect=ValueError) as package:
            self.assertEqual(self.frames(self.owner, raw), b"")
            package.assert_called_once()
        self.assertIsNone(self.owner._prepared)
        self.assertIsNone(self.owner.tools)
        with patch.object(subprocess, "run") as worker:
            self.assertEqual(self.frames(self.owner, raw), b"")
            worker.assert_not_called()

    def test_launcher_only_enables_scoped_live_create(self):
        # Intercept argv and environment before launch. No real settings or access file.
        class Intercepted(Exception):
            pass

        owner = self.owner
        ordinary = bridge.PocketImport(owner.root, owner.project_id, owner.session_id, first.VERIFIED_PACKAGE)
        resume = bridge.PocketResume(owner.project_id, owner.session_id)
        data, web, access = self.work / "data", self.work / "web", self.work / "access"
        data.mkdir()
        web.mkdir()
        (data / "state.sqlite3").write_bytes(b"test only")
        access.write_bytes(b"temporary-test-access")
        access.chmod(0o600)
        options = dict(api_bin=Path("/usr/bin/false"), web_dir=web, data_dir=data,
                       project_id=owner.project_id, output_root=self.output, agent_mode="responses-v1",
                       agent_session_id=owner.session_id, provider_access_file=access, pocket_continuation="live-v1")

        def launch(producer, **changes):
            with bridge.local_api(producer, **{**options, **changes}):
                self.fail("Unexpected API launch")

        switch = "MARKER_SELECTED_POCKET_CREATE"
        with (patch.dict(os.environ, {switch: "inherited", "MARKER_SELECTED_IMPORT": "other"}),
              patch.object(subprocess, "Popen", side_effect=Intercepted) as spawn):
            for producer, mode in ((owner, "live-v1"), (ordinary, "live-v1"), (resume, "resume-v1")):
                with self.assertRaises(Intercepted):
                    launch(producer, pocket_continuation=mode)
                env = spawn.call_args.kwargs["env"]
                self.assertEqual(env.get(switch), KIND if producer is owner else None)
                self.assertEqual(env["MARKER_SELECTED_IMPORT"], "rect-pocket-v1")
                self.assertEqual(env["MARKER_SELECTED_POCKET_CONTINUATION"], mode)
                self.assertEqual(env["MARKER_SELECTED_AGENT_MODE"], "responses-v1")
                self.assertEqual(env["MARKER_SELECTED_AGENT_SESSION_ID"], owner.session_id)
                self.assertEqual(env["MARKER_PCB_TRIAL_PROJECT_ID"], owner.project_id)
                self.assertEqual(env["MARKER_PCB_TRIAL_TRANSPORT"], "socketpair-v1")
                self.assertIn("--single-worker", spawn.call_args.args[0])
            spawn.reset_mock()
            for args in (dict(agent_mode="replay-v1"), dict(agent_session_id=uid()), dict(project_id=uid()),
                         dict(provider_access_file=None), dict(pocket_continuation=None),
                         dict(pocket_continuation="resume-v1"), dict(output_root=owner.root / "trials")):
                with self.assertRaises(ValueError):
                    launch(owner, **args)
            with patch.object(ordinary, "create", True), self.assertRaises(ValueError):
                launch(ordinary)
            with patch.object(owner, "session_id", uid()), self.assertRaises(ValueError):
                launch(owner, agent_session_id=owner.session_id)
            owner.root.mkdir()
            with self.assertRaises(ValueError):
                launch(owner)
            spawn.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Opt-in private connection between a trusted native producer and a loopback API.

Only the owning host can supply tools, configuration, or output directories. The
API gets a connected Unix socket on stdin, never a network worker endpoint.
"""
from base64 import b64decode, b64encode
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import selectors
import socket
import subprocess
import sys
from threading import Thread
from urllib.parse import urlsplit
from uuid import UUID

from . import PcbTools
from .archive import fingerprint
from .host import _completed, _valid_id, read_trial_artifact, run_trial
from .selected import _current
from ..selected_drivers import PartDesignTools, R1Tools, RectPocketTools, UnsupportedFCStd, inspect_target
from ..selected_drivers.continuation import (KIND as CONTINUE, MAX_LINE, PocketResume, continue_candidate,
                                             live_pin, strict_json)
from ..selected_drivers.native_export import EVIDENCE, sealed_continuation, sealed_native
from ..selected_drivers.rect import CREATE_KIND
from ..selected_drivers.rect_values import valid_binding

ROOT = Path(__file__).resolve().parents[2]
IMPORT_KIND = "rect-pocket-v1"
IMPORT_JOB = "import-pocket-v1"


class PocketImport:
    """A single empty scoped session. Only the trusted rebuild can supply an edit root."""

    def __init__(self, root, project_id, session_id, verified_package, *, create=False):
        if type(create) is not bool or (create and (not _valid_id(project_id) or not _valid_id(session_id))):
            raise ValueError("Expected a bound pocket creation session")
        self.create = create
        self._scope = (project_id, session_id, create)
        self._package = verified_package
        self.root = root
        self.project_id = project_id
        self.session_id = session_id
        self.tools = None
        self._prepared = None
        self._receipts = {}
        self._children = {}
        self._continued = {}

    def prepare(self, job):
        rid = job["request_id"]
        kind, payload = (CREATE_KIND, "dims100") if self.create else (IMPORT_JOB, "bytes_base64")
        allowed = {"kind", "request_id", "project_id", "session_id", "input_sha256", payload}
        if (self.tools is not None or self._prepared is not None or set(job) != allowed
                or job["kind"] != kind or not _valid_id(rid)
                or self._scope != (self.project_id, self.session_id, self.create)
                or job["project_id"] != self.project_id or job["session_id"] != self.session_id):
            raise ValueError("Unexpected private pocket job")
        if self.create:
            if self.root.resolve() != self.root or os.path.lexists(self.root):
                raise ValueError("Creation requires a new producer directory")
            digest = job["input_sha256"]
            tools = RectPocketTools.create(self.root, dims100=job["dims100"], request_id=rid, input_sha256=digest)
            return self._retain(tools, rid, digest)

        data = b64decode(job["bytes_base64"], validate=True)
        digest = sha256(data).hexdigest()
        if not 0 < len(data) <= 32768 or digest != job["input_sha256"]:
            raise ValueError("Import payload mismatch")
        try:
            tools = RectPocketTools(self.root, data=data, request_id=rid, input_sha256=digest)
        except UnsupportedFCStd:
            return {"result": {"request_id": rid, "status": "rejected", "reason": "unsupported_fcstd"}}
        return self._retain(tools, rid, digest)

    def _retain(self, tools, rid, digest):
        # Only host-created bytes can enter the archive. Leave archive ownership,
        # fencing and the final source commit to the API's import transaction.
        identity, base, snapshot = self._package(tools, self.root)
        proof = json.loads((tools._base / "provenance.json").read_bytes())
        binding = proof["binding"]
        if (base is not None or identity["model_uid"] != "local-pocket-" + rid
                or identity["version"] != IMPORT_KIND or identity["part_id"] != "Body"
                or not valid_binding(binding) or binding != tools.binding or binding["input_sha256"] != digest
                or proof["parent"] is not None or proof["mark"] is not None
                or proof["driver"] != "Pocket.Length" or proof["feature"] != "Pocket"
                or proof["root_fcstd_sha256"] != tools._version["fcstd_sha256"]):
            raise ValueError("Invalid rebuilt root")
        self.tools = tools
        self._prepared = (self.project_id, self.session_id, tools)
        return {"result": {"request_id": rid, "status": "prepared", "input_sha256": digest,
                           "version": tools._version}, "snapshot": snapshot}

    def check(self, pick):
        if (self.tools is None or pick["session_id"] != self.session_id
                or not valid_binding(pick["binding"]) or pick["binding"] != self.tools.binding):
            raise ValueError("Stale import binding")
        dims = self.tools.binding["dims100"]
        return [dims[7] / 100, (dims[2] - 100) / 100]

    def candidate(self, tools, api_port, job, output_root):
        """Retain only exact job and completion digests for this live import."""
        rid = job["request_id"]
        root = Path(output_root).absolute()
        if (type(tools) is not RectPocketTools or self.tools is not tools
                or self._prepared != (self.project_id, self.session_id, tools)
                or self.root != tools._root or not _valid_id(rid) or rid in self._continued or root.resolve() != root
                or not re.fullmatch("[0-9a-f]{64}", job["decision"]["selection_id"])):
            raise ValueError("Unbound pocket producer")
        self.check(job["inspection"])
        key = (root, api_port, fingerprint(job))
        if rid in self._receipts:
            # A repeated handoff is read-only. Never rerun an edit or a BREP
            # projection, even if the on-disk claim has since disappeared.
            previous, digest = self._receipts[rid]
            if key != previous:
                raise ValueError("Request conflict")
            result = _completed(root, rid)
            if fingerprint(result) != digest:
                raise ValueError("Replaced trial receipt")
            return result
        # A fresh import cannot adopt pre-existing files from an older host.
        if os.path.lexists(root / f".{rid}.claim") or os.path.lexists(root / rid):
            raise ValueError("Unowned trial receipt")
        result = _edit(tools, api_port, job, root, self)
        if "job_sha256" in result:
            self._receipts[rid] = (key, fingerprint(result))
        return result


def _trial_job(job, inspection, selection_id):
    native = {k: job[k] for k in ("request_id", "expected_old_mm", "origin",
                                  "sweep_size_mm", "minimum_gap_mm") if k in job}
    native.update(inspection=inspection, decision={**job["decision"], "selection_id": selection_id})
    return native


def _edit(tools, api_port, job, output_root, imported=None):
    """Resolve the API's frozen intent on the actual direct parent, never on latest."""
    pick, origin = job["inspection"], job.get("origin")
    decision, edge = job["decision"], job["lineage"]
    pcb = type(tools) is PcbTools
    allowed = {"request_id", "decision", "lineage", "inspection", "expected_old_mm"}
    if pcb:
        allowed.update(("sweep_size_mm", "minimum_gap_mm", "delta_x_mm"))
    if origin is not None:
        allowed.add("origin")
    if (set(job) != allowed or decision["kind"] != "edit"
            or set(decision) != {"kind", "selection_id", "driver_id", "op", "operand_mm"}
            or pick["cad_identity"] != tools._version["identity"]
            or pick["manifest_sha256"] != tools._version["manifest_sha256"]
            or pick["intent"] != "inspect" or pick["write_supported"] is not False
            or (not pcb and origin is not None)):
        raise ValueError("Unknown job or stale root")
    pocket = imported is not None or type(tools) is PartDesignTools
    if pocket:
        limits = imported.check(pick) if imported is not None else [15, 17]
        # This is one additional saved-annotation projection on the API,
        # separate from the per-message projections and local BREP queries.
        with tools.record("reproject", job["request_id"]):
            if not _current(api_port, pick):
                raise ValueError("The selected root changed")
    elif not pcb and not _current(api_port, pick):
        raise ValueError("The selected root changed")
    inspection = pick if pcb else {k: pick[k] for k in ("cad_reference", "anchor_mm", "manifest_sha256")}
    if imported is not None:
        inspection["binding"] = pick["binding"]
    target = inspect_target(tools, api_port=api_port, output_root=output_root,
                            inspection=inspection, origin=origin, request_id=job["request_id"])
    if target["status"] != "inspected":
        return {**target, "request_id": job["request_id"]}
    if pocket and (
            target["reference"] != pick["cad_reference"] or target["effect_sign"] != -1
            or target["current_mm"] != limits[0] or target["range_mm"] != limits or target["resolution_mm"] != 0.01
            or target["ops"] != ["add"] or target["missing"] != pick["missing_measurements"]):
        raise ValueError("Unexpected Pocket scope")
    # API UUIDs and native CAD IDs have different namespaces. Rust rechecks
    # the saved API decision and origin at finish. BREP lookup supplies the
    # native selection ID, verified again in the producer under its claim.
    root = pick["source_context"]["base_preview_id"]
    native_root = pick["cad_identity"]["preview_id"]
    before = target["current_mm"]
    step = edge["step_mm"]
    driver = pick["driver"]
    if (edge["root_id"] != root or target["root_id"] != native_root
            or edge["parent_id"] != (origin["candidate_id"] if origin else root)
            or target["parent_id"] != (origin["candidate_id"] if origin else native_root)
            or edge["before_mm"] != before or job["expected_old_mm"] != before
            or edge["after_mm"] != round(before + step, 2)
            or edge["total_mm"] != round(edge["after_mm"] - driver["value_mm"], 2)
            or (pcb and step != job["delta_x_mm"])
            or decision["driver_id"] != driver["name"] or target["driver_id"] != driver["name"]
            or decision["op"] != ("add" if origin or not pcb else "set")
            or decision["operand_mm"] != (step if decision["op"] == "add" else edge["after_mm"])
            or target["feature"] != pick["feature"] or target["normal"] != pick["normal"]
            or any(target[key] != driver[key] for key in ("frame", "axis", "dependents"))):
        raise ValueError("Selection or motion mismatch")
    native = _trial_job(job, inspection, target["selection_id"])
    result = run_trial(tools, api_port=api_port, job=native, output_root=output_root)
    if imported is not None and result.get("status") == "preview_only" and (
            result["request_id"] != job["request_id"] or result["selection_id"] != target["selection_id"]
            or result["job_sha256"] != fingerprint(native)):
        raise ValueError("Native response does not match the projected job")
    return result


def _reply(tools, api_port, job, output_root, imported=None):
    if imported is not None or type(tools) is RectPocketTools:
        if type(imported) is not PocketImport:
            raise ValueError("Missing pocket import owner")
        result = imported.candidate(tools, api_port, job, output_root)
    elif type(tools) in (PcbTools, PartDesignTools, R1Tools):
        result = _edit(tools, api_port, job, output_root)
    else:
        raise ValueError("Unexpected trial producer")
    return _packet(job, result, output_root, imported=imported)


def _packet(job, result, output_root, *, imported=None, continuation=None):
    reply = {"files": {}}
    if result.get("status") == "preview_only":
        dynamic = imported is not None or continuation is not None
        if (result["version"]["identity"]["version"] == "rect-pocket-v2") != dynamic:
            raise ValueError("Unexpected native candidate kind")
        files = {name: read_trial_artifact(output_root, request_id=job["request_id"], name=name)
                 for name in EVIDENCE}
        if continuation is not None:
            reply["native"] = sealed_continuation(output_root, continuation, result, files, job["parent_archive"])
        elif imported is not None:
            pick = {k: job["inspection"][k] for k in ("cad_reference", "anchor_mm", "manifest_sha256", "binding")}
            native = _trial_job(job, pick, result["selection_id"])
            reply["native"] = sealed_native(imported.tools, output_root, native, result, files)
        reply["files"] = {name: b64encode(data).decode("ascii") for name, data in files.items()}
        if imported is not None:
            # Both sealers check the actual manifest base against result.parent.
            # A failed seal or incomplete claim must never grant a live parent.
            imported._children[job["request_id"]] = live_pin(
                result["version"], job["inspection"], result["parent"]["identity"]["preview_id"])
    # The native pair is private evidence for the API. Never expose host paths.
    public = {k: v for k, v in result.items()
              if k in ("request_id", "status", "reason", "job_sha256", "candidate_id",
                       "artifacts", "version", "parent", "write_supported", "confirmation_required",
                       "before_mm", "after_mm", "step_mm", "total_mm", "root_id", "parent_id",
                       "selection_id", "driver_id", "origin", "left_top_mm", "added_mm3", "delta_mm", "clearance",
                       "pocket_depth_mm", "floor_z_mm", "removed_mm3")}
    reply["result"] = public
    return reply


def _native_trace(tools, start=0):
    """Expose actual local calls, without model contents or filesystem paths."""
    if type(tools) in (PartDesignTools, RectPocketTools, PocketResume):
        for event in tools.diagnostics[start:]:
            print("selected-native", json.dumps(event, separators=(",", ":")), file=sys.stderr, flush=True)


def _mode(tools, mode):
    if ((type(tools) is PocketResume and mode != "resume-v1")
            or (type(tools) is PocketImport and tools.create and mode != "live-v1")
            or (mode is not None and (type(tools), mode) not in
                ((PocketImport, "live-v1"), (PocketResume, "resume-v1")))):
        raise ValueError("Unexpected private continuation mode")


def serve(stream, tools, *, api_port, output_root, pocket_continuation=None):
    """One socket reader. Only one prepared root can occupy the session."""
    _mode(tools, pocket_continuation)
    owner = tools
    limit = MAX_LINE if pocket_continuation else 65536
    imported = tools if type(tools) is PocketImport else None
    if imported is not None:
        tools = None
    with stream.makefile("rb") as incoming:
        while line := incoming.readline(limit):
            if not line.endswith(b"\n"):
                return
            try:
                job = strict_json(line)
            except (ValueError, RecursionError):
                return
            if not isinstance(job, dict) or not isinstance(job.get("request_id"), str):
                return
            if len(line) > 65536 and job.get("kind") != CONTINUE:
                return
            if job.get("kind") in (IMPORT_JOB, CREATE_KIND):
                if imported is None or tools is not None:
                    return
                # A malformed envelope or failed build closes the channel.
                # Only a deliberately unsupported file may leave the slot open.
                try:
                    reply = imported.prepare(job)
                except (OSError, KeyError, ValueError, RuntimeError, TypeError, subprocess.SubprocessError):
                    return
                tools = imported.tools
                _native_trace(tools)
            else:
                if tools is None:
                    return
                start = len(tools.diagnostics) if imported or type(tools) in (PartDesignTools, PocketResume) else 0
                try:
                    if job.get("kind") == CONTINUE and pocket_continuation:
                        result, task = continue_candidate(owner, tools, job, api_port, output_root, _current)
                        reply = _packet(job, result, output_root, imported=imported, continuation=task)
                    elif type(tools) is PocketResume or job.get("kind") == CONTINUE:
                        raise ValueError("Unexpected continuation request")
                    else:
                        reply = _reply(tools, api_port, job, output_root, imported)
                except (OSError, KeyError, ValueError, RuntimeError, TypeError, IndexError,
                        OverflowError, subprocess.SubprocessError):
                    reply = {"result": {"status": "rejected", "reason": "verification_failed",
                                        "request_id": job["request_id"]}}
                finally:
                    _native_trace(tools, start)
            reply["wire_sha256"] = sha256(line[:-1]).hexdigest()
            payload = json.dumps(reply, allow_nan=False, separators=(",", ":")).encode() + b"\n"
            del job, line, reply
            if len(payload) > 8 * 1024 * 1024:
                return
            stream.sendall(payload)
            del payload


def _unsafe_output(data_dir, output_root, web_dir):
    data, out, web = Path(data_dir).absolute(), Path(output_root).absolute(), Path(web_dir).resolve()
    return (data.resolve(strict=True) != data or out.resolve() != out
            or out.is_relative_to(data) or data.is_relative_to(out)
            or out.is_relative_to(web) or data.is_relative_to(web)
            or (out.exists() and (not out.is_dir() or any(out.iterdir())
                                  or out.stat().st_uid != os.getuid() or out.stat().st_mode & 0o022)))


@contextmanager
def local_api(tools, *, api_bin, web_dir, data_dir, project_id, output_root, agent_mode=None,
              agent_session_id=None, provider_access_file=None, provider_ca_file=None,
              pocket_continuation=None):
    """Bind a trusted root or one empty session. Never inherit an import switch."""
    pending = type(tools) is PocketImport
    _mode(tools, pocket_continuation)
    if (type(tools) not in (PcbTools, R1Tools, PartDesignTools, PocketImport, PocketResume)
            or not _valid_id(project_id)):
        raise ValueError("Expected a trusted producer and its project")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG", "XDG_CACHE_HOME",
                                      "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS") if k in os.environ}
    env.update(MARKER_PCB_TRIAL_PROJECT_ID=project_id, MARKER_PCB_TRIAL_TRANSPORT="socketpair-v1")
    if pending:
        if (agent_mode != "responses-v1" or tools.session_id != agent_session_id
                or tools.project_id != project_id or tools.tools is not None
                or tools._scope != (project_id, agent_session_id, tools.create)
                or tools.root != Path(data_dir).parent / "producer"
                or tools.root.resolve() != tools.root or tools.root.exists()):
            raise ValueError("A new pocket root requires a fresh bound Responses session")
        env["MARKER_SELECTED_IMPORT"] = IMPORT_KIND
        if tools.create:
            env["MARKER_SELECTED_POCKET_CREATE"] = CREATE_KIND
    if pocket_continuation is not None:
        if (agent_mode != "responses-v1" or (tools.project_id, tools.session_id) != (project_id, agent_session_id)
                or not _valid_id(agent_session_id) or _unsafe_output(data_dir, output_root, web_dir)
                or pending and Path(output_root).absolute().is_relative_to(tools.root)):
            raise ValueError("Continuation requires a fresh private output and a bound Responses session")
        if type(tools) is PocketResume:
            data = Path(data_dir).absolute()
            state = data / "state.sqlite3"
            if (tools._scope != (project_id, agent_session_id) or tools._continued
                    or not state.is_file() or state.resolve(strict=True) != state or state.stat().st_nlink != 1
                    or any(p.stat().st_uid != os.getuid() or p.stat().st_mode & 0o022 for p in (data, state))):
                raise ValueError("Resume requires the service's existing private data directory")
            env["MARKER_SELECTED_IMPORT"] = IMPORT_KIND
        env["MARKER_SELECTED_POCKET_CONTINUATION"] = pocket_continuation
    if agent_mode == "responses-v1":
        if (type(tools) not in (PartDesignTools, PocketImport, PocketResume) or not isinstance(agent_session_id, str)
                or str(UUID(agent_session_id)) != agent_session_id or provider_access_file is None):
            raise ValueError("Responses requires a bound PartDesign session and private access file")
        env["MARKER_SELECTED_AGENT_SESSION_ID"] = agent_session_id
        for key, value in (("MARKER_PROVIDER_ACCESS_FILE", provider_access_file), ("SSL_CERT_FILE", provider_ca_file)):
            if value is None:
                continue
            file = Path(os.path.abspath(value))
            if file.resolve() != file or not file.is_file() or file.is_relative_to(Path(web_dir).resolve()):
                raise ValueError("Unsafe provider file")
            meta = file.stat()
            if meta.st_mode & 0o022 or (key == "MARKER_PROVIDER_ACCESS_FILE" and
                    (meta.st_uid != os.getuid() or meta.st_mode & 0o077)):
                raise ValueError("Unsafe provider file")
            env[key] = str(file)
    elif (agent_mode not in (None, "replay-v1") or (type(tools) is PartDesignTools and agent_mode is None)
            or (type(tools) is PcbTools and agent_mode is not None)
            or any(v is not None for v in (agent_session_id, provider_access_file, provider_ca_file))):
        raise ValueError("Unexpected decision mode or provider files for this producer")
    if agent_mode is not None:
        env["MARKER_SELECTED_AGENT_MODE"] = agent_mode
    _native_trace(tools)
    command = [str(Path(api_bin).resolve(strict=True)), "--bind", "127.0.0.1:0",
               "--single-worker", "--cad-python", sys.executable,
               "--web-dir", str(Path(web_dir).resolve(strict=True)),
               "--data-dir", str(Path(data_dir).resolve(strict=True))]
    server, child = socket.socketpair()
    with server, child, subprocess.Popen(command, cwd=ROOT, env=env, stdin=child,
                                          stdout=subprocess.PIPE, text=True) as api:
        child.close()
        thread = None
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(api.stdout, selectors.EVENT_READ)
                if not selector.select(40):
                    raise TimeoutError("PCB API startup timed out")
                line = api.stdout.readline().strip()
            if not line.startswith("LISTENING http://127.0.0.1:"):
                raise RuntimeError("PCB API failed to start on loopback")
            url = line.removeprefix("LISTENING ")
            port = urlsplit(url).port

            def worker():
                try:
                    serve(server, tools, api_port=port, output_root=output_root,
                          pocket_continuation=pocket_continuation)
                except (ConnectionError, BrokenPipeError):
                    pass
                finally:
                    server.close()

            thread = Thread(target=worker, name="pcb-producer", daemon=True)
            thread.start()
            yield url
        finally:
            api.terminate()
            try:
                api.wait(timeout=8)
            except subprocess.TimeoutExpired:
                api.kill()
                api.wait()
            if thread:
                thread.join(timeout=60)
                if thread.is_alive():
                    raise TimeoutError("PCB producer did not settle")

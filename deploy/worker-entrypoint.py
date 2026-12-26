#!/usr/bin/env python3
"""Single fixed-producer Worker. API state and CAD scratch never share a volume.

Only an unstarted reservation can be confirmed after restart. Once CAD may
have started, recovery only reconciles the existing execution.
"""
import argparse
import base64
import hashlib

from decimal import Decimal
import fcntl
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import UUID, uuid4


TERMINAL = {"completed", "failed", "superseded"}
JOURNAL_SCHEMA = "fixed-cad-worker-journal/v1"
IDENTITY_SCHEMA = "fixed-cad-worker-identity/v1"
MAX_RESPONSE = 1024 * 1024
WASHER_PROFILE = "cad-source-parameters/v2"


class Blocked(Exception):
    """Keep the journal and do not claim or execute another job."""


class APIError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def canonical_uuid(value):
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError()
    except (ValueError, AttributeError):
        raise Blocked("invalid_uuid") from None
    return value


def durable_json(path, value):
    temporary = path.with_name(f".{path.name}.{uuid4()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_json(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_RESPONSE:
        raise Blocked("invalid_local_journal")
    return json.loads(path.read_text(encoding="utf-8"))


def pid_namespace():
    return os.readlink("/proc/self/ns/pid")


def process_stat(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return {"state": fields[0], "group": int(fields[2]), "start_time": fields[19]}
    except FileNotFoundError:
        return None
    except (OSError, IndexError, ValueError):
        raise Blocked("process_identity_unavailable") from None


def group_live(group):
    """Only inspect Linux process metadata; never process argv or environment."""
    for entry in Path("/proc").iterdir():
        if entry.name.isdecimal():
            info = process_stat(entry.name)
            if info and info["group"] == group and info["state"] not in {"Z", "X"}:
                return True
    return False


class API:
    def __init__(self, url, timeout=10):
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}):
            raise ValueError("API_URL must be an HTTP origin without credentials or path")
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.opener = build_opener(ProxyHandler({}))

    def request(self, method, path, body=None, *, timeout=None):
        data = None if body is None else json.dumps(body, separators=(",", ":")).encode()
        request = Request(self.url + path, data=data, method=method,
                          headers={"Content-Type": "application/json"} if data is not None else {})
        try:
            response = self.opener.open(request, timeout=timeout or self.timeout)
        except HTTPError as error:
            response = error
        except (URLError, TimeoutError, OSError, HTTPException):
            raise APIError(None, "api_unreachable") from None
        with response:
            try:
                raw = response.read(MAX_RESPONSE + 1)
            except (TimeoutError, OSError, HTTPException):
                raise APIError(None, "api_unreachable") from None
            if len(raw) > MAX_RESPONSE:
                raise APIError(response.status, "api_response_too_large")
            try:
                value = json.loads(raw)
            except (ValueError, UnicodeError):
                raise APIError(response.status, "api_response_invalid") from None
            if not isinstance(value, dict):
                raise APIError(response.status, "api_response_invalid")
            if not 200 <= response.status < 300:
                # Do not log remote messages, raw tools, request data or URLs.
                error = value.get("error")
                code = error.get("code") if isinstance(error, dict) else None
                code = code if isinstance(code, str) and code.replace("_", "").isalnum() else "api_error"
                raise APIError(response.status, code)
            return value


def validate_washer(project, patch=None):
    """Check the API's frozen permissions and dimensions before spawning CAD."""
    names = {"side_mm", "hole_diameter_mm", "thickness_mm"}
    if not isinstance(project, dict) or project.get("command") != "create_cad_source_project":
        raise Blocked("invalid_initial_project")
    keys = names | {"command"}
    editable = {"hole_diameter_mm", "thickness_mm"}
    if project.get("parameter_schema") == WASHER_PROFILE:
        keys.add("parameter_schema")
        editable.add("side_mm")
        if patch is not None and "through_holes_mm" in project:
            holes = project["through_holes_mm"]
            if not isinstance(holes, list) or not 1 <= len(holes) <= 12:
                raise Blocked("invalid_drill_parent")
            keys.add("through_holes_mm")
    elif patch is not None and project.get("diameter_only") is True:
        keys.add("diameter_only")
        editable.remove("thickness_mm")
    if set(project) != keys:
        raise Blocked("invalid_initial_project")

    def hundredths(value):
        if type(value) not in {int, float} or not 0 <= value <= 200 or not math.isfinite(value):
            raise Blocked("invalid_initial_project")
        units = Decimal(str(value)) * 100
        if units != units.to_integral_value():
            raise Blocked("invalid_initial_project")
        return int(units)

    def valid(dims):
        return (1000 <= dims["side_mm"] <= 20000 and 100 <= dims["thickness_mm"] <= 3000
                and 200 <= dims["hole_diameter_mm"] <= dims["side_mm"] - 400)

    dimensions = {name: hundredths(project[name]) for name in names}
    if not valid(dimensions):
        raise Blocked("invalid_initial_project")
    if patch is not None:
        parameter = patch.get("parameter")
        if parameter is None and project.get("parameter_schema") == WASHER_PROFILE:
            edits = patch.get("edits")
            if (set(patch) != {"command", "source_commit_id", "edits"} or not isinstance(edits, list)
                    or len(edits) != 1 or not isinstance(edits[0], dict)
                    or set(edits[0]) != {"kind", "path", "before", "after"}
                    or edits[0]["kind"] != "replace" or edits[0]["path"] != "model.py"):
                raise Blocked("invalid_drill_patch")
            # The agent re-derives the complete source from validated dimensions
            # and coordinates. No patch text is run as Python.
            return
        if (not isinstance(parameter, dict) or set(parameter) != {"parameter_id", "value"}
                or not isinstance(parameter["parameter_id"], str) or parameter["parameter_id"] not in editable
                or not isinstance(patch.get("edits"), list) or len(patch["edits"]) != 1):
            raise Blocked("invalid_washer_patch")
        name = parameter["parameter_id"]
        value = hundredths(parameter["value"])
        if value == dimensions[name] or not valid({**dimensions, name: value}):
            raise Blocked("invalid_washer_patch")
        # cad-agent compares the applied patch with the installed exact recipe.
        # No source from this job is ever passed to the Python CAD runner.


def validate_job(job, worker_id):
    if not isinstance(job, dict):
        raise Blocked("invalid_job")
    for key in ("id", "attempt_id", "session_id", "worker_id"):
        canonical_uuid(job.get(key))
    if job["id"] != job["attempt_id"] or job["worker_id"] != worker_id:
        raise Blocked("job_owner_mismatch")
    revision = job.get("input_revision")
    if type(revision) is not int or not 0 < revision <= 2**63 - 1:
        raise Blocked("invalid_job_revision")
    if job.get("state") not in {"reserved", "claimed", "settled"}:
        raise Blocked("invalid_job_state")
    if "step" in job:
        step = job["step"]
        if (not isinstance(step, dict)
                or set(step) != {"attempt_id", "session_id", "project_id", "sha256", "byte_length"}
                or step["attempt_id"] != job["id"] or step["session_id"] != job["session_id"]
                or type(step["byte_length"]) is not int or not 0 < step["byte_length"] <= 512 * 1024
                or not isinstance(step["sha256"], str) or len(step["sha256"]) != 64
                or any(c not in "0123456789abcdef" for c in step["sha256"])
                or revision != 1 or job.get("base_preview_id", "") is not None
                or job.get("goal") != "导入只读 STEP 几何"):
            raise Blocked("invalid_step_binding")
        canonical_uuid(step["project_id"])
        return job
    try:
        goal = json.loads(job["goal"])
    except (KeyError, TypeError, ValueError):
        raise Blocked("invalid_fixed_goal") from None
    kind = job.get("kind", "manual_recess")
    if kind == "washer_hole":
        canonical_uuid(job.get("base_preview_id"))
        canonical_uuid(job.get("model_uid"))
        if (not isinstance(goal, dict) or goal.get("command") != "edit_cad_source"
                or not isinstance(job.get("parameter_diff_base"), dict)):
            raise Blocked("invalid_washer_patch")
        validate_washer(job.get("frozen_project"), goal)
        return job
    if kind in ("initial_square_washer", "initial_rect_pocket"):
        expected = {"id", "attempt_id", "session_id", "input_revision", "base_preview_id",
                    "goal", "state", "worker_id", "attempt_state", "kind", "model_uid", "frozen_project"}
        if set(job) != expected:
            raise Blocked("invalid_initial_job")
        canonical_uuid(job["model_uid"])
        if kind == "initial_rect_pocket" and job["base_preview_id"] is not None:
            canonical_uuid(job["base_preview_id"])
            plan = job["frozen_project"]
            if (not isinstance(goal, dict) or goal.get("command") != "edit_cad_source"
                    or not isinstance(plan, dict) or plan.get("request_id") != job["attempt_id"]
                    or plan.get("base_preview_id") != job["base_preview_id"]
                    or plan.get("source_commit_id") != goal.get("source_commit_id")
                    or not isinstance(plan.get("inspection"), dict)
                    or plan["inspection"].get("binding", {}).get("kind") != "rect-pocket-v1"):
                raise Blocked("invalid_pocket_parent")
            return job
        if job["base_preview_id"] is not None:
            raise Blocked("invalid_initial_job")
        if (not isinstance(goal, dict) or set(goal) != {"command", "message_id", "clarification_of"}
                or goal["command"] != "plan_initial_source_project"
                or type(goal["message_id"]) is not int or not 0 < goal["message_id"] <= 2**63 - 1):
            raise Blocked("invalid_initial_goal")
        if goal["clarification_of"] is not None:
            canonical_uuid(goal["clarification_of"])
        project = job["frozen_project"]
        if kind == "initial_rect_pocket":
            if (not isinstance(project, dict)
                    or set(project) != {"kind", "dims100", "input_sha256", "chain_sha256"}
                    or project["kind"] != "rect-pocket-v1"
                    or not isinstance(project["dims100"], list) or len(project["dims100"]) != 8
                    or any(type(n) is not int or not 0 < n <= 20000 for n in project["dims100"])):
                raise Blocked("invalid_pocket_plan")
        else:
            validate_washer(project)
        return job
    if kind != "manual_recess" or job.get("frozen_project") is not None:
        raise Blocked("invalid_fixed_goal")
    canonical_uuid(job.get("base_preview_id"))
    if not isinstance(goal, dict) or set(goal) != {"command", "depth_mm"}:
        raise Blocked("invalid_fixed_goal")
    value = goal["depth_mm"]
    if (goal["command"] != "set_manual_recess_depth" or type(value) not in {int, float}
            or not math.isfinite(value) or not 0.10 <= value <= 5.90
            or abs(value * 100 - round(value * 100)) > 1e-7):
        raise Blocked("invalid_fixed_goal")
    return job


def step_claim(job):
    return {k: job[k] for k in ("worker_id", "input_revision", "step")}

def job_binding(job):
    """Missing kind only denotes the original, strictly validated manual job."""
    binding = {key: job[key] for key in ("id", "attempt_id", "session_id", "input_revision",
                                       "base_preview_id", "goal", "worker_id")}
    binding["kind"] = job.get("kind", "manual_recess")
    if binding["kind"] == "washer_hole":
        binding["parameter_diff_base"] = job["parameter_diff_base"]
    if binding["kind"] in ("initial_square_washer", "initial_rect_pocket", "washer_hole"):
        binding.update(model_uid=job["model_uid"], frozen_project=job["frozen_project"])
    if "step" in job:
        binding["step"] = job["step"]
    return binding


class Worker:
    def __init__(self, api, root, cad_agent="/app/bin/cad-agent", python=sys.executable,
                 producer_dir="/app", poll_seconds=1, task_timeout=180, stop_timeout=10):
        self.api = api
        self.root = Path(root).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock_fd = os.open(self.root / "worker.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.lock_fd)
            self.lock_fd = None
            raise Blocked("worker_directory_locked") from None
        try:
            self.worker_id = self.load_identity()
        except Exception:
            os.close(self.lock_fd)
            self.lock_fd = None
            raise
        self.active = self.root / "active.json"
        self.history = self.root / "journals"
        self.history.mkdir(mode=0o700, exist_ok=True)
        self.workspaces = self.root / "attempts"
        self.workspaces.mkdir(mode=0o700, exist_ok=True)
        self.cad_agent, self.python, self.producer_dir = cad_agent, python, str(producer_dir)
        self.poll_seconds, self.task_timeout, self.stop_timeout = poll_seconds, task_timeout, stop_timeout
        self.slice_lane = None
        self.stopping = threading.Event()
        self.child = None

    def load_identity(self):
        path = self.root / "worker-id.json"
        if path.exists():
            identity = read_json(path)
            if identity.get("schema") != IDENTITY_SCHEMA:
                raise Blocked("invalid_worker_identity")
            return canonical_uuid(identity.get("worker_id"))
        # Missing identity with existing state must never establish a new owner.
        if any(path.name != "worker.lock" for path in self.root.iterdir()):
            raise Blocked("worker_identity_missing")
        identity = {"schema": IDENTITY_SCHEMA, "worker_id": str(uuid4())}
        durable_json(path, identity)
        return identity["worker_id"]

    def log(self, event, **fields):
        print(json.dumps({"event": event, "worker_id": self.worker_id, **fields}, sort_keys=True), flush=True)

    def stop(self, *_):
        self.stopping.set()

    def save(self, journal):
        durable_json(self.active, journal)

    def load_journal(self):
        journal = read_json(self.active)
        if journal.get("schema") != JOURNAL_SCHEMA or journal.get("worker_id") != self.worker_id:
            raise Blocked("invalid_local_journal")
        validate_job(journal.get("job"), self.worker_id)
        if journal.get("phase") == "reserved":
            canonical_uuid(journal.get("journal_id"))
            if (journal["job"]["state"] != "reserved" or journal.get("child_group_exited") is not False
                    or "child" in journal or "workspace" in journal):
                raise Blocked("invalid_local_journal")
        elif journal.get("phase") not in {"claimed", "spawn_pending", "running", "exited", "settled"}:
            raise Blocked("invalid_local_journal")
        return journal

    def attempt(self, journal):
        job = journal["job"]
        attempt = self.api.request("GET", f"/v1/attempts/{job['attempt_id']}")
        for key in ("session_id", "input_revision", "base_preview_id", "goal"):
            if attempt.get(key) != job[key]:
                raise Blocked("attempt_binding_mismatch")
        if attempt.get("id") != job["attempt_id"]:
            raise Blocked("attempt_binding_mismatch")
        if job.get("kind") in ("initial_square_washer", "initial_rect_pocket"):
            schema = ("rect-pocket-create-v1" if job["kind"] == "initial_rect_pocket"
                      else "initial-source-project/v1")
            if job["kind"] == "initial_rect_pocket" and job["base_preview_id"] is not None:
                schema = "rect-pocket-edit-v1"
            checkpoint = attempt.get("checkpoint")
            if (attempt.get("model_uid") != job["model_uid"] or not isinstance(checkpoint, dict)
                    or set(checkpoint) != {"schema", "project"}
                    or checkpoint["schema"] != schema
                    or checkpoint["project"] != job["frozen_project"]):
                raise Blocked("attempt_binding_mismatch")
        if attempt.get("state") not in TERMINAL | {"running"}:
            raise Blocked("attempt_state_unknown")
        return attempt

    def check_owner(self, journal):
        job = journal["job"]
        response = self.api.request("GET", f"/v1/worker/jobs/{job['id']}?" + urlencode({"worker_id": self.worker_id}))
        current = validate_job(response.get("job"), self.worker_id)
        if (job_binding(current) != job_binding(job)
                or (current["state"] == "reserved" and job["state"] != "reserved")):
            raise Blocked("job_binding_mismatch")

    def confirm(self, journal):
        job = journal["job"]
        if ((self.workspaces / job["id"]).exists()
                or (self.history / f"{job['id']}.json").exists()):
            raise Blocked("reservation_has_execution_history")
        # Repeat the durability barrier on recovery: a previous process could
        # have died after replacing active.json but before syncing its directory.
        self.save(journal)
        try:
            response = self.api.request("POST", f"/v1/worker/jobs/{job['id']}/confirm",
                                        {"worker_id": self.worker_id, "input_revision": job["input_revision"],
                                         "journal_id": journal["journal_id"]})
        except APIError as error:
            # A reservation may have been cancelled while a receipt was lost.
            if error.status != 409 or error.code != "stale_attempt":
                raise
            self.check_owner(journal)
            if self.attempt(journal)["state"] not in TERMINAL:
                raise
            journal.update(child_group_exited=True, exit_reason="not_spawned")
            return self.acknowledge(journal)
        confirmed = validate_job(response.get("job"), self.worker_id)
        if (response.get("journal_id") != journal["journal_id"]
                or confirmed["state"] != "claimed" or confirmed.get("attempt_state") != "running"
                or job_binding(confirmed) != job_binding(job)):
            raise Blocked("invalid_confirmation_receipt")
        # From this durable barrier onward recovery can only reconcile, never execute.
        journal.update(phase="claimed", job=confirmed)
        self.save(journal)
        self.execute(journal)

    def acknowledge(self, journal):
        job = journal["job"]
        if "step" in job and journal.get("child_group_exited") is True:
            # Only after reconcile proves group exit. Derive the directory
            # from the validated UUID, never from paths supplied over HTTP.
            scratch = self.workspaces / job["id"] / "scratch"
            if scratch.exists():
                shutil.rmtree(scratch)
        response = self.api.request("POST", f"/v1/worker/jobs/{job['id']}/complete",
                                    {"worker_id": self.worker_id, "input_revision": job["input_revision"]})
        done = validate_job(response.get("job"), self.worker_id)
        if (response.get("released") is not True
                or job_binding(done) != job_binding(job)
                or done["state"] != "settled" or done.get("attempt_state") not in TERMINAL):
            raise Blocked("invalid_completion_receipt")
        journal.update(phase="settled", attempt_state=done["attempt_state"])
        self.save(journal)
        destination = self.history / f"{job['id']}.json"
        if destination.exists():
            raise Blocked("duplicate_local_history")
        os.replace(self.active, destination)
        sync_directory(self.root)
        sync_directory(self.history)
        self.log("job_settled", attempt_id=job["attempt_id"], attempt_state=done["attempt_state"])

    def prove_exited(self, journal):
        if journal.get("child_group_exited") is True:
            return True
        if journal["phase"] == "claimed":
            # The durable spawn_pending barrier is written before Popen.
            journal.update(phase="exited", child_group_exited=True, exit_reason="not_spawned")
            self.save(journal)
            return True
        identity = journal.get("child")
        if not isinstance(identity, dict) or identity.get("pid_namespace") != pid_namespace():
            return False
        pid = identity.get("pid")
        if type(pid) is not int or pid <= 1 or identity.get("group") != pid:
            return False
        info = process_stat(pid)
        if info is not None and info["start_time"] != identity.get("start_time"):
            return False  # PID reuse is not evidence about our former process group.
        if group_live(pid):
            return False
        journal.update(phase="exited", child_group_exited=True, exit_reason="observed_group_exited")
        self.save(journal)
        return True

    def reconcile(self, journal):
        if self.child is not None:
            # A previous cleanup failure must not be bypassed by a terminal API
            # receipt or lose its process handle when the next job is claimed.
            self.terminate_group(self.child)
            journal.update(phase="exited", child_group_exited=True,
                           exit_code=self.child.returncode, exit_reason="cleanup_confirmed")
            self.save(journal)
            self.child = None
        self.check_owner(journal)
        attempt = self.attempt(journal)
        if attempt["state"] in TERMINAL:
            identity = journal.get("child")
            if isinstance(identity, dict) and identity.get("pid_namespace") == pid_namespace():
                group = identity.get("group")
                if type(group) is not int or group <= 1 or group_live(group):
                    raise Blocked("child_exit_unconfirmed")
            # Across namespaces a terminal API attempt proves a write fence, not
            # old process resource isolation. Never execute this attempt again.
            self.acknowledge(journal)
            return
        if not self.prove_exited(journal):
            raise Blocked("child_exit_unconfirmed")
        try:
            job = journal["job"]
            if "step" in job:
                self.api.request("POST", f"/v1/worker/jobs/{job['id']}/step-result",
                                 {"outcome": "failed", "claim": step_claim(job)})
            else:
                self.api.request("POST", f"/v1/attempts/{job['attempt_id']}/finish",
                                 {"input_revision": job["input_revision"], "outcome": "failed"})
        except APIError as error:
            if error.status != 409 or error.code != "stale_attempt":
                raise
        if self.attempt(journal)["state"] not in TERMINAL:
            raise Blocked("attempt_not_terminal")
        self.acknowledge(journal)

    def terminate_group(self, child):
        for sig, seconds in ((signal.SIGTERM, self.stop_timeout), (signal.SIGKILL, self.stop_timeout)):
            try:
                os.killpg(child.pid, sig)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                child.poll()
                if not group_live(child.pid):
                    child.wait(timeout=1)
                    return
                time.sleep(0.05)
        raise Blocked("child_exit_unconfirmed")

    def execute(self, journal):
        if self.child is not None:
            raise Blocked("previous_child_cleanup_pending")
        job = journal["job"]
        if journal["phase"] != "claimed" or job["state"] != "claimed":
            raise Blocked("execution_not_confirmed")
        self.check_owner(journal)
        if self.attempt(journal)["state"] != "running":
            return self.reconcile(journal)
        workspace = self.workspaces / job["attempt_id"]
        workspace.mkdir(mode=0o700)  # Existing scratch is never reused for a new CAD execution.
        if "step" in job:
            self.convert_step(journal, workspace)
        else:
            self.spawn(journal, workspace)
        self.reconcile(journal)

    def convert_step(self, journal, workspace):
        job = journal["job"]
        path = f"/v1/worker/jobs/{job['id']}"
        reply = self.api.request("POST", path + "/step-input", step_claim(job))
        try:
            raw = base64.b64decode(reply["data_base64"], validate=True)
        except (KeyError, TypeError, ValueError):
            return
        if len(raw) != job["step"]["byte_length"] or hashlib.sha256(raw).hexdigest() != job["step"]["sha256"]:
            return
        scratch = workspace / "scratch"
        scratch.mkdir(mode=0o700)
        with tempfile.TemporaryFile(dir=scratch) as source, tempfile.TemporaryFile(dir=scratch) as output:
            source.write(raw)
            source.seek(0)
            self.spawn(journal, workspace, source, output)
            if journal.get("exit_reason") != "exited" or journal.get("exit_code") != 0 or self.stopping.is_set():
                return
            output.seek(0)
            data = output.read(12 * 1024 * 1024 + 1)
            if len(data) > 12 * 1024 * 1024:
                return
            try:
                snapshot = json.loads(data)
            except (ValueError, UnicodeError):
                return
            self.api.request("POST", path + "/step-result",
                             {"claim": step_claim(job), "outcome": "ready", "snapshot": snapshot})

    def spawn(self, journal, workspace, source=subprocess.DEVNULL, output=subprocess.DEVNULL):
        job = journal["job"]
        journal.update(phase="spawn_pending", workspace=str(workspace), child_group_exited=False)
        self.save(journal)
        if self.stopping.is_set():
            journal.update(phase="exited", child_group_exited=True, exit_reason="not_spawned")
            self.save(journal)
            return
        command = [self.cad_agent, "--api", self.api.url, "--attempt", job["attempt_id"],
                   "--workspace", str(workspace), "--python", self.python]
        if job.get("kind") in ("initial_square_washer", "initial_rect_pocket", "washer_hole"):
            command.extend(["--worker-initial-project", "--worker-id", self.worker_id])
        environment = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp",
                       "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                       "XDG_CACHE_HOME": str(workspace / "cache")}
        cwd = self.producer_dir
        if "step" in job:
            script = Path(self.producer_dir).resolve() / "cad_samples" / "step_origin.py"
            command = [self.python, "-I", "-B", str(script)]
            cwd = workspace / "scratch"
            environment.update(HOME=str(cwd), TMPDIR=str(cwd), XDG_CACHE_HOME=str(cwd / "cache"),
                               OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
        try:
            self.child = subprocess.Popen(command, cwd=cwd, env=environment,
                                          stdin=source, stdout=output,
                                          stderr=subprocess.DEVNULL, start_new_session=True,
                                          pass_fds=(self.lock_fd,))
        except OSError:
            journal.update(phase="exited", child_group_exited=True, exit_reason="spawn_failed")
            self.save(journal)
            return
        child = self.child
        try:
            info = process_stat(child.pid)
            journal.update(phase="running", child={"pid": child.pid, "group": child.pid,
                           "start_time": info["start_time"] if info else None,
                           "pid_namespace": pid_namespace()})
            self.save(journal)
            self.log("cad_started", attempt_id=job["attempt_id"])
            deadline = time.monotonic() + (min(self.task_timeout, 30) if "step" in job else self.task_timeout)
            check_at = time.monotonic() + 0.4
            reason = "exited"
            while child.poll() is None and not self.stopping.is_set() and time.monotonic() < deadline:
                if "step" in job and time.monotonic() >= check_at:
                    try:
                        row = self.api.request("GET", f"/v1/attempts/{job['id']}", timeout=0.5)
                        if row.get("state") in TERMINAL:
                            reason = "cancelled"
                            break
                    except APIError:
                        pass  # The atomic result fence remains authoritative.
                    check_at = time.monotonic() + 0.4
                self.stopping.wait(0.1)
            if self.stopping.is_set() or child.poll() is None:
                if reason != "cancelled":
                    reason = "stopped" if self.stopping.is_set() else "timeout"
                self.terminate_group(child)
            else:
                child.wait()
                if group_live(child.pid):
                    self.terminate_group(child)
            journal.update(phase="exited", child_group_exited=True,
                           exit_code=child.returncode, exit_reason=reason)
            self.save(journal)
            self.log("cad_exited", attempt_id=job["attempt_id"], exit_code=child.returncode)
        finally:
            if child.poll() is None or group_live(child.pid):
                self.terminate_group(child)
            self.child = None

    def step(self):
        if self.active.exists():
            journal = self.load_journal()
            if journal["phase"] == "reserved":
                return self.confirm(journal)
            return self.reconcile(journal)
        receipt = self.api.request("POST", "/v1/worker/jobs/claim", {"worker_id": self.worker_id})
        if receipt.get("job") is None:
            if receipt.get("resumed") is not False:
                raise Blocked("invalid_empty_claim")
            return
        job = validate_job(receipt["job"], self.worker_id)
        if job["state"] == "claimed":
            raise Blocked("claimed_job_has_no_local_journal")
        if job["state"] != "reserved" or type(receipt.get("resumed")) is not bool:
            raise Blocked("invalid_new_claim")
        # Only the API's explicit reserved state permits a new journal.
        journal = {"schema": JOURNAL_SCHEMA, "worker_id": self.worker_id, "job": job,
                   "phase": "reserved", "journal_id": str(uuid4()), "child_group_exited": False}
        self.confirm(journal)

    def run(self):
        last_error = None
        if os.environ.get("MARKER_SLICE_SCRATCH"):
            from worker_slice import SliceLane
            try:
                self.slice_lane = SliceLane(Path(os.environ["MARKER_SLICE_SCRATCH"]),
                                            Path(os.environ.get("MARKER_BAMBU_ROOT", "/opt/bambu")))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                print(f"Check read-only /opt/bambu, H2C presets and slice volume: {exc}",
                      file=sys.stderr, flush=True)
                raise Blocked("bambu_preflight_failed") from exc
        self.log("worker_ready")
        while not self.stopping.is_set():
            try:
                if self.slice_lane and not self.active.exists():
                    self.slice_lane.poll(self)
                    if self.stopping.is_set():
                        break
                self.step()
                last_error = None
            except (APIError, Blocked) as error:
                code = error.code if isinstance(error, APIError) else str(error)
                if code != last_error:
                    self.log("worker_blocked", code=code)
                    last_error = code
            self.stopping.wait(self.poll_seconds)
        # Shutdown never drops an unresolved journal to make another claim possible.
        self.log("worker_stopped", unresolved=self.active.exists())

    def close(self):
        if self.slice_lane:
            self.slice_lane.close()
        if self.child is not None:
            self.terminate_group(self.child)
            self.child = None
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default=os.environ.get("API_URL", "http://api:3000"))
    parser.add_argument("--work-dir", type=Path, default=os.environ.get("WORKER_ROOT", "/work"))
    parser.add_argument("--cad-agent", default="/app/bin/cad-agent")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--producer-dir", default="/app")
    parser.add_argument("--poll-seconds", type=float, default=1)
    parser.add_argument("--task-timeout", type=float, default=180)
    parser.add_argument("--stop-timeout", type=float, default=10)
    args = parser.parse_args()
    if min(args.poll_seconds, args.task_timeout, args.stop_timeout) <= 0:
        parser.error("intervals must be positive")
    worker = None
    try:
        worker = Worker(API(args.api), args.work_dir, args.cad_agent, args.python,
                        args.producer_dir, args.poll_seconds, args.task_timeout, args.stop_timeout)
        signal.signal(signal.SIGTERM, worker.stop)
        signal.signal(signal.SIGINT, worker.stop)
        worker.run()
        return 0
    except (Blocked, OSError, ValueError):
        print(json.dumps({"event": "worker_fatal", "code": "local_state_or_configuration_invalid"}), flush=True)
        return 1
    finally:
        if worker is not None:
            worker.close()


if __name__ == "__main__":
    raise SystemExit(main())

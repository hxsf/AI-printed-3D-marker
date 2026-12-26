"""Trusted local PCB host. The server owns one private output root for the producer.

Only job is message-derived. Trial receipts name snapshots relative to output_root.
No candidate is installed in the session, used as a new parent or opened by name.
"""

import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from uuid import UUID

from . import PcbTools, _ask, _reject
from .archive import PROFILE, fingerprint, verify_files
from .selected import BoardShift, PublicHarness, _Trial, preview_selected

_REQUIRED = {"request_id", "inspection", "expected_old_mm", "delta_x_mm"}
_MEASUREMENTS = ("sweep_size_mm", "minimum_gap_mm")
_ARTIFACTS = ("geometry-index.json", "model.glb", "model.stl", "model.brep", "diff/diff.json",
              "provenance.json", "readback.json", "section/section.json")


def _valid_id(value):
    try:
        return type(value) is str and str(UUID(value)) == value
    except ValueError:
        return False


def _sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read(path, *, limit=None):
    """Read one regular, single-link private file, checking size before allocation."""
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Expected a private trial file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1
                or (limit is not None and not 0 < meta.st_size <= limit)):
            raise ValueError("Invalid private trial file")
        data = stream.read(meta.st_size + 1)
        current = path.stat(follow_symlinks=False)
        if (len(data) != meta.st_size or not os.path.samestat(meta, current)
                or meta.st_ctime_ns != current.st_ctime_ns or path.resolve(strict=True) != path):
            raise ValueError("Trial file changed while reading")
        return data


def _receipt(directory, records):
    if len(records) != 2:
        raise ValueError("Missing completion record")
    raw = _read(directory / "result.json", limit=65536)
    receipt = json.loads(raw)
    if (sha256(raw).hexdigest() != records[1] or fingerprint(receipt) != records[1]
            or receipt["request_id"] != directory.name
            or receipt["job_sha256"] != records[0]):
        raise ValueError("Trial receipt mismatch")
    return receipt


def _completed(root, rid):
    if not _valid_id(rid):
        raise ValueError("Invalid trial request")
    claim = _read(root / f".{rid}.claim", limit=130)
    if not re.fullmatch(rb"(?:[0-9a-f]{64}\n){2}", claim):
        raise ValueError("Incomplete trial claim")
    return _receipt(root / rid, claim.decode("ascii").splitlines())


def _parent(tools, root, origin, inspection):
    """Resolve a direct parent from this producer's receipts. Never accept a path or use latest."""
    verify_files(tools._base, tools._version)
    if origin is None:
        return tools._base, tools._version
    if (type(origin) is not dict or set(origin) != {"kind", "request_id", "candidate_id", "manifest_sha256"}
            or origin["kind"] != "candidate" or not _valid_id(origin["request_id"])):
        raise ValueError("Expected a pinned candidate origin")
    rid = origin["request_id"]
    receipt = _completed(root, rid)
    if (receipt["status"] != "preview_only" or receipt["candidate_id"] != origin["candidate_id"]
            or receipt["version"]["identity"]["preview_id"] != origin["candidate_id"]
            or receipt["version"]["manifest_sha256"] != origin["manifest_sha256"]):
        raise ValueError("Candidate identity mismatch")
    snapshot = root / rid / "candidate/snapshot"
    verify_files(snapshot, receipt["version"])
    proof = json.loads(_read(snapshot / "provenance.json"))
    mark = proof["mark"]
    if (mark["request_id"] != rid or mark["job_sha256"] != receipt["job_sha256"]
            or fingerprint(mark["inspection"]) != fingerprint(inspection)
            or mark.get("root_version", proof["parent"]) != tools._version
            or proof["parent"] != receipt["parent"] or mark["source_version"] != receipt["parent"]):
        raise ValueError("Candidate belongs to another source selection")
    return snapshot, receipt["version"]


def read_trial_artifact(output_root, *, request_id, name):
    """Return only a completed trial's pinned, allowlisted bytes. Never resolve 'latest'."""
    if not _valid_id(request_id) or type(name) is not str or name not in _ARTIFACTS:
        raise ValueError("Unknown request or trial artifact")
    root = Path(output_root).resolve(strict=True)
    directory = root / request_id
    receipt = _completed(root, request_id)
    if receipt["status"] != "preview_only":
        raise ValueError("No trial artifacts")
    expected = receipt["artifacts"][name]
    data = _read(directory / "candidate/snapshot" / name, limit=expected["bytes"])
    if expected != {"sha256": sha256(data).hexdigest(), "bytes": len(data)}:
        raise ValueError("Trial artifact mismatch")
    return data


def _compute(tools, port, job, trial):
    # A partial answer must not hide a contradicting measurement.
    size, gap = job.get("sweep_size_mm"), job.get("minimum_gap_mm")
    if ((size is not None and size != PROFILE["sweep_size_mm"])
            or (gap is not None and (type(gap) not in (int, float) or gap != PROFILE["minimum_gap_mm"]))):
        return _reject("stale_clearance_basis")
    missing = [key for key in _MEASUREMENTS if job.get(key) is None]
    if missing:
        return _ask(*missing)
    pick = job["inspection"]
    return preview_selected(
        tools, api_port=port, inspection=pick, _trial=trial,
        shift=BoardShift(job["expected_old_mm"], job["delta_x_mm"]),
        harness=PublicHarness(fingerprint(pick), tuple(size), gap))


def _seal(trial, result):
    if result["status"] == "preview_only":
        snapshot = trial.directory / "candidate/snapshot"
        verify_files(snapshot, result["version"])
        raw = _read(snapshot / "manifest.json")
        if sha256(raw).hexdigest() != result["version"]["manifest_sha256"]:
            raise ValueError("Trial manifest changed before sealing")
        manifest = json.loads(raw)
        for path in (trial.directory / "candidate").rglob("*"):
            if path.is_file():
                path.chmod(0o400)
        result.update(snapshot=f"{trial.directory.name}/candidate/snapshot",
                      candidate_id=result["version"]["identity"]["preview_id"],
                      artifacts={name: manifest["artifacts"][name] for name in _ARTIFACTS})


def run_trial(tools, *, api_port, job, output_root):
    """Serialize one UUID across local processes. A lost or incomplete claim never restarts CAD."""
    if type(job) is dict and "decision" in job:
        from ..selected_drivers import preview_edit
        return preview_edit(tools, api_port=api_port, job=job, output_root=output_root)
    if type(job) is not dict or not _valid_id(job.get("request_id")):
        return _reject("invalid_request")
    rid = job["request_id"]

    def reject(reason):
        return {"request_id": rid, **_reject(reason)}

    if type(tools) is not PcbTools or not tools._base.is_dir():
        return reject("host_unavailable")
    if (type(api_port) is not int or not 0 < api_port <= 65535 or not _REQUIRED <= job.keys()
            or job.keys() - _REQUIRED - set(_MEASUREMENTS) - {"origin"} or type(job["inspection"]) is not dict
            or ("origin" in job and type(job["origin"]) is not dict)
            or type(job["expected_old_mm"]) not in (int, float) or type(job["delta_x_mm"]) not in (int, float)):
        return reject("invalid_request")
    if "origin" in job:
        from ..selected_drivers import _compute_edit
        return _once(tools, job, output_root, lambda frozen, trial:
                     _compute_edit(tools, api_port, frozen, trial, legacy=True))
    return _once(tools, job, output_root, lambda frozen, trial: _compute(tools, api_port, frozen, trial))


def _once(tools, job, output_root, compute):
    """The host takes the per-request lock before any selection query or native operation."""
    return _claim(job, output_root, compute, replay=tools)


def _claim(job, output_root, compute, *, replay=None):
    """Without a full local parent, require a new claim. The live channel owns replay."""
    rid = job["request_id"]
    if not _valid_id(rid):
        raise ValueError("Invalid claim identifier")

    def reject(reason):
        return {"request_id": rid, **_reject(reason)}

    try:
        # Freeze exactly the data used for both the claim and the native computation.
        job = json.loads(json.dumps(job, allow_nan=False))
        job_hash = fingerprint(job)
    except (ValueError, TypeError):
        return reject("invalid_request")

    try:
        root = Path(output_root).resolve()
        if (replay is not None and root.is_relative_to(replay._base.parent)
                or replay is None and root != Path(output_root).absolute()):
            return reject("invalid_request")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = root / rid
        # The claim lives outside the candidate directory, even if the latter
        # disappears. Lock only this UUID, never the API database or other trials.
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
        fd = os.open(root / f".{rid}.claim", flags | (os.O_EXCL if replay is None else 0), 0o600)
        with os.fdopen(fd, "r+", encoding="ascii") as claim:
            fcntl.flock(claim, fcntl.LOCK_EX)
            records = claim.read().splitlines()
            if records:
                if replay is None:
                    return reject("execution_uncertain")
                if records[0] != job_hash:
                    return reject("submission_conflict")
                if len(records) != 2:
                    return reject("execution_uncertain")
                result = _receipt(directory, records)
                if result["status"] == "preview_only":
                    _, parent = _parent(replay, root, job.get("origin"), job["inspection"])
                    if result["parent"] != parent:
                        return reject("source_target_mismatch")
                    verify_files(directory / "candidate/snapshot", result["version"])
                return result
            if directory.exists() or directory.is_symlink():
                return reject("execution_uncertain")

            directory.mkdir(mode=0o700)
            claim.write(job_hash + "\n")
            claim.flush()
            os.fsync(fd)
            _sync_dir(root)
            trial = _Trial(directory, job_hash)
            result = compute(job, trial)
            _seal(trial, result)
            result.update(request_id=rid, job_sha256=job_hash)
            with (directory / "result.json").open("x") as receipt:
                json.dump(result, receipt, sort_keys=True, allow_nan=False)
                receipt.flush()
                os.fchmod(receipt.fileno(), 0o400)
                os.fsync(receipt.fileno())
            _sync_dir(directory)
            claim.write(fingerprint(result) + "\n")
            claim.flush()
            os.fsync(fd)
            return result
    except (OSError, ValueError, RuntimeError, TypeError, KeyError):
        return reject("verification_failed")

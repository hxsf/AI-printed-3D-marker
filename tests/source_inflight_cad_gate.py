"""Acceptance only: hold a live real source CAD build after its STEP export.

The unmodified production runner retains stdin/stdout ownership. This wrapper
copies its stdin for public-input digests and gates only after the real exporter
has written model.brep and model.step. No snapshot or geometry is fabricated.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import resource
import runpy
import sys
import time
from uuid import uuid4


GATE = Path("/tmp/cad-gate.json")
RELEASE = Path("/tmp/release-cad")
MAX_GATE_SECONDS = 45.0
PRODUCTION = Path(__file__).with_name("__production_main__.py")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def artifact(path):
    raw = path.read_bytes()
    return {"path": str(path), "byte_length": len(raw), "sha256": digest(raw)}


def marker(record):
    pending = GATE.with_suffix(".tmp")
    pending.write_text(json.dumps(record, sort_keys=True, allow_nan=False) + "\n")
    pending.replace(GATE)


def main():
    # Preserve the production address-space limit before importing CadQuery.
    resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))
    raw_job = sys.stdin.buffer.read()
    text_job = raw_job.decode("utf-8")
    job = json.loads(text_job)
    identity = job["base_identity"]
    input_evidence = {
        "job_sha256": digest(raw_job),
        "base_identity": dict(identity),
        "job_files": {
            name: {"sha256": digest(text.encode("utf-8")),
                   "byte_length": len(text.encode("utf-8"))}
            for name, text in sorted(job["files"].items())
        },
        "production_runner_sha256": digest(PRODUCTION.read_bytes()),
        "acceptance_wrapper_sha256": digest(Path(__file__).read_bytes()),
    }
    sys.stdin = io.StringIO(text_job)
    sys.path.insert(0, "/app")
    from cad_samples import generate

    original_export_step = generate.export_step
    gated = False

    def export_with_gate(shape, path):
        nonlocal gated
        original_export_step(shape, path)
        path = Path(path)
        if gated or path.name != "model.step" or path.parent.name != "preview":
            return
        brep = path.with_name("model.brep")
        if not brep.is_file():
            raise RuntimeError("CAD acceptance gate requires the real exported BREP")
        if RELEASE.exists():
            raise RuntimeError("CAD acceptance release existed before the worker reached its gate")
        gated = True
        reached = time.monotonic()
        record = {
            "schema": "source-cad-acceptance-gate/v1",
            "gate_id": str(uuid4()),
            "namespace_pid": os.getpid(),
            "phase": "real_step_exported_before_meshing",
            "state": "waiting",
            "reached_monotonic_seconds": reached,
            "maximum_wait_seconds": MAX_GATE_SECONDS,
            "release_path": str(RELEASE),
            "brep": artifact(brep),
            "step": artifact(path),
            **input_evidence,
        }
        marker(record)
        deadline = reached + MAX_GATE_SECONDS
        while not RELEASE.is_file():
            if time.monotonic() >= deadline:
                record.update(state="expired", wait_seconds=time.monotonic() - reached)
                marker(record)
                raise RuntimeError("CAD acceptance gate expired without release")
            time.sleep(0.05)
        record.update(state="released", wait_seconds=time.monotonic() - reached)
        marker(record)

    generate.export_step = export_with_gate
    runpy.run_path(str(PRODUCTION), run_name="__main__")
    if not gated:
        raise RuntimeError("Production source runner returned without the real CAD acceptance gate")


if __name__ == "__main__":
    main()

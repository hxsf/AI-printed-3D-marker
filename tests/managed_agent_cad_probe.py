"""Acceptance image only. Pause a real CAD child after STEP export and before meshing."""
import json
import os
from pathlib import Path
import sys
import time

if "build-candidate" in sys.orig_argv:
    # At site initialization Python has not inserted the -m working directory yet.
    sys.path.insert(0, os.getcwd())
    from cad_samples import generate

    export_step = generate.export_step

    def export_with_gate(shape, path):
        export_step(shape, path)
        workspace = Path("/work")
        pending = workspace / "cad-gate.tmp"
        pending.write_text(json.dumps({"namespace_pid": os.getpid(), "phase": "step_exported"}))
        pending.replace(workspace / "cad-gate.json")
        deadline = time.monotonic() + 210
        while not (workspace / "release-cad").exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("CAD acceptance gate expired")
            time.sleep(0.05)

    generate.export_step = export_with_gate

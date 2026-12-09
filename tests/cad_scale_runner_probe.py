"""Time the unmodified source runner at Python statement boundaries."""
import base64
import inspect
import json
from pathlib import Path
import runpy
import sys
import tempfile
import time

directory = Path(__file__).absolute().parent
runner = next((path for path in (directory / "original.py", directory / "source_runner/__main__.py",
                                directory.parent / "cad_samples/source_runner/__main__.py")
               if path.is_file()))
module = runpy.run_path(str(runner))
build = module["build"]


def measure(root, job):
    marks = {}
    source, start = inspect.getsourcelines(build)
    markers = {
        "source": "source = root",
        "cad": "with redirect_stdout",
        "brep_step": "directory = root",
        "mesh": "mesh = export_meshes",
        "index_manifest": "index = ",
        "encode": "return {\"manifest_base64\"",
    }
    rows = {name: next(i for i, line in enumerate(source, start) if line.strip().startswith(prefix))
            for name, prefix in markers.items()}
    # Include the post-mesh BREP reload in the index phase.
    rows["index_manifest"] -= 1
    line_to_phase = {line: phase for phase, line in rows.items()}

    def trace(frame, event, _):
        if frame.f_code is not build.__code__:
            return None
        if event == "line" and frame.f_lineno in line_to_phase:
            marks.setdefault(line_to_phase[frame.f_lineno], time.perf_counter())
        return trace

    previous = sys.gettrace()
    sys.settrace(trace)
    try:
        snapshot = build(root, job)
    finally:
        sys.settrace(previous)
    marks["done"] = time.perf_counter()
    phases = list(markers)
    elapsed = {phase: marks[following] - marks[phase]
               for phase, following in zip(phases, phases[1:] + ["done"])}
    return snapshot, elapsed


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        snapshot, timings = measure(Path(temp), json.load(sys.stdin))
        empty = {"manifest_base64": "", "artifacts": dict.fromkeys(snapshot["artifacts"], ""),
                 "source_files": dict.fromkeys(snapshot["source_files"], "")}
        wire_bytes = len(json.dumps(empty)) + len(snapshot["manifest_base64"]) + sum(
            len(value) for key in ("artifacts", "source_files") for value in snapshot[key].values()
        )
        print("CAD_SCALE_RUNNER " + json.dumps({
            "seconds": timings, "runner_stdout_bytes": wire_bytes,
            "artifacts_bytes": {name: entry["bytes"] for name, entry in
                                json.loads(base64.b64decode(snapshot["manifest_base64"]))["artifacts"].items()},
        }), file=sys.stderr, flush=True)
        start = time.perf_counter()
        json.dump(snapshot, sys.stdout, allow_nan=False)
        sys.stdout.flush()
        print("CAD_SCALE_WIRE " + str(time.perf_counter() - start), file=sys.stderr, flush=True)

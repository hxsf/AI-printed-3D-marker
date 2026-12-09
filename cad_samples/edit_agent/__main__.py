"""Run the deterministic fan-seat edit from the Agent's saved plan."""

import argparse
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys

from ..model import PARAMETERS, is_edited_recess
from ..snapshot import resolve


def edit(workspace: Path) -> None:
    plan = json.loads((workspace / "plan.json").read_bytes())
    base = workspace / "base"
    manifest = json.loads((base / "manifest.json").read_bytes())
    depth = plan["depth_mm"]
    if not math.isfinite(depth) or not 0 < depth < PARAMETERS["thickness"]:
        raise ValueError("Recess depth must be finite and between zero and the plate thickness")
    if plan["schema"] == "fan-seat-recess-depth/v1":
        reference = plan["cad_reference"]
        if reference["kind"] != "face":
            raise ValueError("The depth command requires a counterbore wall face annotation")
        selected = resolve(base, reference)["description"]
        base_depth = manifest["parameters"].get("edited_recess_depth_mm", PARAMETERS["recess_depth"])
        if selected["geometry_type"] != "CYLINDER" or not is_edited_recess(selected, base_depth, "face"):
            raise ValueError("Annotation must select the (18,18) counterbore wall")
    elif plan["schema"] != "manual-fan-seat-recess-depth/v1" or "cad_reference" in plan or "annotation_id" in plan:
        raise ValueError("Unsupported fan-seat edit plan")

    # Copy only the trusted producer code from this installation. Archived CAD
    # source is downloadable evidence and is never executed by the Agent.
    runtime = workspace / "runtime"
    package = runtime / "cad_samples"
    package.mkdir(parents=True)
    for path in sorted(Path(__file__).resolve().parents[1].iterdir()):
        if path.is_file() and path.suffix in (".py", ".txt"):
            shutil.copyfile(path, package / path.name)
    model = package / "model.py"
    source, changes = re.subn(r"(?m)^EDITED_RECESS_DEPTH_MM = [0-9.]+$",
                              f"EDITED_RECESS_DEPTH_MM = {depth!r}", model.read_text())
    if changes != 1:
        raise ValueError("Trusted source has no unique counterbore depth parameter")
    model.write_text(source)
    subprocess.run([sys.executable, "-E", "-s", "-B", "-m", "cad_samples", "build-candidate",
                    "--base", str(base), "--output", str(workspace / "candidate")],
                   cwd=runtime, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    args = parser.parse_args()
    try:
        edit(args.workspace.resolve())
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"CAD edit failed: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Query exact sections and CAD edge loops in a versioned sample snapshot."""

import argparse
import json
from pathlib import Path
import sys

from OCP.Standard import Standard_Failure

from .direction import PickUnresolved, pick_direction
from .loops import edge_loops
from .section import section


def read_reference(path):
    reference = json.loads(path.read_text())
    if not isinstance(reference, dict):
        raise ValueError("Geometry reference must be an object")
    return reference


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)

    cut = subcommands.add_parser("section", help="Compute an exact BREP section for a plane")
    cut.add_argument("--snapshot", type=Path, required=True)
    cut.add_argument("--section-id", required=True)
    cut.add_argument("--revision", type=int, required=True)
    cut.add_argument("--origin", type=float, nargs=3, metavar=("X", "Y", "Z"), required=True)
    cut.add_argument("--normal", type=float, nargs=3, metavar=("X", "Y", "Z"), required=True)
    cut.add_argument("--output", type=Path, required=True)

    loops = subcommands.add_parser("edge-loops", help="List closed CAD boundaries for an edge or face")
    loops.add_argument("--snapshot", type=Path, required=True)
    loops.add_argument("--edge", type=Path, help="Versioned CAD edge reference JSON")
    loops.add_argument("--face", type=Path, help="Versioned CAD face reference JSON")

    pick = subcommands.add_parser("pick-direction", help="Resolve a CAD normal or tangent at a pick")
    pick.add_argument("--snapshot", type=Path, required=True)
    pick.add_argument("--reference", type=Path, required=True)
    pick.add_argument("--point", type=float, nargs=3, metavar=("X", "Y", "Z"), required=True)
    pick.add_argument("--max-distance-mm", type=float, required=True)

    args = parser.parse_args()
    try:
        if args.command == "section":
            result = section(args.snapshot, args.output, section_id=args.section_id,
                             revision=args.revision, origin=args.origin, normal=args.normal)
        elif args.command == "edge-loops":
            result = edge_loops(args.snapshot, read_reference(args.edge) if args.edge else None,
                                read_reference(args.face) if args.face else None)
        else:
            result = pick_direction(args.snapshot, read_reference(args.reference),
                                    args.point, args.max_distance_mm)
    except (ValueError, OSError, KeyError, IndexError, RuntimeError, Standard_Failure) as error:
        failure = {"status": "error", "message": str(error)}
        if isinstance(error, PickUnresolved):
            failure["code"] = "pick_unresolved"
        if args.command == "section":
            failure.update(section_id=args.section_id, revision=args.revision)
        print(json.dumps(failure, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

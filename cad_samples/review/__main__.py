"""Read exact geometry from a versioned CAD sample snapshot."""

import argparse
import json
from pathlib import Path
import sys

from OCP.Standard import Standard_Failure

from .direction import PickUnresolved, pick_direction
from .comparison import comparison_section
from .loops import edge_loops
from .measurement import interference, measure_circle, measure_distance, measure_gap
from .section import section


def read_reference(path):
    reference = json.loads(path.read_text())
    if not isinstance(reference, dict):
        raise ValueError("Geometry reference must be an object")
    return reference


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)

    cut = subcommands.add_parser("section", help="Compute an exact BREP section for a plane")
    cut.add_argument("--snapshot", type=Path, required=True)
    cut.add_argument("--section-id", required=True)
    cut.add_argument("--revision", type=int, required=True)
    cut.add_argument("--origin", type=float, nargs=3, metavar=("X", "Y", "Z"), required=True)
    cut.add_argument("--normal", type=float, nargs=3, metavar=("X", "Y", "Z"), required=True)
    cut.add_argument("--output", type=Path, required=True)

    compared = subcommands.add_parser("comparison-section", help="Section an archived part-comparison region")
    compared.add_argument("--snapshot", type=Path, required=True)
    compared.add_argument("--comparison-id", required=True)
    compared.add_argument("--part-id", required=True)
    compared.add_argument("--side", choices=("removed", "added"), required=True)
    compared.add_argument("--section-id", required=True)
    compared.add_argument("--revision", type=int, required=True)
    compared.add_argument("--origin", type=float, nargs=3, required=True)
    compared.add_argument("--normal", type=float, nargs=3, required=True)
    compared.add_argument("--output", type=Path, required=True)

    loops = subcommands.add_parser("edge-loops", help="List closed CAD boundaries for an edge or face")
    loops.add_argument("--snapshot", type=Path, required=True)
    loops.add_argument("--edge", type=Path, help="Versioned CAD edge reference JSON")
    loops.add_argument("--face", type=Path, help="Versioned CAD face reference JSON")

    pick = subcommands.add_parser("pick-direction", help="Resolve a CAD normal or tangent at a pick")
    pick.add_argument("--snapshot", type=Path, required=True)
    pick.add_argument("--reference", type=Path, required=True)
    pick.add_argument("--point", type=float, nargs=3, metavar=("X", "Y", "Z"), required=True)
    pick.add_argument("--max-distance-mm", type=float, required=True)

    distance = subcommands.add_parser("measure-distance", help="Measure between two CAD picks")
    distance.add_argument("--snapshot", type=Path, required=True)
    distance.add_argument("--points", type=Path, required=True, help="Two versioned CAD picks as JSON")

    gap = subcommands.add_parser("measure-gap", help="Shortest distance between trimmed CAD faces or edges")
    gap.add_argument("--snapshot", type=Path, required=True)
    gap.add_argument("--references", type=Path, required=True, help="Two versioned CAD references as JSON")

    pair = subcommands.add_parser("interference", help="Common volume of two named solids")
    pair.add_argument("--snapshot", type=Path, required=True)
    pair.add_argument("--left", required=True)
    pair.add_argument("--right", required=True)

    circle = subcommands.add_parser("measure-circle", help="Read an analytic CAD edge diameter")
    circle.add_argument("--snapshot", type=Path, required=True)
    circle.add_argument("--edge", type=Path, required=True, help="Versioned CAD edge reference JSON")

    args = parser.parse_args(argv)
    try:
        if args.command == "section":
            result = section(args.snapshot, args.output, section_id=args.section_id,
                             revision=args.revision, origin=args.origin, normal=args.normal)
        elif args.command == "comparison-section":
            result = comparison_section(args.snapshot, args.output, comparison_id=args.comparison_id,
                                        part_id=args.part_id, side=args.side,
                                        section_id=args.section_id, revision=args.revision,
                                        origin=args.origin, normal=args.normal)
        elif args.command == "edge-loops":
            result = edge_loops(args.snapshot, read_reference(args.edge) if args.edge else None,
                                read_reference(args.face) if args.face else None)
        elif args.command == "pick-direction":
            result = pick_direction(args.snapshot, read_reference(args.reference),
                                    args.point, args.max_distance_mm)
        elif args.command == "interference":
            result = interference(args.snapshot, args.left, args.right)
        elif args.command == "measure-distance":
            result = measure_distance(args.snapshot, json.loads(args.points.read_text()))
        elif args.command == "measure-gap":
            result = measure_gap(args.snapshot, json.loads(args.references.read_text()))
        else:
            result = measure_circle(args.snapshot, read_reference(args.edge))
    except (ValueError, OSError, KeyError, IndexError, RuntimeError, Standard_Failure) as error:
        failure = {"status": "error", "message": str(error)}
        if isinstance(error, PickUnresolved):
            failure["code"] = "pick_unresolved"
        if args.command in ("section", "comparison-section"):
            failure.update(section_id=args.section_id, revision=args.revision)
        print(json.dumps(failure, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

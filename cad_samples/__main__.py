"""Resolve and compare archived CAD geometry."""

import argparse
import json
from pathlib import Path
import sys

from .generate import compare
from .snapshot import resolve
from .part_comparison import compare_snapshots


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    lookup = commands.add_parser("resolve", help="Resolve a version-bound CAD face/edge reference")
    lookup.add_argument("--snapshot", type=Path, required=True)
    lookup.add_argument("--reference", type=Path, required=True)
    difference = commands.add_parser("compare", help="Compare actual archived CAD solids")
    difference.add_argument("--before", type=Path, required=True)
    difference.add_argument("--after", type=Path, required=True)
    difference.add_argument("--output", type=Path, required=True)
    instances = commands.add_parser("compare-parts", help="Separate declared part placement from local shape changes")
    instances.add_argument("--before", type=Path, required=True)
    instances.add_argument("--after", type=Path, required=True)
    instances.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "resolve":
            result = resolve(args.snapshot, json.loads(args.reference.read_text()))
        elif args.command == "compare-parts":
            result = compare_snapshots(args.before, args.after, args.output)
        else:
            result = compare(args.before, args.after, args.output)
    except (ValueError, OSError, KeyError, IndexError, RuntimeError) as error:
        print(json.dumps({"status": "error", "message": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Synthetic contract fixture; no CAD kernel or manufacturing validation.

Usage: python3 tetrahedron.py EDGE_MM OUTPUT.stl
This creates the same deterministic triangle data embedded in the fake Agent.
The labels used by that Agent are local test labels, not CAD topology identities.
"""
import sys


def stl(edge_mm):
    origin = (0, 0, 0)
    x = (edge_mm, 0, 0)
    y = (0, edge_mm, 0)
    z = (0, 0, edge_mm)
    triangles = [(origin, y, x), (origin, x, z), (origin, z, y), (x, y, z)]
    lines = ["solid synthetic_contract_fixture"]
    for triangle in triangles:
        lines += ["  facet normal 0 0 0", "    outer loop"]
        lines += [f"      vertex {a} {b} {c}" for a, b, c in triangle]
        lines += ["    endloop", "  endfacet"]
    lines += ["endsolid synthetic_contract_fixture"]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    with open(sys.argv[2], "w", encoding="ascii", newline="\n") as output:
        output.write(stl(int(sys.argv[1])))

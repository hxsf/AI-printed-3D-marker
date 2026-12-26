"""Trusted synthetic fixture worker. Run with Debian's FreeCAD Python, isolated from CadQuery."""

import json
from pathlib import Path
import sys

sys.path.insert(0, "/usr/lib/freecad/lib")
import FreeCAD as App
import Part

# All lengths in mm. +X points from the board towards the right wall.
DRIVEN = {"Board": "Layout.BoardX - 8 mm", "KnobHole": "Layout.BoardX",
          "Recess": "Layout.BoardX + 4 mm", "Stop": "Layout.BoardX - 7 mm"}
PARTS = ("Board", "Panel", "Housing")


def fixture():
    doc = App.newDocument("PublicPCB")
    layout = doc.addObject("App::VarSet", "Layout")
    layout.addProperty("App::PropertyLength", "BoardX", "Assembly")
    layout.BoardX = 20

    def placed(kind, name, origin, axis=(0, 0, 1)):
        obj = doc.addObject("Part::" + kind, name)
        obj.Placement = App.Placement(App.Vector(*origin),
                                      App.Rotation(App.Vector(0, 0, 1), App.Vector(*axis)))
        if name in DRIVEN:
            obj.setExpression("Placement.Base.x", DRIVEN[name])
        return obj

    def box(name, size, origin):
        obj = placed("Box", name, origin)
        obj.Length, obj.Width, obj.Height = size
        return obj

    def tube(name, radius, length, origin, axis):
        obj = placed("Cylinder", name, origin, axis)
        obj.Radius, obj.Height = radius, length
        return obj

    def combine(name, base, tool, kind="Cut"):
        obj = doc.addObject("Part::" + kind, name)
        obj.Base, obj.Tool = base, tool
        base.Visibility = tool.Visibility = False
        return obj

    box("Board", (16, 16, 1.6), (0, 5, 11))
    blank = box("Blank", (46, 2, 20), (0, 0, 0))
    bore = tube("KnobHole", 2.5, 4, (0, -1, 10), (0, 1, 0))
    pocket = box("Recess", (3, 2, 3), (0, 1, 7))
    stop = box("Stop", (2, 2.5, 4), (0, 1.5, 7))
    panel = combine("Recessed", combine("Drilled", blank, bore), pocket)
    combine("Panel", panel, stop, "Fuse")

    outer = box("Outer", (46, 23, 20), (0, 3, 0))
    cavity = box("Cavity", (42, 22, 20), (2, 2, 2))
    opening = tube("CableOpening", 3, 4, (43, 13, 12), (1, 0, 0))
    combine("Housing", combine("Tray", outer, cavity), opening)
    return doc


def read(doc, expected):
    doc.recompute()
    if doc.Layout.BoardX.Value != expected or not all(obj.isValid() for obj in doc.Objects):
        raise ValueError("Unexpected BoardX or failed recompute")
    for name, expression in DRIVEN.items():
        if doc.getObject(name).ExpressionEngine != [(".Placement.Base.x", expression)]:
            raise ValueError("Lost native placement expression")
    shapes = [doc.getObject(name).Shape for name in PARTS]
    if not all(shape.isValid() and len(shape.Solids) == 1 for shape in shapes):
        raise ValueError("Expected three valid FreeCAD parts")
    return shapes


def build(x, old):
    # Only a digest-checked copy of this process family's own root FCStd is staged.
    if old is None:
        doc = fixture()
    else:
        doc = App.openDocument(str(Path("parent.FCStd").resolve()))
        read(doc, old)
        doc.Layout.BoardX = x
    read(doc, x)
    path = str(Path("model.FCStd").resolve())
    doc.saveAs(path)
    App.closeDocument(doc.Name)

    doc = App.openDocument(path)
    shapes = read(doc, x)
    brep = str(Path("model.brep").resolve())
    Part.Compound(shapes).exportBrep(brep)
    saved = Part.read(brep)
    if not saved.isValid() or len(saved.Solids) != len(shapes):
        raise ValueError("Invalid round-trip BREP")
    for part, solid in zip(shapes, saved.Solids, strict=True):
        if part.cut(solid).Volume > 1e-7 or solid.cut(part).Volume > 1e-7:
            raise ValueError("BREP differs from reopened native part")
    result = {"board_x_mm": doc.Layout.BoardX.Value, "parts": PARTS,
              "expressions": DRIVEN, "kernel": {"FreeCAD": ".".join(App.Version()[:3]),
                                                "FreeCAD-OCC": Part.OCC_VERSION}}
    App.closeDocument(doc.Name)
    Path("readback.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    job = json.load(sys.stdin)
    x, old = job["board_x_mm"], job["expected_old_mm"]
    if (sys.argv[1:] or set(job) != {"board_x_mm", "expected_old_mm"}
            or type(x) not in (int, float) or not 12 <= x <= 28
            or (old is not None and type(old) not in (int, float))):
        raise ValueError("Expected a numeric public fixture job")
    build(x, old)

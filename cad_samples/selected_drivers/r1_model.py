"""Fixed FreeCAD counterpart of the public R1 datum. Run only by the local host."""

import json
from pathlib import Path
import sys

sys.path.insert(0, "/usr/lib/freecad/lib")
import FreeCAD as App
import Part


def fixture():
    doc = App.newDocument("PublicR1")
    base = doc.addObject("Part::Box", "BasePlate")
    base.Length, base.Width, base.Height = 40, 24, 3
    left = doc.addObject("Part::Box", "Left")
    left.Length, left.Width, left.Height = 8, 8, 10
    left.Placement = App.Placement(App.Vector(5, 8, 3), App.Rotation())
    right = doc.addObject("Part::Cylinder", "Right")
    right.Radius, right.Height = 4, 8
    right.Placement = App.Placement(App.Vector(30, 12, 3), App.Rotation())
    return doc


def read(doc, height):
    doc.recompute()
    objects = (doc.BasePlate, doc.Left, doc.Right)
    if (len(doc.Objects) != 3 or doc.Left.Height.Value != height
            or any(not obj.isValid() or not obj.Shape.isValid() or obj.ExpressionEngine for obj in objects)):
        raise ValueError("Invalid R1 document or stale Left.Height")
    return [obj.Shape for obj in objects]


def build(height, old):
    if old is None:
        doc = fixture()
    else:
        doc = App.openDocument(str(Path("parent.FCStd").resolve()))
        read(doc, old)
        doc.Left.Height = height
    read(doc, height)
    path = str(Path("model.FCStd").resolve())
    doc.saveAs(path)
    App.closeDocument(doc.Name)
    doc = App.openDocument(path)
    shapes = read(doc, height)
    brep = str(Path("model.brep").resolve())
    Part.Compound(shapes).exportBrep(brep)
    saved = Part.read(brep)
    if not saved.isValid():
        raise ValueError("Invalid R1 BREP")
    for actual, solid in zip(shapes, saved.Solids, strict=True):
        if actual.cut(solid).Volume > 1e-7 or solid.cut(actual).Volume > 1e-7:
            raise ValueError("R1 BREP differs from the reopened FCStd")
    result = {"left_height_mm": doc.Left.Height.Value, "left_top_mm": doc.Left.Shape.BoundBox.ZMax,
              "parts": ["base", "left", "right"], "kernel": {"FreeCAD": ".".join(App.Version()[:3]),
                                                              "FreeCAD-OCC": Part.OCC_VERSION}}
    App.closeDocument(doc.Name)
    Path("readback.json").write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    job = json.load(sys.stdin)
    height, old = job["left_height_mm"], job["expected_old_mm"]
    if (sys.argv[1:] or set(job) != {"left_height_mm", "expected_old_mm"}
            or type(height) not in (int, float) or not 10 <= height <= 11
            or (old is None and height != 10)
            or (old is not None and (type(old) not in (int, float) or not 10 <= old < height))):
        raise ValueError("Expected one bounded numeric R1 height")
    build(height, old)

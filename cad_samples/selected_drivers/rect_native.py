"""Fixed isolated worker. Its sole input is a validated vector of integer lengths.

The parent, if present, is a private verified copy of a previously generated
root or first child. Never open the uploaded archive. All document names are local aliases.
"""

from hashlib import sha256
import json
import math
from pathlib import Path
import sys

# -I excludes the script directory. Import only the adjacent trusted helpers.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from partdesign_native import checked, recompute
from rect_values import valid_dims


def _points(dims):
    x, y, dx, dy = dims[3:7]
    return [(a / 100, b / 100, 0) for a, b in
            ((x, y), (x + dx, y), (x + dx, y + dy), (x, y + dy))]


def _build(doc, dims, app, part):
    body = doc.addObject("PartDesign::Body", "Body")
    stock = body.newObject("PartDesign::AdditiveBox", "Stock")
    stock.Length, stock.Width, stock.Height = (v / 100 for v in dims[:3])
    stock.Placement = app.Placement(app.Vector(0, 0, -dims[2] / 100), app.Rotation())
    recompute(doc)
    sketch = body.newObject("Sketcher::SketchObject", "Sketch")
    points = _points(dims)
    for start, end in zip(points, points[1:] + points[:1], strict=True):
        sketch.addGeometry(part.LineSegment(app.Vector(*start), app.Vector(*end)), False)
    recompute(doc)
    pocket = body.newObject("PartDesign::Pocket", "Pocket")
    pocket.Profile = sketch
    pocket.Length = dims[-1] / 100
    recompute(doc)


def _inspect(doc, dims, depth, part):
    body, stock, sketch, pocket = doc.Body, doc.Stock, doc.Sketch, doc.Pocket
    length, width, t, x, y, dx, dy, _ = [v / 100 for v in dims]
    if (body.TypeId != "PartDesign::Body" or stock.TypeId != "PartDesign::AdditiveBox"
            or sketch.TypeId != "Sketcher::SketchObject" or pocket.TypeId != "PartDesign::Pocket"
            or len(doc.Objects) != 11 or body.Group != [stock, sketch, pocket] or body.Tip != pocket
            or stock.BaseFeature or pocket.BaseFeature != stock or pocket.Profile[0] != sketch
            or pocket.Profile[1] or any(obj.ExpressionEngine for obj in doc.Objects)
            or (stock.Length.Value, stock.Width.Value, stock.Height.Value) != (length, width, t)
            or sketch.ConstraintCount or sketch.GeometryCount != 4 or stock.Suppressed
            or pocket.Type != "Length" or pocket.Suppressed or pocket.Reversed or pocket.Midplane
            or pocket.Offset.Value or pocket.TaperAngle.Value or pocket.TaperAngle2.Value
            or pocket.UseCustomVector or not pocket.AlongSketchNormal
            or list(pocket.Direction) != [0, 0, -1] or pocket.Length.Value != depth
            or pocket.getEditorMode("Length") or not body.Shape.isValid() or len(body.Shape.Solids) != 1
            or abs(body.Shape.Volume - (length * width * t - dx * dy * depth)) > 1e-4):
        raise ValueError("Generated feature chain mismatch")
    for obj, z in ((body, 0), (sketch, 0), (stock, -t), (pocket, -t)):
        if list(obj.Placement.Base) != [0, 0, z] or obj.Placement.Rotation.Angle != 0:
            raise ValueError("Unexpected native placement")
    corners = _points(dims)
    for i, line in enumerate(sketch.Geometry):
        if (not isinstance(line, part.LineSegment) or sketch.getConstruction(i)
                or math.dist(list(line.StartPoint), corners[i]) > 1e-7
                or math.dist(list(line.EndPoint), corners[(i + 1) % 4]) > 1e-7):
            raise ValueError("Changed native profile")
    for obj in (pocket, body):
        floor, = [face for face in obj.Shape.Faces if isinstance(face.Surface, part.Plane)
                  and face.normalAt(0, 0).z > 1 - 1e-7 and abs(face.Area - dx * dy) < 1e-5
                  and abs(face.BoundBox.ZMin + depth) < 1e-7 and abs(face.BoundBox.ZMax + depth) < 1e-7]
        box = floor.BoundBox
        if math.dist((box.XMin, box.YMin, box.XMax, box.YMax), (x, y, x + dx, y + dy)) > 1e-5:
            raise ValueError("Unexpected native floor")
    measured = (stock.Length.Value, stock.Width.Value, stock.Height.Value, box.XMin, box.YMin,
                box.XLength, box.YLength, pocket.Length.Value)
    observed = [round(v * 100) for v in measured]
    if observed != [*dims[:7], round(depth * 100)]:
        raise ValueError("Unexpected native dimensions")
    following = body.Group[body.Group.index(pocket) + 1:]
    return round(box.ZMax, 2), {"dependents": [o.Name for o in following], "dims100": observed}


def build(job):
    dims, target = job
    if (not valid_dims(dims) or type(target) is not int or not dims[-1] <= target <= dims[2] - 100):
        raise ValueError("Invalid numeric job")
    sys.path.insert(0, "/usr/lib/freecad/lib")
    import FreeCAD as App
    import Part, Sketcher
    sys.path.insert(0, "/usr/share/freecad/Mod")
    import PartDesign  # Register native feature types only.

    depth = target / 100
    parent, output = Path("parent.FCStd"), Path("model.FCStd")
    if output.exists() or output.is_symlink():
        raise ValueError("Expected a new workspace")
    doc = None
    try:
        if target == dims[-1]:
            doc = App.newDocument("PocketPreview")
            _build(doc, dims, App, Part)
        else:
            pin = Path("parent.sha256").read_text(encoding="ascii")
            doc = App.openDocument(checked(parent, pin))
            recompute(doc)
            _, root = _inspect(doc, dims, dims[-1] / 100, Part)
            doc.Pocket.Length = depth
            recompute(doc)
        _inspect(doc, dims, depth, Part)
        doc.saveAs(str(output.resolve()))
        App.closeDocument(doc.Name)
        doc = None
        if target != dims[-1]:
            checked(parent, pin)
        saved_hash = sha256(output.read_bytes()).hexdigest()
        doc = App.openDocument(checked(output, saved_hash))
        recompute(doc)
        z, reopened = _inspect(doc, dims, depth, Part)
        if target == dims[-1]:
            root = reopened
        elif reopened != {**root, "dims100": [*root["dims100"][:7], target]}:
            raise ValueError("A non-driving dimension changed")
        body = doc.Body.Shape.copy()
        path = str(Path("model.brep").resolve())
        body.exportBrep(path)
        saved = Part.read(path)
        if (not saved.isValid() or len(saved.Solids) != 1
                or body.cut(saved).Volume > 1e-4 or saved.cut(body).Volume > 1e-4):
            raise ValueError("Export differs from native body")
        actual = {"feature": doc.Pocket.Name, "type": doc.Pocket.Type, "part_id": doc.Body.Name,
                  "pocket_depth_mm": doc.Pocket.Length.Value, "floor_z_mm": z, "native_file_sha256": saved_hash,
                  "kernel": {"FreeCAD": ".".join(App.Version()[:3]), "OCC": Part.OCC_VERSION}}
    finally:
        if doc is not None:
            App.closeDocument(doc.Name)
    checked(output, saved_hash)
    with Path("observed.json").open("x") as stream:
        json.dump({"readback": actual, "checks": root}, stream, allow_nan=False)


if __name__ == "__main__":
    if sys.argv[1:]:
        raise ValueError("No arguments accepted")
    build(json.load(sys.stdin))

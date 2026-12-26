"""Fixed system-Python worker for the pinned Debian PartDesignExample only."""

from hashlib import sha256
import json
from pathlib import Path
import sys

ROOT_SHA256 = "306020ed8e32439d9e211ee474dcdd59bb95dcfc9c43bcc68771ea9c675c7c85"


def checked(path, expected):
    if path.is_symlink() or not path.is_file() or sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError("Untrusted PartDesign document")
    return str(path.resolve())


def recompute(doc):
    outcome = "failed"
    try:
        doc.recompute()
        if any(not obj.isValid() for obj in doc.Objects):
            raise ValueError("Invalid PartDesign object")
        outcome = "ok"
    finally:
        # Private process diagnostics, never part of a CAD receipt or source hash.
        with Path("recomputes").open("a") as stream:
            print(outcome, file=stream)


def inspect_document(doc, depth, part):
    """Follow the actual profile/base links and the floor through each downstream cut."""
    features = (doc.Pad, doc.Pocket, doc.Pocket001, doc.Pocket002)
    actual = [(o.Name, o.BaseFeature.Name if o.BaseFeature else None, o.Profile[0].Name,
               o.Type, o.Length.Value, o.Reversed) for o in features]
    if (doc.Body.Tip != doc.Pocket002 or doc.Pad.TypeId != "PartDesign::Pad"
            or any(o.TypeId != "PartDesign::Pocket" for o in features[1:]) or actual != [
            ("Pad", None, "Sketch", "Length", 100, True),
            ("Pocket", "Pad", "Sketch001", "Length", depth, False),
            ("Pocket001", "Pocket", "Sketch003", "Length", 50, False),
            ("Pocket002", "Pocket001", "Sketch002", "ThroughAll", 5, True)]
            or list(doc.Pocket.Direction) != [0, 0, -1]
            or any(o.Suppressed or o.Midplane or o.ExpressionEngine for o in features)
            or not doc.Body.Shape.isValid() or len(doc.Body.Shape.Solids) != 1):
        raise ValueError("Unexpected PartDesign feature chain")
    sketches = [o.Profile[0] for o in features]
    if any(not s.FullyConstrained for s in sketches):
        raise ValueError("Expected fully constrained profiles")
    # Compare every constraint and geometric element, including placement,
    # through recompute, save and reopen. Never send a sketch to the caller.
    profiles = [[s.Name, str(s.Placement), [c.Content for c in s.Constraints],
                 [g.Content for g in s.Geometry]] for s in sketches]
    # FreeCAD rounds the near-zero Z component of the through-cut direction
    # on save. Compare directions at 1e-12 while retaining the exact dimensions.
    fixed = [[o.Name, o.Length2.Value, o.Offset.Value, o.TaperAngle.Value, o.TaperAngle2.Value,
              [round(v, 12) or 0 for v in o.Direction], o.UseCustomVector, o.AlongSketchNormal,
              o.Refine, o.AllowMultiFace, list(o.Placement.toMatrix().A)] for o in features]
    checks = {"dependents": [o.Name for o in features[2:]],
              "constraint_counts": {s.Name: s.ConstraintCount for s in sketches},
              "profiles_sha256": sha256(json.dumps(profiles).encode()).hexdigest(),
              "fixed_properties_sha256": sha256(json.dumps(fixed).encode()).hexdigest(),
              "pad_mm": doc.Pad.Length.Value, "pocket001_mm": doc.Pocket001.Length.Value,
              "pocket002_type": doc.Pocket002.Type}
    point = part.Vertex(0, 0, -depth)
    for obj in (*features[1:], doc.Body):
        floor, = [f for f in obj.Shape.Faces if f.distToShape(point)[0] < 1e-7]
        if (not isinstance(floor.Surface, part.Plane) or floor.normalAt(0, 0).z < 1 - 1e-7
                or abs(floor.BoundBox.ZMin + depth) > 1e-7 or abs(floor.BoundBox.ZMax + depth) > 1e-7):
            raise ValueError("Lost the Pocket floor")
    return checks, floor.BoundBox.ZMax


def build(depth):
    if type(depth) not in (int, float) or not 15 <= depth <= 17 or round(depth, 2) != depth:
        raise ValueError("Expected one bounded Pocket length")
    source = Path("model.FCStd" if depth == 15 else "parent.FCStd")
    checked(source, ROOT_SHA256)
    sys.path.insert(0, "/usr/lib/freecad/lib")
    import FreeCAD as App
    import Part
    sys.path.insert(0, "/usr/share/freecad/Mod")
    import Sketcher, PartDesign  # Register these two native object types.

    doc = App.openDocument(checked(source, ROOT_SHA256))
    try:
        recompute(doc)
        checks, z = inspect_document(doc, 15, Part)
        pin = ROOT_SHA256
        if depth != 15:
            doc.Pocket.Length = depth
            recompute(doc)
            if inspect_document(doc, depth, Part)[0] != checks:
                raise ValueError("A fixed profile changed")
            child = Path("model.FCStd")
            if child.exists() or child.is_symlink():
                raise ValueError("Expected a fresh output")
            doc.saveAs(str(child.resolve()))
            App.closeDocument(doc.Name)
            doc = None
            pin = sha256(child.read_bytes()).hexdigest()
            doc = App.openDocument(checked(child, pin))
            recompute(doc)
            reopened, z = inspect_document(doc, depth, Part)
            if reopened != checks:
                raise ValueError("Reopened profiles changed")
        path = str(Path("model.brep").resolve())
        body = doc.Body.Shape.copy()
        body.exportBrep(path)
        saved = Part.read(path)
        if not saved.isValid() or body.cut(saved).Volume > 1e-7 or saved.cut(body).Volume > 1e-7:
            raise ValueError("Export differs from the native solid")
        readback = {"feature": doc.Pocket.Name, "type": doc.Pocket.Type, "part_id": doc.Body.Name,
                    "pocket_depth_mm": doc.Pocket.Length.Value, "floor_z_mm": z, "native_file_sha256": pin,
                    "kernel": {"FreeCAD": ".".join(App.Version()[:3]), "OCC": Part.OCC_VERSION}}
    finally:
        if doc is not None:
            App.closeDocument(doc.Name)
    checked(source, ROOT_SHA256)
    checked(Path("model.FCStd"), pin)
    with Path("observed.json").open("x") as stream:
        json.dump({"readback": readback, "checks": checks}, stream, allow_nan=False)


if __name__ == "__main__":
    if sys.argv[1:]:
        raise ValueError("No arguments accepted")
    build(json.load(sys.stdin))

"""Headless FreeCAD authoring and independent readback inside the disposable CAD runner."""

from hashlib import sha256
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_checks import checked, recompute

sys.path.insert(0, "/usr/lib/freecad/lib")
import FreeCAD as App
import Part

# The output is a native feature tree, never a raw Part::Feature with a copied Shape.
# The same immutable contract is embedded in the Worker. Never read this
# from the project's working directory or from the submitted document.
SUPPORT = json.loads(Path(__file__).resolve().with_name("native_support.json").read_bytes())
LIMITS = SUPPORT["limits"]
PRIMITIVES = frozenset(SUPPORT["primitives"])
BOOLEANS = frozenset(SUPPORT["booleans"])
FEATURES = PRIMITIVES | BOOLEANS | frozenset(SUPPORT["edge_features"])
DOCUMENT = Path("model.FCStd")


class DraftFault(Exception):
    """Only small, typed modelling failures travel back across the runner boundary."""
    def __init__(self, kind, **where):
        self.data = {"kind": kind, **where}


def check_geometry(doc):
    try:
        recompute(doc)
    except (Part.OCCError, ValueError):
        for ordinal, obj in enumerate(doc.Objects, 1):
            if not obj.isValid():
                if obj.TypeId in BOOLEANS:
                    raise DraftFault("BooleanFailed", object=ordinal, operation=obj.TypeId) from None
                raise DraftFault("RecomputeFailed", object=ordinal) from None
        raise DraftFault("RecomputeFailed") from None


def inspect(doc, names):
    """Resolve the declared outputs again on disk, independently of Python objects."""
    if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
        raise DraftFault("InvalidOutput")
    if len(names) > LIMITS["parts"]:
        raise DraftFault("PartLimit")
    if len(set(names)) != len(names):
        raise DraftFault("DuplicateOutput")
    if len(doc.Objects) > LIMITS["document_objects"]:
        raise DraftFault("ObjectLimit")
    # Reject unsupported features before recompute, including unused objects.
    # The indices tell the model where to look without forwarding object data.
    for ordinal, obj in enumerate(doc.Objects, 1):
        if obj.TypeId not in FEATURES:
            raise DraftFault("UnsupportedFeature", object=ordinal)
        if obj.ExpressionEngine:
            raise DraftFault("ExpressionUnsupported", object=ordinal)
    check_geometry(doc)
    owned, drivers, tips, parts = set(), {}, [], []
    for number, name in enumerate(names, 1):
        tip = doc.getObject(name)
        if tip is None or tip.Name != name:
            raise DraftFault("InvalidOutput", part=number)
        if len(names) > 1 and (name == "model" or not name.isascii() or
                               not name.isidentifier() or len(name) > LIMITS["part_name_chars"]):
            raise DraftFault("InvalidPartName", part=number)
        linked = {tip.Name, *(obj.Name for obj in tip.OutListRecursive)}
        if owned.intersection(linked):
            raise DraftFault("SharedDependency", part=number)
        owned.update(linked)
        lengths = {}
        for obj in doc.Objects:
            if obj.Name not in linked:
                continue
            if obj.TypeId in PRIMITIVES:
                for prop in obj.PropertiesList:
                    if obj.getTypeIdOfProperty(prop) == "App::PropertyLength" and not obj.getEditorMode(prop):
                        lengths[f"{obj.Name}.{prop}"] = getattr(obj, prop).Value
        if not lengths:
            raise DraftFault("MissingDriver", part=number)
        operation = {"operation": tip.TypeId} if tip.TypeId in BOOLEANS else {}
        try:
            shape = tip.Shape
            if shape.isNull() or not shape.Solids:
                raise DraftFault("EmptySolid", part=number, **operation)
            if not shape.isValid() or len(shape.Solids) != 1 or shape.Volume <= 0:
                raise DraftFault("InvalidSolid", part=number, **operation)
        except Part.OCCError:
            raise DraftFault("InvalidSolid", part=number, **operation) from None
        drivers.update(lengths)
        tips.append(tip)
        parts.append({"tip": name, "driver": next(iter(lengths))})
    for ordinal, obj in enumerate(doc.Objects, 1):
        if obj.Name not in owned:
            raise DraftFault("UnusedFeature", object=ordinal)
    if len(owned) != len(doc.Objects):
        raise DraftFault("InvalidDependency")
    return tips, drivers, parts


def author():
    # Only this interpreter imports generated code. No document is accepted as input.
    sys.path.insert(0, str(Path.cwd()))
    try:
        from cad_project import model
    except SyntaxError as exc:
        if (len(sys.argv) != 3 or not exc.lineno or
                exc.filename != str(Path.cwd() / "cad_project/model.py")):
            raise
        raise DraftFault("SyntaxError", line=exc.lineno) from None
    make_model = getattr(model, "make_model", None)
    if not callable(make_model):
        raise DraftFault("InvalidEntrypoint")
    doc = App.newDocument("Model")
    try:
        try:
            output = make_model(doc)
        except (AttributeError, TypeError, ValueError, NameError, Part.OCCError) as exc:
            # Only a failure in the draft itself can invite a patch. Never
            # forward exception text, locals, paths or a FreeCAD console log.
            frame = exc.__traceback__
            while frame.tb_next is not None:
                frame = frame.tb_next
            if (len(sys.argv) != 3 or
                    frame.tb_frame.f_code.co_filename != str(Path.cwd() / "cad_project/model.py")):
                raise
            kind = next((t.__name__ for t in (AttributeError, TypeError, ValueError, NameError)
                         if isinstance(exc, t)), "KernelError")
            raise DraftFault(kind, line=frame.tb_lineno) from None
        outputs = output if isinstance(output, (list, tuple)) else [output]
        if len(outputs) > LIMITS["parts"]:
            raise DraftFault("PartLimit")
        names = []
        for number, obj in enumerate(outputs, 1):
            if not isinstance(obj, App.DocumentObject) or obj.Document != doc:
                raise DraftFault("InvalidOutput", part=number)
            names.append(obj.Name)
        inspect(doc, names)
        for obj in doc.Objects:
            obj.Visibility = obj.Name in names
        doc.saveAs(str(DOCUMENT.resolve()))
        with Path("tips.json").open("x") as stream:
            json.dump(names, stream)
    finally:
        App.closeDocument(doc.Name)


def vertical_cutters(tip):
    """Only direct, untransformed Cut chains with full cylindrical tools."""
    tools = []
    bounds = tip.Shape.BoundBox
    while tip.TypeId == "Part::Cut" and tip.Placement.isIdentity():
        tool = tip.Tool
        if (tool.TypeId == "Part::Cylinder" and tool.Angle.Value == 360
                and tool.Placement.Rotation.multVec(App.Vector(0, 0, 1)).isEqual(App.Vector(0, 0, 1), 1e-9)
                and tool.Shape.BoundBox.ZMin <= bounds.ZMin + 1e-6
                and tool.Shape.BoundBox.ZMax >= bounds.ZMax - 1e-6):
            point = tool.Placement.Base
            tools.append({"property": tool.Name + ".Radius", "xy_mm": [point.x, point.y],
                          "radius_mm": tool.Radius.Value})
        tip = tip.Base
    return tools


def readback():
    from xml.etree import ElementTree
    from zipfile import ZipFile

    names = json.loads(Path("tips.json").read_bytes())
    pin = sha256(DOCUMENT.read_bytes()).hexdigest()
    with ZipFile(checked(DOCUMENT, pin)) as archive:
        entries = archive.infolist()
        if (len(entries) > LIMITS["fcstd_entries"] or
                sum(info.file_size for info in entries) > LIMITS["fcstd_uncompressed_bytes"]):
            raise DraftFault("DocumentLimit")
        if (len(set(archive.namelist())) != len(entries)
                or any("/" in n or "\\" in n or
                       (n not in ("Document.xml", "StringHasher.Table.txt") and
                        not n.endswith((".brp", ".Map.txt"))) for n in archive.namelist())):
            raise ValueError("Unexpected native document contents")
        xml = ElementTree.fromstring(archive.read("Document.xml"))
        types = [obj.get("type") for obj in xml.findall("./Objects/Object")]
        if not types or not set(types).issubset(FEATURES):
            raise ValueError("Unsupported FreeCAD feature")
    doc = App.openDocument(checked(DOCUMENT, pin))
    try:
        tips, drivers, parts = inspect(doc, names)
        bodies = [tip.Shape.copy() for tip in tips]
        # An ordered compound preserves each part in document coordinates.
        # Never fuse the solids or infer their names from position or size.
        multi = len(tips) > 1
        body = Part.Compound(bodies) if multi else bodies[0]
        brep = Path("model.brep")
        body.exportBrep(str(brep.resolve()))
        shape = Part.read(str(brep.resolve()))
        if shape.isNull() or not shape.isValid() or len(shape.Solids) != len(tips):
            raise DraftFault("ReadbackMismatch")
        for number, (original, solid, part) in enumerate(zip(bodies, shape.Solids, parts, strict=True), 1):
            try:
                if original.cut(solid).Volume > 1e-5 or solid.cut(original).Volume > 1e-5:
                    raise DraftFault("ReadbackMismatch", part=number)
            except Part.OCCError:
                raise DraftFault("ReadbackMismatch", part=number) from None
            if multi:
                part.update(volume_mm3=solid.Volume, center_mm=list(solid.CenterOfMass))
        provenance = {"parts": parts} if multi else parts[0]
        observed = {"cutters": [] if multi else vertical_cutters(tips[0]),
                    "native": {**provenance, "sha256": pin,
                               "geometry_sha256": sha256(brep.read_bytes()).hexdigest()},
                    "parameters": dict(drivers, units="mm"), "volume_mm3": body.Volume,
                    "kernel": {"FreeCAD": ".".join(App.Version()[:3]), "FreeCAD-OCC": Part.OCC_VERSION}}
    finally:
        App.closeDocument(doc.Name)
    checked(DOCUMENT, pin)
    with Path("observed.json").open("x") as output:
        json.dump(observed, output, allow_nan=False)


if __name__ == "__main__":
    phase = sys.argv[1]
    try:
        {"author": author, "readback": readback}[phase]()
    except DraftFault as exc:
        # No traceback, paths, labels, stringified objects or kernel text.
        # File, process and policy failures deliberately bypass this channel.
        payload = json.dumps(dict(exc.data, phase=phase), separators=(",", ":"))
        os.write(int(sys.argv[2]), payload.encode("ascii"))
        raise SystemExit(65) from None

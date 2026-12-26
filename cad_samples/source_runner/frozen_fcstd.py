"""Static FCStd import in the disposable CAD runner.

Only saved shape caches cross the OCCT reader. No document restore, recompute,
Python proxy, macro, external link or archive-derived filesystem path.
"""
from io import BytesIO
import math
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_STORED, ZIP_DEFLATED

import cadquery as cq


def _geometry(archive):
    entries = archive.infolist()
    if (not 1 <= len(entries) <= 512 or len(set(archive.namelist())) != len(entries)
            or sum(entry.file_size for entry in entries) > 24 * 1024**2):
        raise ValueError("Invalid FCStd inventory")

    def read(name, limit):
        entry = archive.getinfo(name)
        if (entry.orig_filename != name or not 0 < entry.file_size <= limit
                or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED) or entry.flag_bits & 1):
            raise ValueError("Unsupported FCStd member")
        return archive.read(entry)

    xml = read("Document.xml", 2 * 1024**2).decode("utf-8-sig")
    if "\0" in xml or "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise ValueError("Unsupported document declaration")
    doc = ET.fromstring(xml)
    types = {item.attrib["name"]: item.attrib["type"] for item in doc.findall("./Objects/Object")}
    records = doc.findall("./ObjectData/Object")
    if (doc.tag != "Document" or not 1 <= len(types) == len(records) <= 512
            or {item.attrib["name"] for item in records} != set(types)
            or any(t == "App::Part" or t.startswith("App::Link") for t in types.values())):
        raise ValueError("Expected a flat document with local geometry")

    # A Boolean operand or Body feature may itself have a visible cached
    # shape. Only its final top-level owner is a part in the imported view.
    consumed = set()
    for obj in records:
        for prop in obj.findall("./Properties/Property"):
            if prop.get("name") in ("Base", "Tool", "Shapes", "Group", "Tip", "BaseFeature", "Profile"):
                consumed.update(link.get("value") for link in prop.iter("Link"))
    outputs = []
    for obj in records:
        name = obj.attrib["name"]
        if name in consumed:
            continue
        props = obj.find("Properties")
        if props is None:
            raise ValueError("Missing object properties")
        visible = props.find("./Property[@name='Visibility']/Bool")
        if visible is not None and visible.get("value") == "false":
            continue
        cache = props.find("./Property[@name='Shape']/Part")
        if cache is None or not cache.get("file"):
            if types[name].startswith(("Part::", "PartDesign::Body")):
                raise ValueError("Recompute and save the final solid first")
            continue
        if (not types[name].startswith(("Part::", "PartDesign::"))
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", name)
                or not re.fullmatch(r"[A-Za-z0-9_.-]{1,180}\.brp", cache.get("file"))):
            raise ValueError("Unsupported saved shape")
        label = props.find("./Property[@name='Label']/String")
        title = label.get("value", "") if label is not None else ""
        outputs.append((name, title if title.isprintable() and 0 < len(title) <= 100 else name,
                        cache.attrib["file"]))
    if not 1 <= len(outputs) <= 8 or len({entry[2] for entry in outputs}) != len(outputs):
        raise ValueError("Expected one to eight distinct visible final shapes")
    solids, labels = [], {}
    for name, title, path in outputs:
        shape = cq.Shape.importBrep(BytesIO(read(path, 4 * 1024**2)))
        if not shape.isValid() or len(shape.Solids()) != 1:
            raise ValueError("Expected one solid per saved part")
        solid, = shape.Solids()
        if not math.isfinite(solid.Volume()) or solid.Volume() <= 0:
            raise ValueError("Invalid saved solid")
        labels[name] = title
        solids.append(solid)
    # Failure to prove editability never turns into a document restore.
    try:
        boxes = _boxes(archive, doc, labels, solids)
    except (KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError):
        boxes = None
    return labels, solids, boxes


def saved_parts(data, brep):
    with ZipFile(BytesIO(data)) as archive:
        labels, solids, boxes = _geometry(archive)
    shape = solids[0] if len(solids) == 1 else cq.Compound.makeCompound(solids)
    shape.exportBrep(str(brep))
    saved = cq.Shape.importBrep(str(brep))
    if not saved.isValid():
        raise ValueError("Invalid baseline")
    for before, after in zip(solids, saved.Solids(), strict=True):
        if (abs(before.Volume() - after.Volume()) > 1e-4 or
                math.dist(before.Center().toTuple(), after.Center().toTuple()) > 1e-5):
            raise ValueError("Saved part identity changed")
    return labels, saved, boxes


_LENGTHS = ("Length", "Width", "Height")
_PROPERTIES = {
    **dict.fromkeys(_LENGTHS, "App::PropertyLength"),
    "Placement": "App::PropertyPlacement", "AttachmentOffset": "App::PropertyPlacement",
    "AttacherEngine": "App::PropertyEnumeration", "AttacherType": "App::PropertyString",
    "MapMode": "App::PropertyEnumeration", "MapPathParameter": "App::PropertyFloat",
    "MapReversed": "App::PropertyBool", "AttachmentSupport": "App::PropertyLinkSubList",
    "Label": "App::PropertyString", "Label2": "App::PropertyString",
    "Shape": "Part::PropertyPartShape", "Visibility": "App::PropertyBool",
    "ShapeMaterial": "Materials::PropertyMaterial", "ExpressionEngine": "App::PropertyExpressionEngine",
}


def _boxes(archive, doc, labels, solids):
    """Prove the *entire* visible model is independent axis-aligned native boxes.

    No fallback to interpreting an arbitrary solid's bounding box as a feature.
    GUI state, thumbnail and document metadata are never copied into the job.
    """
    members = set(archive.namelist())
    if (members - {"Document.xml", "GuiDocument.xml", "thumbnails/Thumbnail.png"}
            != {name + ".Shape.brp" for name in labels}
            or [node.tag for node in doc] != ["StringHasher", "Properties", "Objects", "ObjectData"]
            or any(x.tag in ("Expression", "Link", "LinkSub", "XLink", "Proxy")
                   or any(key in x.get("type", "") for key in ("Python", "Proxy", "External", "XLink"))
                   for x in doc.iter())):
        return None
    if "GuiDocument.xml" in members:
        # View data is never restored. Custom providers are outside this profile.
        gui = archive.read("GuiDocument.xml") if archive.getinfo("GuiDocument.xml").file_size <= 512 * 1024 else b""
        if not gui or any(token in gui.lower() for token in
                          (b"proxy", b"python", b"macro", b"xlink", b"<!entity", b"<!doctype", b"\x00")):
            return None
    if any(x.tag not in ("Property", "_Property") or x.get("type") not in (
            "App::PropertyString", "App::PropertyMap", "App::PropertyUUID", "App::PropertyBool",
            "App::PropertyEnumeration") and not (x.tag == "_Property" and x.get("name") == "Tip"
                                                   and x.get("type") == "App::PropertyLink" and not len(x))
           for x in doc.find("Properties")):
        return None
    objects = doc.find("Objects")
    records = doc.find("ObjectData")
    types = objects.findall("Object")
    deps = objects.findall("ObjectDeps")
    if (len(types) != len(labels) or len(records) != len(labels)
            or len(deps) != len(labels) or len(objects) != len(types) + len(deps)
            or {x.get("Name") for x in deps if not len(x) and x.get("Count") == "0"} != set(labels)
            or {x.get("name") for x in types if x.get("type") == "Part::Box" and not len(x)
                and set(x.attrib) <= {"name", "type", "id"}} != set(labels)):
        return None
    result = {}
    for obj, (name, label), solid in zip(records, labels.items(), solids, strict=True):
        if (obj.tag != "Object" or obj.attrib != {"name": name, "Extensions": "True"}
                or [x.tag for x in obj] != ["Extensions", "Properties"]
                or len(obj[0]) != 1 or obj[0][0].tag != "Extension" or len(obj[0][0])
                or obj[0][0].attrib != {"type": "Part::AttachExtension", "name": "AttachExtension"}):
            return None
        props = {p.attrib["name"]: p for p in obj[1]}
        if (len(props) != len(obj[1]) or {k: p.get("type") for k, p in props.items()} != _PROPERTIES
                or any(p.tag != "Property" or not set(p.attrib) <= {"name", "type", "status"}
                       for p in props.values())
                or props["Label"].find("String").get("value") != label
                or props["Shape"].find("Part").get("file") != name + ".Shape.brp"
                or props["MapMode"].find("Integer").get("value") != "0"):
            return None
        for key, tag in (("AttachmentSupport", "LinkSubList"), ("ExpressionEngine", "ExpressionEngine")):
            node = props[key]
            if len(node) != 1 or node[0].tag != tag or len(node[0]) or node[0].get("count") != "0":
                return None
        placement = props["Placement"].find("PropertyPlacement").attrib
        xyz = [float(placement["P" + axis]) for axis in "xyz"]
        lengths = [float(props[key].find("Float").attrib["value"]) for key in _LENGTHS]
        if (any(not 0.1 <= n <= 1000 for n in lengths) or any(not abs(n) <= 10000 for n in xyz)
                or [float(placement["Q" + i]) for i in "0123"] != [0, 0, 0, 1]):
            return None
        # A stale saved shape, split faces or a substituted cache is read-only.
        corners = {(x, y, z) for x in (0, 1) for y in (0, 1) for z in (0, 1)}
        if (len(solid.Faces()) != 6 or any(f.geomType() != "PLANE" for f in solid.Faces())
                or len(solid.Edges()) != 12 or any(e.geomType() != "LINE" for e in solid.Edges())
                or len(solid.Vertices()) != 8
                or not math.isclose(solid.Volume(), math.prod(lengths), rel_tol=1e-8)):
            return None
        for v in solid.Vertices():
            point = v.toTuple()
            corner = tuple(round((p - a) / b) for p, a, b in zip(point, xyz, lengths))
            if (corner not in corners or any(abs(p - (a + b * i)) > 1e-6
                                             for p, a, b, i in zip(point, xyz, lengths, corner))):
                return None
            corners.remove(corner)
        result[name] = dict(zip(_LENGTHS, lengths), xyz_mm=xyz)
    return result


def recompute_copy(root, edit, labels, boxes, brep):
    import json
    import subprocess
    from pathlib import Path

    part, field, value = edit["part"], edit["field"], edit["value_mm"]
    if (not boxes or part not in boxes or field not in _LENGTHS or type(value) not in (int, float)
            or not 0.1 <= value <= 1000 or boxes[part][field] != edit["expected_mm"]
            or value == boxes[part][field]):
        raise ValueError("Unbound box parameter")
    subprocess.run(["/usr/bin/python3", "-I", "-B", str(Path(__file__).with_name("box_copy.py"))],
                   cwd=root, env={"HOME": str(root), "TMPDIR": str(root), "LANG": "C.UTF-8",
                                  "PATH": "/usr/bin:/bin", "OMP_NUM_THREADS": "1"},
                   input=json.dumps(dict(boxes=boxes, labels=labels, edit=edit)).encode(),
                   stdout=subprocess.DEVNULL, timeout=20, check=True)
    data = (root / "model.FCStd").read_bytes()
    names, shape, observed = saved_parts(data, brep)
    boxes[part][field] = value
    if names != labels or list(names) != list(labels) or observed != boxes:
        raise ValueError("Native copy changed unrelated properties")
    return data, shape

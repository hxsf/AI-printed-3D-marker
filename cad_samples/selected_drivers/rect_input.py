"""Read a narrow, data-only subset of the FreeCAD 1.0 headless save format.

No extraction, FreeCAD calls, BREP decoding or document-driven class loading.
Only eight integer lengths and an opaque chain fingerprint leave this parser.
"""

from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import re
import stat
import struct
from xml.etree.ElementTree import TreeBuilder
from xml.parsers import expat
import zipfile
import zlib

from ..freecad_pcb.archive import fingerprint
from .rect_values import valid_dims


class UnsupportedFCStd(ValueError):
    def __init__(self):
        super().__init__("unsupported_fcstd")


def _require(condition):
    if not condition:
        raise UnsupportedFCStd()


def _deny(*args):
    raise UnsupportedFCStd()


def _document(data):
    # Check the directory before ZipFile builds its inventory. No ZIP64, split
    # archives, prefixes, hidden records, Unicode path extras or data descriptors.
    end = data.rfind(b"PK\x05\x06")
    _require(end >= 0)
    disk, cd_disk, entries, total, size, start, comment = struct.unpack_from("<4H2IH", data, end + 4)
    _require(disk == cd_disk == 0 and 0 < entries == total <= 32 and start + size == end
             and end + 22 + comment == len(data) and data[end+22:] in (b"", b"FreeCAD Document"))
    with zipfile.ZipFile(BytesIO(data)) as archive:
        items = archive.infolist()
        _require(len(items) == total and archive.start_dir == start
                 and sum(item.file_size for item in items) <= 1024**2)
        names = set()
        offset = 0
        document = None
        for item in sorted(items, key=lambda entry: entry.header_offset):
            name = item.filename
            _require(name == item.orig_filename and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.]{0,159}", name)
                     and name.lower() not in names and not item.comment and not item.extra
                     and item.volume == 0 and item.flag_bits == 0 and item.header_offset == offset
                     and (item.external_attr & 0xffff) in (0, 0x20)
                     and stat.S_IFMT(item.external_attr >> 16) in (0, stat.S_IFREG)
                     and item.compress_type in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)
                     and item.file_size <= 128 * item.compress_size)
            names.add(name.lower())
            sig, _, flags, method, _, _, crc, packed, length, n, extra = struct.unpack_from("<4s5H3I2H", data, offset)
            offset += 30
            _require(sig == b"PK\x03\x04" and flags == 0 and extra == 0 and method == item.compress_type
                     and (crc, packed, length) == (item.CRC, item.compress_size, item.file_size)
                     and data[offset:offset+n] == name.encode("ascii")
                     and (method != zipfile.ZIP_STORED or packed == length)
                     and offset + n + packed <= start)
            offset += n
            if name == "Document.xml":
                _require(0 < length <= 256 * 1024)
                document = (offset, packed, method, length, crc)
            offset += packed
        _require(offset == start and document is not None)
        pos, packed, method, length, crc = document
        return _xml(data[pos:pos+packed], method, length, crc), set(archive.namelist())


def _xml(payload, method, size, crc):
    # Feed only bounded UTF-8 chunks into Expat. Reject external and internal
    # declarations before expansion. Built-in XML escaping in unit names is OK.
    parser = expat.ParserCreate(encoding="utf-8", namespace_separator=" ")
    tree = TreeBuilder()
    count = depth = 0

    def start(name, attrs):
        nonlocal count, depth
        count += 1
        depth += 1
        _require(count <= 1500 and depth <= 15 and len(name) <= 64 and len(attrs) <= 16
                 and all(len(k) <= 64 and len(v) <= 512 for k, v in attrs.items()))
        tree.start(name, attrs)

    def end(name):
        nonlocal depth
        depth -= 1
        tree.end(name)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = lambda text: _require(not text.strip())
    parser.XmlDeclHandler = lambda v, enc, alone: _require(v == "1.0" and (enc or "utf-8").lower() == "utf-8")
    parser.StartDoctypeDeclHandler = parser.EntityDeclHandler = parser.ExternalEntityRefHandler = _deny
    parser.ProcessingInstructionHandler = parser.StartNamespaceDeclHandler = parser.StartCdataSectionHandler = _deny
    parser.CommentHandler = lambda text: _require(len(text) <= 512)
    inflater = zlib.decompressobj(-15) if method == zipfile.ZIP_DEFLATED else None
    actual = checksum = 0
    for i in range(0, len(payload), 2048):
        block = payload[i:i+2048]
        if inflater:
            block = inflater.decompress(block, size - actual + 1)
        actual += len(block)
        _require(actual <= size and b"\0" not in block)
        checksum = zlib.crc32(block, checksum)
        parser.Parse(block, False)
    _require(actual == size and checksum == crc and (not inflater or
             (inflater.eof and not inflater.unused_data and not inflater.unconsumed_tail)))
    parser.Parse(b"", True)
    return tree.close()


def _node(element, tag, attrs, children=0):
    _require(element.tag == tag and element.attrib == attrs and len(element) == children)
    return element


def _number(value):
    _require(re.fullmatch(r"-?[0-9]{1,3}(?:\.[0-9]{1,16})?", value))
    return Decimal(value)


def _units(value):
    return _hundredths(_number(value))


def _hundredths(number, start=None):
    hundredths = round(number * 100)
    # Accept only exact hundredths or their exact FreeCAD serialization. A
    # far corner can be serialized after adding the two IEEE doubles x + dx
    # (or y + dy). Reproduce that calculation, without a rounding tolerance.
    if number * 100 != hundredths and number != Decimal(format(hundredths / 100, ".16f")):
        _require(start is not None and number == Decimal(format(start / 100 + (hundredths - start) / 100, ".16f")))
    return hundredths


class _Properties:
    """Consume every property once, with its exact serialized type and form."""

    def __init__(self, element):
        self.rest = {}
        transient = 0
        for child in element:
            name = child.attrib["name"]
            _require(child.tag in ("Property", "_Property") and name not in self.rest
                     and set(child.attrib) <= {"name", "type", "status"}
                     and re.fullmatch("[0-9]{1,9}", child.get("status", "0")))
            transient += child.tag == "_Property"
            self.rest[name] = child
        _node(element, "Properties", {"Count": str(len(element) - transient), "TransientCount": str(transient)},
              len(element))

    def take(self, name, kind, n=1):
        prop = self.rest.pop(name)
        if "::" not in kind:
            kind = "App::Property" + kind
        _require(prop.tag == ("Property" if n else "_Property") and prop.attrib["type"] == kind and len(prop) == n)
        return prop

    def scalar(self, name, kind, expected=None, tag=None):
        elem = self.take(name, kind)[0]
        value = elem.attrib["value"]
        _node(elem, tag or kind, {"value": value})
        _require(expected is None or value == expected)
        return value

    def length(self, name):
        return _units(self.scalar(name, "Length", tag="Float"))

    def empty(self, name, kind, tag=None):
        _node(self.take(name, kind)[0], tag or kind, {"count": "0"})

    def enumeration(self, name, count):
        integer, values = self.take(name, "Enumeration", 2)
        _node(integer, "Integer", {"value": "0", "CustomEnum": "true"})
        for item in _node(values, "CustomEnumList", {"count": str(count)}, count):
            _node(item, "Enum", {"value": item.attrib["value"]})

    def links(self, name, targets):
        group = _node(self.take(name, "LinkList")[0], "LinkList", {"count": str(len(targets))}, len(targets))
        for child, target in zip(group, targets, strict=True):
            _node(child, "Link", {"value": target})

    def shape(self, obj, name, members, mapped=False, sketch=False):
        parts = self.take(name, "Part::PropertyPartShape", 3 if mapped else 2)
        prefix = obj + "." + name
        members.add(prefix + ".brp")
        if mapped:
            attrs = {"ElementMap": "0.4"} if sketch else {"HasherIndex": "0", "ElementMap": "1.4"}
            _node(parts[0], "Part", {**attrs, "file": prefix + ".brp"})
            _node(parts[1], "ElementMap", {"new": "1", "count": "1"}, 1)
            _node(parts[1][0], "Element", {"key": "Dummy", "value": "Dummy"})
            _node(parts[2], "ElementMap2", {"file": prefix + ".Map.txt"})
            members.add(prefix + ".Map.txt")
        else:
            _node(parts[0], "Part", {"ElementMap": "0.4", "file": prefix + ".brp"})
            _node(parts[1], "ElementMap", {})


def _metadata(element):
    p = _Properties(element)
    for name in ("FileName", "TransientDir"):
        p.take(name, "String", 0)
    p.take("Tip", "Link", 0)
    for name in ("Comment", "Company", "CreatedBy", "CreationDate", "Id", "Label", "LastModifiedBy",
                 "LastModifiedDate", "License"):
        p.scalar(name, "String")
    p.scalar("TipName", "String", "")
    p.scalar("LicenseURL", "String", "https://en.wikipedia.org/wiki/All_rights_reserved")
    p.empty("Material", "Map")
    p.empty("Meta", "Map")
    p.scalar("ShowHidden", "Bool", "false")
    p.scalar("UseHasher", "Bool", "true")
    p.scalar("Uid", "UUID", tag="Uuid")
    p.enumeration("UnitSystem", 10)
    _require(not p.rest)


def _object(data, name, *extensions):
    obj = data.pop(name)
    attrs = {"name": name}
    if extensions:
        attrs["Extensions"] = "True"
        _node(obj[0], "Extensions", {"Count": str(len(extensions))}, len(extensions))
        for ext, kind in zip(obj[0], extensions, strict=True):
            _node(ext, "Extension", {"type": kind, "name": kind.split("::")[1]})
    _node(obj, "Object", attrs, 2 if extensions else 1)
    props = _Properties(obj[-1])
    props.empty("ExpressionEngine", "ExpressionEngine")
    props.scalar("Label", "String")
    props.scalar("Label2", "String")
    _require(props.scalar("Visibility", "Bool") in ("true", "false"))
    return props


_IDENTITY = (0, 0, 0, 1, 0, 0, 0, 1)
_CYCLIC = (.5, .5, .5, .5, 2.0943951023931953, 1, 1, 1)
_ORIGIN = {
    "X_Axis": _IDENTITY, "Y_Axis": _CYCLIC,
    "Z_Axis": (.5, -.5, .5, .5, 2.0943951023931953, 1, -1, 1),
    "XY_Plane": _IDENTITY, "XZ_Plane": (2**-.5, 0, 0, 2**-.5, 1.5707963267948966, 1, 0, 0),
    "YZ_Plane": _CYCLIC,
}


def _placement(p, z=0, orientation=_IDENTITY, name="Placement"):
    el = p.take(name, "Placement")[0]
    keys = ("Px", "Py", "Pz", "Q0", "Q1", "Q2", "Q3", "A", "Ox", "Oy", "Oz")
    _node(el, "PropertyPlacement", {k: el.attrib[k] for k in keys})
    _require([_units(el.attrib[k]) for k in keys[:3]] == [0, 0, z])
    for k, expected in zip(keys[3:], orientation, strict=True):
        actual = _number(el.attrib[k])
        _require(actual == expected if orientation == _IDENTITY else abs(float(actual) - expected) < 1e-14)


def _attachment(p, engine):
    p.enumeration("AttacherEngine", 4)
    p.scalar("AttacherType", "String", "Attacher::AttachEngine" + engine)
    _placement(p, name="AttachmentOffset")
    p.empty("AttachmentSupport", "LinkSubList")
    p.scalar("MapMode", "Enumeration", "0", "Integer")
    _require(_number(p.scalar("MapPathParameter", "Float")) == 0)
    p.scalar("MapReversed", "Bool", "false")


def _segments(p, external):
    n = 2 if external else 4
    name = "ExternalGeo" if external else "Geometry"
    items = p.take(name, "Part::PropertyGeometryList")[0]
    result, ids = [], set()
    for i, geo in enumerate(_node(items, "GeometryList", {"count": str(n)}, n), 1):
        gid = geo.attrib["id"]
        _require(gid not in ids and (gid == str(-i) if external else re.fullmatch("[1-9][0-9]{0,8}", gid)))
        ids.add(gid)
        _node(geo, "Geometry", {"type": "Part::GeomLineSegment", "id": gid, "migrated": "1"}, 3)
        ext, line, construction = geo
        _node(ext, "GeoExtensions", {"count": "2" if external else "1"}, 2 if external else 1)
        _node(ext[0], "GeoExtension", {"type": "Sketcher::SketchGeometryExtension", "id": gid,
              "internalGeometryType": "0", "geometryModeFlags": format(2 if external else 0, "032b"),
              "geometryLayer": "0"})
        if external:
            _node(ext[1], "GeoExtension", {"type": "Sketcher::ExternalGeometryExtension", "Ref": "", "Flags": "0"})
        _node(construction, "Construction", {"value": "1" if external else "0"})
        keys = ("StartX", "StartY", "StartZ", "EndX", "EndY", "EndZ")
        _node(line, "LineSegment", {k: line.attrib[k] for k in keys})
        a, b, z, c, d, end_z = [_number(line.attrib[k]) for k in keys]
        _require(z == end_z == 0 and ((a == c) != (b == d)))
        result.append(((a, b), (c, d)))
    return result


def _rectangle(p):
    _require(_segments(p, True) == [((0, 0), (1, 0)), ((0, 0), (0, 1))])
    edges = _segments(p, False)
    points = [a for a, b in edges]
    _require([b for a, b in edges] == points[1:] + points[:1] and len(set(points)) == 4)
    xs, ys = zip(*points)
    _require(len(set(xs)) == len(set(ys)) == 2)
    x, y = _hundredths(min(xs)), _hundredths(min(ys))
    return [x, y, _hundredths(max(xs), x) - x, _hundredths(max(ys), y) - y]


def _objects(objects, records):
    _node(objects, "Objects", {"Count": "11", "Dependencies": "1"}, 22)
    _node(records, "ObjectData", {"Count": "11"}, 11)
    types, ids = {}, set()
    for item in objects[11:]:
        kind, name, number = (item.attrib[k] for k in ("type", "name", "id"))
        _node(item, "Object", {"name": name, "type": kind, "id": number})
        _require(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", name) and name not in types
                 and re.fullmatch("[1-9][0-9]{0,9}", number) and number not in ids)
        types[name] = kind
        ids.add(number)
    data = {item.attrib["name"]: item for item in records}
    _require(types.keys() == data.keys() and len({name.lower() for name in types}) == 11)

    def unique(kind):
        name, = (k for k, v in types.items() if v == kind)
        return name

    body = unique("PartDesign::Body")
    origin = unique("App::Origin")
    stock = unique("PartDesign::AdditiveBox")
    sketch = unique("Sketcher::SketchObject")
    pocket = unique("PartDesign::Pocket")
    p = _object(data, origin, "App::GeoFeatureGroupExtension")
    p.take("Group", "LinkList", 0)
    p.take("_GroupTouched", "Bool", 0)
    roles = {}
    for name, kind in types.items():
        if name in (origin, body, stock, sketch, pocket):
            continue
        datum = _object(data, name)
        role = datum.scalar("Role", "String")
        _require(role in _ORIGIN and role not in roles
                 and kind == ("App::Line" if role.endswith("_Axis") else "App::Plane"))
        roles[role] = name
        _placement(datum, orientation=_ORIGIN[role])
        _require(not datum.rest)
    datums = [roles[role] for role in _ORIGIN]
    p.links("OriginFeatures", datums)
    _require(not p.rest)

    deps = {body: [pocket, origin, stock, sketch, pocket], origin: datums, stock: [body], sketch: [],
            pocket: [sketch, stock, body], **{name: [] for name in datums}}
    for group in objects[:11]:
        name = group.attrib["Name"]
        links = deps.pop(name)
        _node(group, "ObjectDeps", {"Name": name, "Count": str(len(links))}, len(links))
        for link, target in zip(group, links, strict=True):
            _node(link, "Dep", {"Name": target})
    return data, origin, [body, stock, sketch, pocket]


def _parameters(doc, members):
    _node(doc, "Document", {"SchemaVersion": "4", "ProgramVersion": "1.0R", "FileVersion": "1",
                             "StringHasher": "1"}, 5)
    _node(doc[0], "StringHasher", {"saveall": "0", "threshold": "0", "count": "0", "new": "1"})
    _node(doc[1], "StringHasher2", {"file": "StringHasher.Table.txt"})
    _metadata(doc[2])
    data, origin, chain = _objects(doc[3], doc[4])
    body, stock, sketch, pocket = chain
    expected = {"Document.xml", "StringHasher.Table.txt"}
    b = _object(data, body, "App::OriginGroupExtension")
    s = _object(data, stock, "App::SuppressibleExtension", "Part::AttachExtension")
    g = _object(data, sketch, "Part::AttachExtension")
    p = _object(data, pocket, "App::SuppressibleExtension")
    for props, name in zip((b, s, g, p), chain, strict=True):
        props.shape(name, "Shape", expected, mapped=name != stock, sketch=name == sketch)
        material = props.take("ShapeMaterial", "Materials::PropertyMaterial")[0]
        _node(material, "PropertyMaterial", {"uuid": material.attrib["uuid"]})
    for props, name in ((s, stock), (p, pocket)):
        props.take("_Body", "LinkHidden", 0)
        props.shape(name, "AddSubShape", expected, mapped=name == pocket)
        props.shape(name, "SuppressedShape", expected)
        props.scalar("Refine", "Bool", "true")
        props.scalar("Suppressed", "Bool", "false")
    g.shape(sketch, "InternalShape", expected)
    _require(members == expected and not data)

    b.take("_GroupTouched", "Bool", 0)
    b.scalar("AllowCompound", "Bool", "false")
    b.scalar("BaseFeature", "Link", "")
    b.scalar("Origin", "Link", origin)
    b.links("Group", [stock, sketch, pocket])
    b.scalar("Tip", "Link", pocket)
    _placement(b)
    length, width, thickness = (s.length(name) for name in ("Length", "Width", "Height"))
    _attachment(s, "3D")
    s.scalar("BaseFeature", "Link", "")
    _placement(s, -thickness)

    _attachment(g, "Plane")
    _placement(g)
    _require(_number(g.scalar("ArcFitTolerance", "Precision", tag="Float")) == Decimal("0.000001"))
    g.empty("Constraints", "Sketcher::PropertyConstraintList", "ConstraintList")
    g.empty("Exports", "LinkListHidden", "LinkList")
    g.empty("ExternalGeometry", "LinkSubList")
    g.scalar("FullyConstrained", "Bool", "false")
    g.scalar("MakeInternals", "Bool", "false")
    rect = _rectangle(g)

    _placement(p, -thickness)
    p.scalar("BaseFeature", "Link", stock)
    for name in ("Profile", "ReferenceAxis", "UpToFace"):
        _node(p.take(name, "LinkSub")[0], "LinkSub", {"value": sketch if name == "Profile" else "", "count": "0"})
    p.empty("UpToShape", "LinkSubList")
    p.scalar("Type", "Enumeration", "0", "Integer")
    for name in ("Reversed", "Midplane", "UseCustomVector"):
        p.scalar(name, "Bool", "false")
    p.scalar("AlongSketchNormal", "Bool", "true")
    p.scalar("AllowMultiFace", "Bool", "true")
    direction = p.take("Direction", "Vector")[0]
    keys = ("valueX", "valueY", "valueZ")
    _node(direction, "PropertyVector", {k: direction.attrib[k] for k in keys})
    _require([_number(direction.attrib[k]) for k in keys] == [0, 0, -1])
    for name in ("TaperAngle", "TaperAngle2"):
        _require(_number(p.scalar(name, "Angle", tag="Float")) == 0)
    _require(p.length("Offset") == 0 and p.length("Length2") == 500)
    dims = [length, width, thickness, *rect, p.length("Length")]
    _require(valid_dims(dims) and not any(obj.rest for obj in (b, s, g, p)))
    return fingerprint(chain), dims


def parse(data, input_sha256):
    try:
        _require(type(data) is bytes and 0 < len(data) <= 32768 and type(input_sha256) is str
                 and sha256(data).hexdigest() == input_sha256)
        chain, dims = _parameters(*_document(data))
        return {"kind": "rect-pocket-v1", "input_sha256": input_sha256, "chain_sha256": chain, "dims100": dims}
    except (ValueError, KeyError, IndexError, struct.error, zipfile.BadZipFile,
            zlib.error, expat.ExpatError, NotImplementedError, OverflowError):
        # Keep archive details and object names out of host errors.
        raise UnsupportedFCStd() from None

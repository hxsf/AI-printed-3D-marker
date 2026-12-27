"""Small glTF 2.0/STL exporter preserving the CAD face/edge lookup.

Coordinates in CAD and STL are millimetres, Z up. glTF uses metres, Y up:
    (x, y, z)_CAD -> (x, z, -y)_glTF / 1000
No triangulation index is used as a cross-version geometry identifier.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import struct

from OCP.BRepMesh import BRepMesh_IncrementalMesh


def _xyz(vector):
    return (vector.x, vector.y, vector.z)


def _normal(a, b, c):
    u = tuple(b[i] - a[i] for i in range(3))
    v = tuple(c[i] - a[i] for i in range(3))
    n = (u[1] * v[2] - u[2] * v[1],
         u[2] * v[0] - u[0] * v[2],
         u[0] * v[1] - u[1] * v[0])
    length = math.sqrt(sum(x * x for x in n))
    if length <= 1e-15:
        raise ValueError("CAD tessellation contains a degenerate triangle")
    return tuple(x / length for x in n)


def _gltf(point, scale=0.001):
    return (point[0] * scale, point[2] * scale, -point[1] * scale)


def export_meshes(shape, output_dir: Path, identity: dict,
                  tolerance: float = 0.05,
                  angular_tolerance: float = 0.12, *, part_ids: dict | None = None,
                  check_mesh=None) -> dict:
    """Export one face per GLB node and the same triangles as an mm STL.

    The default GLB scene shows the solid; the second scene also shows sampled
    CAD edges. All node references require the complete supplied identity.
    Tolerances are CAD tessellation settings, not a geometric equivalence test.
    """
    if not (math.isfinite(tolerance) and tolerance > 0
            and math.isfinite(angular_tolerance) and angular_tolerance > 0):
        raise ValueError("Mesh tolerances must be finite and positive")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    # Work on a copy so re-meshing never changes the source BREP or its digest.
    # CadQuery's default Shape.mesh uses relative deflection; our public linear
    # tolerance is explicitly absolute mm, so mesh once with relative=False.
    shape = shape.copy(mesh=False)
    mesher = BRepMesh_IncrementalMesh(shape.wrapped, tolerance, False,
                                    angular_tolerance, False)
    if not mesher.IsDone():
        raise ValueError("CAD tessellation failed")
    binary = bytearray()
    doc = {
        "asset": {"version": "2.0", "generator": "cad_samples.mesh",
                  "extras": {"cad_units": "mm", "cad_up_axis": "Z",
                             "gltf_units": "m", "gltf_up_axis": "Y",
                             "cad_to_gltf": "(x, y, z) -> (x, z, -y) / 1000",
                             "identity": identity}},
        "scene": 0, "scenes": [], "nodes": [], "meshes": [],
        "accessors": [], "bufferViews": [], "buffers": [],
        "materials": [
            {"name": "CAD solid", "pbrMetallicRoughness": {
                "baseColorFactor": [0.24, 0.55, 0.76, 1],
                "metallicFactor": 0, "roughnessFactor": 0.6}},
            {"name": "CAD edges", "pbrMetallicRoughness": {
                "baseColorFactor": [0.04, 0.06, 0.09, 1],
                "metallicFactor": 0, "roughnessFactor": 1}},
        ],
    }
    mappings = {"faces": {}, "edges": {}}
    stl_triangles = []

    def accessor(vectors, include_bounds=False):
        values = [tuple(v) for v in vectors]
        while len(binary) % 4:
            binary.append(0)
        offset = len(binary)
        for vector in values:
            binary.extend(struct.pack("<3f", *vector))
        view = len(doc["bufferViews"])
        doc["bufferViews"].append({"buffer": 0, "byteOffset": offset,
                                   "byteLength": len(values) * 12,
                                   "target": 34962})
        entry = {"bufferView": view, "componentType": 5126,
                 "count": len(values), "type": "VEC3"}
        if include_bounds:
            # Bounds describe the stored float32 values, including rounding.
            stored = [struct.unpack("<3f", struct.pack("<3f", *v)) for v in values]
            entry["min"] = [min(v[i] for v in stored) for i in range(3)]
            entry["max"] = [max(v[i] for v in stored) for i in range(3)]
        index = len(doc["accessors"])
        doc["accessors"].append(entry)
        return index

    def add_node(name, kind, positions, normals=None):
        reference = {**identity, "kind": kind, "element_id": name}
        if part_ids is not None:
            reference["part_id"] = part_ids[name]
        primitive = {"attributes": {"POSITION": accessor(positions, True)},
                     "mode": 4 if kind == "face" else 1,
                     "material": 0 if kind == "face" else 1,
                     "extras": {"cad_reference": reference}}
        if normals is not None:
            primitive["attributes"]["NORMAL"] = accessor(normals)
        mesh_index = len(doc["meshes"])
        doc["meshes"].append({"name": name, "primitives": [primitive]})
        node_index = len(doc["nodes"])
        doc["nodes"].append({"name": name, "mesh": mesh_index,
                              "extras": {"cad_reference": reference}})
        return node_index

    # CadQuery's tessellate applies each TopLoc and reverses triangle winding
    # for TopAbs_REVERSED faces, producing outward-facing solid triangles.
    for ordinal, face in enumerate(shape.Faces(), 1):
        element_id = f"face-{ordinal:04d}"
        vertices, triangles = face.tessellate(tolerance, angular_tolerance)
        if not triangles:
            raise ValueError(f"No triangles for {element_id}")
        positions, normals = [], []
        start = len(stl_triangles)
        for triangle in triangles:
            abc = [_xyz(vertices[i]) for i in triangle]
            normal = _normal(*abc)
            positions.extend(_gltf(v) for v in abc)
            normals.extend([_gltf(normal, 1.0)] * 3)
            stl_triangles.append((normal, abc))
        node = add_node(element_id, "face", positions, normals)
        mappings["faces"][element_id] = {
            "glb_node": node, "triangle_count": len(triangles),
            "stl_triangle_start": start,
        }

    face_nodes = list(range(len(doc["nodes"])))
    for ordinal, edge in enumerate(shape.Edges(), 1):
        element_id = f"edge-{ordinal:04d}"
        if edge.geomType() == "LINE":
            count = 2
        elif edge.geomType() == "CIRCLE":
            angle = min(angular_tolerance, 2 * math.acos(max(-1, 1 - tolerance / edge.radius())))
            count = max(8, math.ceil(2 * math.pi / angle))
        else:
            count = max(2, math.ceil(edge.Length() / tolerance) + 1)
        points, _ = edge.sample(count)
        if edge.IsClosed():
            points.append(points[0])
        positions = []
        for a, b in zip(points, points[1:]):
            positions.extend((_gltf(_xyz(a)), _gltf(_xyz(b))))
        if not positions:
            raise ValueError(f"No sampled segments for {element_id}")
        node = add_node(element_id, "edge", positions)
        mappings["edges"][element_id] = {
            "glb_node": node, "segment_count": len(positions) // 2,
        }

    doc["scenes"] = [{"name": "Solid", "nodes": face_nodes},
                     {"name": "Solid with CAD edges", "nodes": list(range(len(doc["nodes"])))}]
    doc["buffers"] = [{"byteLength": len(binary)}]
    encoded_json = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    encoded_json += b" " * (-len(encoded_json) % 4)
    binary.extend(b"\0" * (-len(binary) % 4))
    glb_size = 12 + 8 + len(encoded_json) + 8 + len(binary)
    if check_mesh is not None:
        # Both lengths are exact before allocation or a sandbox file limit.
        check_mesh(output_dir, 84 + 50 * len(stl_triangles), glb_size)
    glb = struct.pack("<4sII", b"glTF", 2, glb_size)
    glb += struct.pack("<I4s", len(encoded_json), b"JSON") + encoded_json
    glb += struct.pack("<I4s", len(binary), b"BIN\0") + binary
    (output_dir / "model.glb").write_bytes(glb)

    with (output_dir / "model.stl").open("wb") as stream:
        stream.write(b"CAD sample; coordinates in mm; Z up".ljust(80, b"\0"))
        stream.write(struct.pack("<I", len(stl_triangles)))
        for normal, abc in stl_triangles:
            values = (*normal, *(value for vertex in abc for value in vertex))
            stream.write(struct.pack("<12fH", *values, 0))

    mappings["triangle_count"] = len(stl_triangles)
    mappings["coordinate_transform"] = doc["asset"]["extras"]["cad_to_gltf"]
    return mappings


def read_glb(path: Path) -> tuple[dict, bytes]:
    """Read the self-contained GLB format emitted above; reject truncated data."""
    data = Path(path).read_bytes()
    if len(data) < 20:
        raise ValueError("Truncated GLB header")
    magic, version, total = struct.unpack_from("<4sII", data)
    if magic != b"glTF" or version != 2 or total != len(data):
        raise ValueError("Invalid GLB header")
    chunks = []
    offset = 12
    while offset < len(data):
        if offset + 8 > len(data):
            raise ValueError("Truncated GLB chunk header")
        length, kind = struct.unpack_from("<I4s", data, offset)
        offset += 8
        if length % 4 or offset + length > len(data):
            raise ValueError("Invalid GLB chunk length")
        chunks.append((kind, data[offset:offset + length]))
        offset += length
    if [kind for kind, _ in chunks] != [b"JSON", b"BIN\0"]:
        raise ValueError("Expected JSON and BIN GLB chunks")
    document = json.loads(chunks[0][1])
    binary = chunks[1][1]
    if document["asset"]["version"] != "2.0":
        raise ValueError("Invalid glTF asset version")
    if len(document["buffers"]) != 1 or "uri" in document["buffers"][0]:
        raise ValueError("GLB must contain one embedded buffer")
    size = document["buffers"][0]["byteLength"]
    if not 0 <= len(binary) - size <= 3:
        raise ValueError("Invalid embedded buffer size")
    for view in document["bufferViews"]:
        if view["buffer"] != 0 or view.get("byteOffset", 0) < 0 or view["byteLength"] < 0:
            raise ValueError("Invalid buffer view")
        if view.get("byteOffset", 0) + view["byteLength"] > size:
            raise ValueError("Buffer view exceeds embedded buffer")
    return document, binary

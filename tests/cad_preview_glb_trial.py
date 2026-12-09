"""Experimental GLB re-encoding. Frozen CAD, STL and v1 index stay untouched."""
from array import array
from copy import deepcopy
import json
from pathlib import Path
import struct
import sys

from cad_samples.mesh import read_glb
from cad_samples.snapshot import digest

F32 = 5126
UINT16, UINT32 = 5123, 5125
TRIANGLES, LINES = 4, 1


def primitive(doc, node_number):
    node = doc["nodes"][node_number]
    geom, = doc["meshes"][node["mesh"]]["primitives"]
    return node, geom


def stream(doc, binary, accessor_number, component_type, kind, item_bytes):
    entry = doc["accessors"][accessor_number]
    view = doc["bufferViews"][entry["bufferView"]]
    assert entry["componentType"] == component_type and entry["type"] == kind
    assert "byteStride" not in view
    offset = entry.get("byteOffset", 0)
    length = entry["count"] * item_bytes
    assert offset + length <= view["byteLength"]
    start = view.get("byteOffset", 0) + offset
    return binary[start:start + length]


def attributes(doc, binary, geom):
    return {name: stream(doc, binary, index, F32, "VEC3", 12)
            for name, index in geom["attributes"].items()}


def index_vertices(positions, normals):
    """Share only byte-identical position + normal pairs within this face."""
    assert len(positions) == len(normals) and len(positions) % 36 == 0
    ids = {}
    packed_positions, packed_normals = bytearray(), bytearray()
    indices = []
    for offset in range(0, len(positions), 12):
        position = positions[offset:offset + 12]
        normal = normals[offset:offset + 12]
        pair = (position, normal)
        index = ids.get(pair)
        if index is None:
            index = ids[pair] = len(ids)
            packed_positions.extend(position)
            packed_normals.extend(normal)
        indices.append(index)
    short = len(ids) <= 65536
    index_data = array("H" if short else "I", indices)
    if sys.byteorder != "little":
        index_data.byteswap()
    return packed_positions, packed_normals, index_data.tobytes(), UINT16 if short else UINT32


def layout(doc, binary, selected_nodes, role):
    """Copy a complete, self-contained GLB with fresh buffer and node ordinals."""
    out = {"asset": deepcopy(doc["asset"]), "materials": deepcopy(doc["materials"]),
           "scene": 0, "scenes": [], "nodes": [], "meshes": [],
           "bufferViews": [], "accessors": [], "buffers": []}
    out["asset"]["generator"] = "marker CAD preview encoding experiment"
    out["asset"]["extras"]["preview_experiment"] = role
    data = bytearray()
    remap = {}
    face_indices = []

    def put(payload, descriptor, target, item_bytes):
        data.extend(b"\0" * (-len(data) % 4))
        descriptor = dict(descriptor, bufferView=len(out["bufferViews"]),
                          count=len(payload) // item_bytes)
        descriptor.pop("byteOffset", None)
        out["bufferViews"].append({"buffer": 0, "byteOffset": len(data),
                                   "byteLength": len(payload), "target": target})
        out["accessors"].append(descriptor)
        data.extend(payload)
        return len(out["accessors"]) - 1

    for old in selected_nodes:
        node, original = primitive(doc, old)
        geom = deepcopy(original)
        raw = attributes(doc, binary, original)
        index = len(out["nodes"])
        remap[old] = index
        if geom["mode"] == TRIANGLES:
            pos, norm, indices, component = index_vertices(raw["POSITION"], raw["NORMAL"])
            raw = {"POSITION": pos, "NORMAL": norm}
            geom["indices"] = put(indices, {"componentType": component, "type": "SCALAR"},
                                  34963, 2 if component == UINT16 else 4)
            face_indices.append(index)
        else:
            assert geom["mode"] == LINES
        geom["attributes"] = {
            name: put(raw[name], doc["accessors"][number], 34962, 12)
            for name, number in original["attributes"].items()
        }
        out["nodes"].append(dict(node, mesh=index))
        out["meshes"].append({"name": node["name"], "primitives": [geom]})
    all_nodes = list(range(len(out["nodes"])))
    if role == "indexed-with-edges":
        out["scenes"] = [{"name": "Solid", "nodes": face_indices},
                         {"name": "Solid with CAD edges", "nodes": all_nodes}]
    else:
        out["scenes"] = [{"name": role, "nodes": all_nodes}]
    out["buffers"] = [{"byteLength": len(data)}]
    return out, data, remap


def write_glb(path, doc, data):
    encoded = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    encoded += b" " * (-len(encoded) % 4)
    data.extend(b"\0" * (-len(data) % 4))
    with Path(path).open("wb") as output:
        output.write(struct.pack("<4sII", b"glTF", 2, 28 + len(encoded) + len(data)))
        output.write(struct.pack("<I4s", len(encoded), b"JSON"))
        output.write(encoded)
        output.write(struct.pack("<I4s", len(data), b"BIN\0"))
        output.write(data)


def export_trial(snapshot, output, identity, *, split):
    """Read the legacy GLB as IR and write the selected prototype layout."""
    doc, data = read_glb(snapshot / "model.glb")
    nodes = range(len(doc["nodes"]))
    if not split:
        indexed, binary, mapping = layout(doc, data, nodes, "indexed-with-edges")
        assert all(before == after for before, after in mapping.items())
        write_glb(output / "indexed.glb", indexed, binary)
        return
    faces = doc["scenes"][0]["nodes"]
    face_set = set(faces)
    edges = [i for i in nodes if i not in face_set]
    face_doc, face_data, face_nodes = layout(doc, data, faces, "indexed-faces")
    assert all(before == after for before, after in face_nodes.items())
    write_glb(output / "faces.glb", face_doc, face_data)
    edge_doc, edge_data, edge_nodes = layout(doc, data, edges, "deferred-edges")
    write_glb(output / "edges.glb", edge_doc, edge_data)
    mapping = {"schema": "marker-preview-encoding-experiment/v1",
               "identity": identity,
               "geometry_index_sha256": digest(snapshot / "geometry-index.json"),
               "faces": "faces.glb", "deferred_edges": "edges.glb",
               "edge_nodes": [[old, new] for old, new in edge_nodes.items()]}
    (output / "preview-map.json").write_text(json.dumps(mapping, separators=(",", ":")) + "\n")


def expand(doc, binary, geom):
    raw = attributes(doc, binary, geom)
    if "indices" not in geom:
        return raw
    meta = doc["accessors"][geom["indices"]]
    spec = {UINT16: "H", UINT32: "I"}[meta["componentType"]]
    sequence = stream(doc, binary, geom["indices"], meta["componentType"], "SCALAR", struct.calcsize(spec))
    ids = [index for (index,) in struct.iter_unpack("<" + spec, sequence)]
    assert ids and len(ids) % 3 == 0 and max(ids) < len(raw["POSITION"]) // 12
    assert len(raw["POSITION"]) == len(raw["NORMAL"])
    return {name: b"".join(data[index * 12:(index + 1) * 12] for index in ids)
            for name, data in raw.items()}

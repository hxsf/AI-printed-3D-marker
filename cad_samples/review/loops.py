"""Find closed CAD face boundaries containing a versioned edge."""

import hashlib
import json

from OCP.BRep import BRep_Tool
from OCP.BRepTools import BRepTools, BRepTools_WireExplorer
from OCP.TopAbs import TopAbs_FORWARD, TopAbs_REVERSED
from OCP.TopExp import TopExp
from OCP.TopoDS import TopoDS_Iterator
from OCP.TopTools import TopTools_IndexedMapOfShape

from ..snapshot import load_snapshot
from .references import indexed_reference, lookup_ordinal


def boundaries(face, wire):
    explorer = BRepTools_WireExplorer(wire, face)
    children = TopoDS_Iterator(wire)
    occurrences = []
    while explorer.More() and children.More():
        occurrences.append(explorer.Current())
        explorer.Next()
        children.Next()
    if explorer.More() or children.More() or not occurrences:
        # Explorer can stop at an open or non-traversable connection.
        return

    if any(
        edge.Orientation() not in (TopAbs_FORWARD, TopAbs_REVERSED) or BRep_Tool.Degenerated_s(edge)
        for edge in occurrences
    ):
        return

    seams = [i for i, edge in enumerate(occurrences) if BRep_Tool.IsClosed_s(edge, face)]
    if not seams:
        role = "outer" if BRepTools.OuterWire_s(face).IsSame(wire) else "inner"
        yield occurrences, role
        return

    # In a periodic face a seam can connect distinct real boundaries. Split
    # the wire on seam uses, then keep only those runs closed by CAD vertices.
    start = seams[0]
    doubled = occurrences + occurrences
    for stop in seams[1:] + [start + len(occurrences)]:
        yield doubled[start + 1:stop], "periodic_trim"
        start = stop


def is_closed_cycle(edges):
    if not edges:
        return False
    for edge, next_edge in zip(edges, edges[1:] + edges[:1]):
        end = TopExp.LastVertex_s(edge, True)
        start = TopExp.FirstVertex_s(next_edge, True)
        if end.IsNull() or start.IsNull() or not end.IsSame(start):
            return False
    return True


def edge_loops(snapshot, edge_reference=None, face_reference=None):
    if edge_reference is None and face_reference is None:
        raise ValueError("Supply a CAD edge reference, face reference, or both")
    manifest, index, shape = load_snapshot(snapshot)
    identity = manifest["identity"]
    edges, faces = shape.Edges(), shape.Faces()
    target_edge = (
        lookup_ordinal(edge_reference, identity, "edge", index["edges"], edges, parts=index.get("parts"))
        if edge_reference is not None else None
    )
    target_face = (
        lookup_ordinal(face_reference, identity, "face", index["faces"], faces, parts=index.get("parts"))
        if face_reference is not None else None
    )
    edge_map = TopTools_IndexedMapOfShape()
    for edge in edges:
        edge_map.Add(edge.wrapped)

    candidates = {}
    for face_ordinal, face in enumerate(faces, 1):
        if target_face is not None and target_face != face_ordinal:
            continue
        for wire in face.Wires():
            for cycle, role in boundaries(face.wrapped, wire.wrapped):
                ordinals = [edge_map.FindIndex(edge) for edge in cycle]
                if target_edge is not None and target_edge not in ordinals:
                    continue
                if not is_closed_cycle(cycle) or len(set(ordinals)) != len(ordinals):
                    continue
                if 0 in ordinals:
                    raise ValueError("Face boundary contains an edge outside the indexed BREP")
                key = tuple(sorted(ordinals))
                if key not in candidates:
                    fingerprint = json.dumps([identity, key], sort_keys=True).encode()
                    candidates[key] = {
                        "loop_id": "loop-" + hashlib.sha256(fingerprint).hexdigest(),
                        "closed": True,
                        "edge_references": [
                            indexed_reference(index["edges"][i - 1], edges[i - 1], identity, "edge", i)
                            for i in ordinals
                        ],
                        "face_boundaries": [],
                    }
                candidates[key]["face_boundaries"].append({
                    "face_reference": indexed_reference(
                        index["faces"][face_ordinal - 1], face, identity, "face", face_ordinal
                    ),
                    "role": role,
                })

    loops = [candidates[key] for key in sorted(candidates)]
    if not loops:
        status = "not_found"
    elif target_edge is None:
        status = "listed"
    else:
        status = "resolved" if len(loops) == 1 else "ambiguous"
    return {
        "schema": "cad-edge-loops/v1",
        "identity": identity,
        "status": status,
        "edge_reference": edge_reference,
        "face_reference": face_reference,
        "candidates": loops,
    }

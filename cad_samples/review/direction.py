"""Resolve a pick on a known CAD face or edge before defining a plane."""

import math

import cadquery as cq
from OCP.BRepExtrema import BRepExtrema_DistShapeShape, BRepExtrema_IsInFace, BRepExtrema_IsOnEdge
from OCP.BRepGProp import BRepGProp_Face
from OCP.gp import gp_Pnt, gp_Vec

from ..snapshot import load_snapshot
from .references import lookup_ordinal
from .section import finite_vector


class PickUnresolved(ValueError):
    """A valid pick that cannot be resolved on the specified CAD entity."""


def pick_direction(snapshot, reference, point, max_distance_mm):
    pick = finite_vector(point, "Pick point")
    if not math.isfinite(max_distance_mm) or max_distance_mm <= 0:
        raise ValueError("Max pick distance must be finite and positive")
    manifest, index, shape = load_snapshot(snapshot)
    identity = manifest["identity"]
    kind = reference.get("kind")
    if kind not in ("face", "edge"):
        raise ValueError("Expected a CAD face or edge reference")
    elements, entries = (shape.Faces(), index["faces"]) if kind == "face" else (shape.Edges(), index["edges"])
    ordinal = lookup_ordinal(reference, identity, kind, entries, elements)
    element = elements[ordinal - 1]

    vertex = cq.Vertex.makeVertex(*pick.toTuple())
    closest = BRepExtrema_DistShapeShape(vertex.wrapped, element.wrapped)
    if not closest.IsDone():
        raise RuntimeError("CAD pick projection failed")
    if closest.NbSolution() == 0 or closest.Value() > max_distance_mm:
        raise PickUnresolved("No CAD point on the referenced element within the pick distance")
    support = BRepExtrema_IsInFace if kind == "face" else BRepExtrema_IsOnEdge
    if closest.NbSolution() != 1 or closest.SupportTypeShape2(1) != support:
        raise PickUnresolved("Pick does not resolve to a unique interior point of the referenced element")

    if kind == "face":
        u, v = closest.ParOnFaceS2(1)
        normal = gp_Vec()
        BRepGProp_Face(element.wrapped).Normal(u, v, gp_Pnt(), normal)
        if normal.SquareMagnitude() == 0:
            raise PickUnresolved("CAD face normal is undefined at the pick")
        direction = cq.Vector(normal).normalized()
    else:
        parameter, = closest.ParOnEdgeS2(1)
        direction = element.tangentAt(parameter, mode="parameter")
    return {
        "schema": "cad-pick-direction/v1",
        "status": "resolved",
        "reference": reference,
        "pick_mm": pick.toTuple(),
        "point_mm": cq.Vector(closest.PointOnShape2(1)).toTuple(),
        "distance_mm": closest.Value(),
        "direction": direction.toTuple(),
        "direction_kind": "face_normal" if kind == "face" else "edge_tangent",
    }

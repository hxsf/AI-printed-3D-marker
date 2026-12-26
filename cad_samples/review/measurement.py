"""Measure exact geometry from one archived BREP."""

import math

import cadquery as cq
from OCP.BRep import BRep_Tool
from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
from OCP.BRepAdaptor import BRepAdaptor_Curve
from OCP.BRepExtrema import BRepExtrema_IsInFace
from OCP.GeomAbs import GeomAbs_Circle
from OCP.Precision import Precision

from ..snapshot import load_snapshot
from .direction import PickUnresolved, closest_point
from .references import lookup_element


def snap_anchor(element, reference, point):
    pick, closest = closest_point(element, point["point_mm"], point["max_distance_mm"])
    if reference["kind"] == "face":
        if closest.SupportTypeShape2(1) != BRepExtrema_IsInFace:
            raise PickUnresolved("Pick does not project to the interior of the referenced CAD face")
    else:
        curve = BRepAdaptor_Curve(element.wrapped)
        if curve.GetType() == GeomAbs_Circle:
            circle = curve.Circle()
            offset = pick - cq.Vector(circle.Location())
            # OCCT may report only the seam vertex for a pick on a circle's axis.
            # Every point of the circular edge is equally close in this case.
            if offset.cross(cq.Vector(circle.Axis().Direction())).Length <= Precision.Confusion_s():
                raise PickUnresolved("Pick on the circle axis has no unique nearest edge point")
    return {
        "reference": reference,
        "pick_mm": pick.toTuple(),
        "point_mm": cq.Vector(closest.PointOnShape2(1)).toTuple(),
        "snap_distance_mm": closest.Value(),
    }


def measure_distance(snapshot, points):
    if not isinstance(points, list) or len(points) != 2:
        raise ValueError("Distance needs exactly two CAD picks")
    manifest, index, shape = load_snapshot(snapshot)
    identity = manifest["identity"]
    anchors = []
    for point in points:
        reference = point["reference"]
        element = lookup_element(reference, identity, index, shape)
        anchors.append(snap_anchor(element, reference, point))
    return {
        "schema": "cad-distance-measurement/v1",
        "status": "measured",
        "units": "mm",
        "identity": identity,
        "points": anchors,
        "distance_mm": math.dist(*(anchor["point_mm"] for anchor in anchors)),
    }


def measure_circle(snapshot, reference):
    if reference.get("kind") != "edge":
        raise ValueError("Circle measurements require a CAD edge")
    manifest, index, shape = load_snapshot(snapshot)
    identity = manifest["identity"]
    edge = lookup_element(reference, identity, index, shape)
    curve = BRepAdaptor_Curve(edge.wrapped)
    result = {
        "schema": "cad-circle-measurement/v1",
        "status": "unsupported",
        "units": "mm",
        "identity": identity,
        "reference": reference,
        "geometry_type": edge.geomType(),
    }
    if curve.GetType() == GeomAbs_Circle:
        circle = curve.Circle()
        radius = circle.Radius()
        result.update(
            status="measured",
            closed=BRep_Tool.IsClosed_s(edge.wrapped),
            centre_mm=cq.Vector(circle.Location()).toTuple(),
            radius_mm=radius,
            diameter_mm=2 * radius,
        )
    return result


def interference(directory, left, right):
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    manifest, index, shape = load_snapshot(directory)
    names = [part["tip"] for part in manifest["native"]["parts"]]
    if names != index["parts"] or left == right or index["units"] != "mm":
        raise ValueError("Invalid native part selection")
    solids = dict(zip(names, shape.Solids(), strict=True))
    common = BRepAlgoAPI_Common(solids[left].wrapped, solids[right].wrapped)
    if not common.IsDone() or common.Shape().IsNull():
        raise ValueError("Could not intersect selected solids")
    result = cq.Shape.cast(common.Shape())
    if not result.isValid():
        raise ValueError("Invalid intersection")
    # Faces/edges at a shared boundary are not volumetric interference.
    volumes = [solid.Volume() for solid in result.Solids()]
    if any(not math.isfinite(v) or v <= 0 for v in volumes):
        raise ValueError("Invalid common solid volume")
    # Contained solids overlap even if their boundary surfaces are far apart.
    gap = 0.0
    if not volumes:
        gap = None
        try:
            closest = BRepExtrema_DistShapeShape(solids[left].wrapped, solids[right].wrapped)
            if closest.IsDone() and closest.NbSolution() > 0:
                distance = closest.Value()
                if math.isfinite(distance) and distance >= 0:
                    gap = 0.0 if distance <= Precision.Confusion_s() else distance
        except Exception:
            # A failed OCCT distance query does not invalidate the exact intersection.
            gap = None
    return {
        "schema": "cad-part-interference/v1", "status": "measured",
        "identity": manifest["identity"], "parts": [left, right],
        "units": "mm3", "volume_mm3": math.fsum(volumes),
        "minimum_gap_mm": gap,
    }

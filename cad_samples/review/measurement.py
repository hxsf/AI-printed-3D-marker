"""Measure exact geometry from one archived BREP."""

import math

import cadquery as cq
from OCP.BRep import BRep_Tool
from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
from OCP.BRepAdaptor import BRepAdaptor_Curve
from OCP.BRepExtrema import BRepExtrema_DistShapeShape, BRepExtrema_IsInFace
from OCP.GeomAbs import GeomAbs_Circle
from OCP.Precision import Precision
from OCP.Standard import Standard_Failure

from ..snapshot import load_snapshot
from .direction import PickUnresolved, closest_point
from .references import lookup_element


class MeasurementUnavailable(ValueError):
    """The selected geometry is bound, but the solver gave no usable result."""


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


def measure_gap(snapshot, references):
    return measure_gap_on_shape(*load_snapshot(snapshot), references)


def measure_gap_on_shape(manifest, index, shape, references):
    """One closest pair on the trimmed elements, in reference order. Zero does not imply overlap."""
    if (not isinstance(references, list) or len(references) != 2
            or not all(isinstance(ref, dict) for ref in references) or references[0] == references[1]):
        raise ValueError("Select two different CAD faces or edges")
    if index["units"] != "mm":
        raise ValueError("Expected a millimetre snapshot")
    identity = manifest["identity"]
    left, right = (lookup_element(ref, identity, index, shape) for ref in references)
    try:
        closest = BRepExtrema_DistShapeShape(left.wrapped, right.wrapped)
        if not closest.IsDone() or closest.NbSolution() < 1:
            raise MeasurementUnavailable("No closest pair on the selected CAD elements")
        distance = closest.Value()
        points = [cq.Vector(closest.PointOnShape1(1)).toTuple(), cq.Vector(closest.PointOnShape2(1)).toTuple()]
        if (not math.isfinite(distance) or distance < 0
                or not math.isclose(math.dist(*points), distance, abs_tol=Precision.Confusion_s(), rel_tol=1e-12)):
            raise MeasurementUnavailable("Invalid CAD distance or closest pair")
    except (Standard_Failure, RuntimeError) as error:
        raise MeasurementUnavailable("Could not compute a closest pair") from error
    return {
        "schema": "cad-element-gap/v1",
        "status": "measured",
        "units": "mm",
        "identity": identity,
        "references": references,
        "distance_mm": distance,
        "points_mm": points,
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
    return interference_on_shape(*load_snapshot(directory), left, right)


def interference_on_shape(manifest, index, shape, left, right):
    # Both readers check this order against BREP face and edge ownership.
    # FCStd label maps may be sorted on disk and labels need not be unique.
    names = index.get("parts", [])
    if left == right or left not in names or right not in names or index["units"] != "mm":
        raise ValueError("Invalid FreeCAD part selection")
    if manifest["identity"]["version"] == "fcstd-frozen-v1":
        labels = manifest["parameters"]["part_labels"]
        if (manifest["source"]["kind"] != "frozen_fcstd"
                or not isinstance(labels, dict) or labels.keys() != set(names)):
            raise ValueError("FCStd part inventory does not match the archived geometry")
    elif names != [part["tip"] for part in manifest["native"]["parts"]]:
        raise ValueError("Native part order does not match the archived geometry")
    solids = dict(zip(names, shape.Solids(), strict=True))
    try:
        common = BRepAlgoAPI_Common(solids[left].wrapped, solids[right].wrapped)
        if not common.IsDone() or common.Shape().IsNull():
            raise MeasurementUnavailable("Could not intersect selected solids")
        result = cq.Shape.cast(common.Shape())
        if not result.isValid():
            raise MeasurementUnavailable("Invalid intersection")
        # Faces/edges at a shared boundary are not volumetric interference.
        volumes = [solid.Volume() for solid in result.Solids()]
        if any(not math.isfinite(v) or v <= 0 for v in volumes):
            raise MeasurementUnavailable("Invalid common solid volume")
    except (Standard_Failure, RuntimeError) as error:
        raise MeasurementUnavailable("Could not compute a common shape") from error
    # Contained solids overlap even if their boundary surfaces are far apart.
    gap = 0.0
    if not volumes:
        gap = None
        # A missing optional closest pair does not invalidate an exact intersection.
        try:
            closest = BRepExtrema_DistShapeShape(solids[left].wrapped, solids[right].wrapped)
            if closest.IsDone() and closest.NbSolution() > 0:
                distance = closest.Value()
                if math.isfinite(distance) and distance >= 0:
                    gap = 0.0 if distance <= Precision.Confusion_s() else distance
        except (Standard_Failure, RuntimeError):
            gap = None
    return {
        "schema": "cad-part-interference/v1", "status": "measured",
        "identity": manifest["identity"], "parts": [left, right],
        "units": "mm3", "volume_mm3": math.fsum(volumes),
        "minimum_gap_mm": gap,
    }

"""Intersect a versioned BREP with a plane defined in CAD coordinates."""

import math
from pathlib import Path

import cadquery as cq
from OCP.BRep import BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from OCP.BRepAlgoAPI import BRepAlgoAPI_Section
from OCP.GCPnts import GCPnts_QuasiUniformDeflection
from OCP.GeomAbs import GeomAbs_C0
from OCP.Precision import Precision
from OCP.gp import gp_Dir, gp_Pln

from ..model import SECTION
from ..snapshot import digest, load_snapshot, write_json
from .references import indexed_reference

DISPLAY_DEFLECTION_MM = 0.02


def finite_vector(coords, name):
    if len(coords) != 3 or not all(math.isfinite(value) for value in coords):
        raise ValueError(f"{name} must contain three finite coordinates")
    return cq.Vector(*coords)


def make_plane(origin, normal):
    point = finite_vector(origin, "Origin")
    direction = finite_vector(normal, "Normal")
    # Scale first so valid directions normalize even at extreme magnitudes.
    scale = max(abs(value) for value in normal)
    if scale == 0:
        raise ValueError("Normal must be nonzero")
    unit = cq.Vector(*(value / scale for value in normal)).normalized()
    up = cq.Vector(0, 1, 0) if abs(unit.z) > 0.99 else cq.Vector(0, 0, 1)
    right = unit.cross(up).normalized()
    up = right.cross(unit)
    plane = gp_Pln(point.toPnt(), gp_Dir(*unit.toTuple()))
    return plane, {
        "units": "mm",
        "coordinate_system": SECTION["coordinate_system"],
        "origin": point.toTuple(),
        "normal": unit.toTuple(),
        "view_direction": unit.toTuple(),
        "horizontal_axis": right.toTuple(),
        "vertical_axis": up.toTuple(),
    }


def coincident_faces(plane, shape, index, identity):
    matches = []
    for ordinal, face in enumerate(shape.Faces(), 1):
        if face.geomType() != "PLANE":
            continue
        surface = BRepAdaptor_Surface(face.wrapped).Plane()
        if (
            plane.Axis().Direction().IsParallel(surface.Axis().Direction(), Precision.Angular_s())
            and plane.Distance(surface.Location()) <= BRep_Tool.Tolerance_s(face.wrapped)
        ):
            matches.append(indexed_reference(index["faces"][ordinal - 1], face, identity, "face", ordinal))
    return matches


def describe_curve(edge, ordinal, project):
    curve = BRepAdaptor_Curve(edge.wrapped)
    first, last = curve.FirstParameter(), curve.LastParameter()
    geometry = edge.geomType()
    data = {
        "brep_edge_ordinal": ordinal,
        "geometry_type": geometry,
        "closed": BRep_Tool.IsClosed_s(edge.wrapped),
        "parameter_range": [first, last],
        "start_mm": cq.Vector(curve.Value(first)).toTuple(),
        "end_mm": cq.Vector(curve.Value(last)).toTuple(),
        "length_mm": edge.Length(),
    }
    if geometry == "CIRCLE":
        circle = curve.Circle()
        data["centre_mm"] = cq.Vector(circle.Location()).toTuple()
        data["radius_mm"] = circle.Radius()
    elif geometry == "ELLIPSE":
        ellipse = curve.Ellipse()
        data["centre_mm"] = cq.Vector(ellipse.Location()).toTuple()
        data["major_radius_mm"] = ellipse.MajorRadius()
        data["minor_radius_mm"] = ellipse.MinorRadius()

    if geometry == "LINE":
        display = [curve.Value(first), curve.Value(last)]
    else:
        sampling = GCPnts_QuasiUniformDeflection(curve, DISPLAY_DEFLECTION_MM, GeomAbs_C0)
        if not sampling.IsDone() or sampling.NbPoints() < 2:
            raise ValueError(f"Cannot sample kernel section curve {ordinal} for display")
        display = [sampling.Value(i) for i in range(1, sampling.NbPoints() + 1)]
    data["display_polyline_uv_mm"] = [project(cq.Vector(point)) for point in display]
    return data


def section(snapshot: Path, output: Path, *, section_id: str, revision: int, origin, normal):
    if not section_id.strip() or revision < 0:
        raise ValueError("Section ID must be nonempty and revision must be nonnegative")
    if output.resolve().is_relative_to(snapshot.resolve()):
        raise ValueError("Section output must be outside the source snapshot")
    plane, frame = make_plane(origin, normal)
    manifest, index, shape = load_snapshot(snapshot)
    frame["coordinate_system"] = index["coordinate_system"]
    identity = manifest["identity"]
    coincident = coincident_faces(plane, shape, index, identity)
    return intersect_shape(shape, output, plane=plane, frame=frame, identity=identity,
                           section_id=section_id, revision=revision, coincident=coincident)


def intersect_shape(shape, output, *, plane, frame, identity, section_id, revision,
                    coincident, comparison=None):
    """One kernel section path for a frozen model or an archived comparison region."""

    operation = BRepAlgoAPI_Section(shape.wrapped, plane, False)
    operation.Approximation(False)
    operation.Build()
    if not operation.IsDone() or operation.Shape().IsNull():
        raise ValueError("CAD section failed")
    result = cq.Shape.cast(operation.Shape())

    # Reserve a new output directory. JSON is written last as the completion record.
    output.mkdir(parents=True)
    exact = None
    curves = []
    contacts = []
    if result.Edges() or result.Vertices():
        path = output / "section.brep"
        if not result.exportBrep(str(path)):
            raise ValueError("Cannot export kernel section BREP")
        exact = {"path": path.name, "sha256": digest(path)}
        # Ordinals refer to the exported BREP order, independently of source edges.
        saved = cq.Shape.importBrep(str(path))
        anchor = cq.Vector(*frame["origin"])
        right = cq.Vector(*frame["horizontal_axis"])
        up = cq.Vector(*frame["vertical_axis"])

        def project(point):
            offset = point - anchor
            return [offset.dot(right), offset.dot(up)]

        edges = saved.Edges()
        curves = [describe_curve(edge, i, project) for i, edge in enumerate(edges, 1)]
        edge_vertices = {vertex for edge in edges for vertex in edge.Vertices()}
        contacts = [
            vertex.Center().toTuple() for vertex in saved.Vertices() if vertex not in edge_vertices
        ]

    if coincident:
        status = "coincident"
    elif curves:
        status = "intersected"
    elif contacts:
        status = "contact"
    else:
        status = "empty"
    response = {
        "schema": "cad-plane-section/v1",
        "section_id": section_id,
        "revision": revision,
        "identity": identity,
        "plane": frame,
        "method": "OpenCascade BRepAlgoAPI_Section on model.brep",
        "status": status,
        "coincident_faces": coincident,
        "brep": exact,
        "edges": curves,
        "isolated_points_mm": contacts,
        "display_deflection_mm": DISPLAY_DEFLECTION_MM,
    }
    if comparison is not None:
        response["comparison"] = comparison
        response["method"] = "OpenCascade BRepAlgoAPI_Section on archived comparison region BREP"
    pending = output / "section.json.tmp"
    write_json(pending, response)
    pending.replace(output / "section.json")
    return response

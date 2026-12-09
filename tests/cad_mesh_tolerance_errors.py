"""Measure STL facets and GLB edge segments against exact tray surfaces."""
import numpy as np
from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface

from cad_preview_glb_trial import expand, primitive


def xyz(point):
    return np.array([point.X(), point.Y(), point.Z()])


def axis_coordinates(points, location, direction):
    """Orthogonal 2D coordinates in the plane perpendicular to an exact axis."""
    axis = xyz(direction)
    helper = np.eye(3)[np.argmin(np.abs(axis))]
    u = np.cross(axis, helper)
    u /= np.linalg.norm(u)
    v = np.cross(axis, u)
    return (points - xyz(location)) @ np.stack((u, v), axis=-1)


def radial_error(points, radius):
    """Maximum absolute gap to a circle over projected segments or filled triangles."""
    outer = np.linalg.norm(points, axis=-1).max()
    after = np.roll(points, -1, axis=1)
    spans = after - points
    squared = np.sum(spans * spans, axis=-1)
    dot = -np.sum(points * spans, axis=-1)
    t = np.divide(dot, squared, out=np.zeros_like(dot), where=squared > 0)
    nearest = points + np.clip(t, 0, 1)[..., None] * spans
    inner = np.linalg.norm(nearest, axis=-1).min()
    if points.shape[1] == 3:
        # If the projected triangle covers the axis, the nearest radial distance is zero.
        area = np.linalg.det(np.stack((spans[:, 0], spans[:, 1]), axis=-1))
        cross = points[..., 0] * after[..., 1] - points[..., 1] * after[..., 0]
        contains = ((cross >= 0).all(axis=1) | (cross <= 0).all(axis=1)) & (np.abs(area) > 1e-14)
        if contains.any():
            inner = 0.0
    return float(max(abs(outer - radius), abs(inner - radius)))


def recorded(groups):
    return {name: {"max_mm": float(max(values)), "count": len(values)}
            for name, values in groups.items()}


def measure_errors(shape, index, stl: bytes, glb):
    facets = np.frombuffer(stl, offset=84, dtype=np.dtype([
        ("normal", "<f4", 3), ("xyz", "<f4", (3, 3)), ("attributes", "<u2")
    ]))
    surface_groups = {"plane_normal": [], "hole_cylinder_radial": [], "fillet_cylinder_radial": []}
    round_by_radius = {}
    for row, face in zip(index["faces"], shape.Faces(), strict=True):
        start, count = row["stl_triangle_start"], row["triangle_count"]
        points = facets["xyz"][start:start + count].astype(np.float64)
        surface = BRepAdaptor_Surface(face.wrapped)
        kind = face.geomType()
        if kind == "PLANE":
            plane = surface.Plane()
            error = np.abs((points - xyz(plane.Location())) @ xyz(plane.Axis().Direction())).max()
            surface_groups["plane_normal"].append(error)
        elif kind == "CYLINDER":
            cylinder = surface.Cylinder()
            radius = cylinder.Radius()
            around_axis = axis_coordinates(points, cylinder.Location(), cylinder.Axis().Direction())
            error = radial_error(around_axis, radius)
            if np.isclose(radius, 2.6, rtol=0, atol=1e-6):
                surface_groups["hole_cylinder_radial"].append(error)
            else:
                surface_groups["fillet_cylinder_radial"].append(error)
                round_by_radius.setdefault(str(round(radius, 6)), []).append(error)
        else:
            raise AssertionError(f"Unsupported exact surface in the public tray: {kind}")
    assert len(surface_groups["hole_cylinder_radial"]) == 192

    edge_groups = {"hole_rim_radial": [], "fillet_edge_radial": []}
    for row, edge in zip(index["edges"], shape.Edges(), strict=True):
        if edge.geomType() != "CIRCLE":
            continue
        circle = BRepAdaptor_Curve(edge.wrapped).Circle()
        node, geom = primitive(glb[0], row["glb_node"])
        assert node["extras"]["cad_reference"] == row["reference"]
        path = expand(*glb, geom)["POSITION"]
        segments = np.frombuffer(path, dtype="<f4").reshape(-1, 2, 3).astype(np.float64)
        assert len(segments) == row["segment_count"]
        mm = segments[:, :, [0, 2, 1]] * [1000, -1000, 1000]
        radius = circle.Radius()
        error = radial_error(axis_coordinates(mm, circle.Location(), circle.Axis().Direction()), radius)
        group = "hole_rim_radial" if np.isclose(radius, 2.6, rtol=0, atol=1e-6) else "fillet_edge_radial"
        edge_groups[group].append(error)

    return {"stl_support_surfaces": recorded(surface_groups),
            "stl_fillet_by_radius_mm": recorded(round_by_radius),
            "glb_sampled_edge_chords": recorded(edge_groups)}

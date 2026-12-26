"""Measurements in the archived CAD coordinate frame."""
import cadquery as cq

CAD_COORDINATES = "right-handed CAD XYZ"


def bbox(shape: cq.Shape) -> dict:
    b = shape.BoundingBox()
    return {"min": [b.xmin, b.ymin, b.zmin], "max": [b.xmax, b.ymax, b.zmax]}


def describe(element: cq.Shape, kind: str, *, directions=False) -> dict:
    result = {"geometry_type": element.geomType(), "bbox_mm": bbox(element),
              "centre_mm": list(element.Center().toTuple())}
    if kind == "face":
        result["area_mm2"] = element.Area()
    else:
        result["length_mm"] = element.Length()
        result["midpoint_mm"] = list(element.positionAt(0.5).toTuple())
    # Only planar faces and straight edges have a constant direction.
    if directions and kind == "face" and result["geometry_type"] == "PLANE":
        result["normal_xyz"] = list(element.normalAt().toTuple())
    elif directions and kind == "edge" and result["geometry_type"] == "LINE":
        result["tangent_xyz"] = list(element.tangentAt(0.5).toTuple())
    return result


def describe_indexed(element: cq.Shape, kind: str, recorded: dict) -> dict:
    """Recompute every stored field, including optional CAD directions."""
    return describe(element, kind, directions="normal_xyz" in recorded or "tangent_xyz" in recorded)

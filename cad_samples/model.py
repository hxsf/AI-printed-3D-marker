"""Measurements in the archived CAD coordinate frame."""
import cadquery as cq

CAD_COORDINATES = "right-handed CAD XYZ"


def bbox(shape: cq.Shape) -> dict:
    b = shape.BoundingBox()
    return {"min": [b.xmin, b.ymin, b.zmin], "max": [b.xmax, b.ymax, b.zmax]}


def describe(element: cq.Shape, kind: str) -> dict:
    result = {"geometry_type": element.geomType(), "bbox_mm": bbox(element),
              "centre_mm": list(element.Center().toTuple())}
    if kind == "face":
        result["area_mm2"] = element.Area()
    else:
        result["length_mm"] = element.Length()
        result["midpoint_mm"] = list(element.positionAt(0.5).toTuple())
    return result

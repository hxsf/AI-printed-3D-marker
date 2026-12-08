"""A small fan seat: change only the north-east mounting-hole recess."""

import cadquery as cq
from OCP.BRepAlgoAPI import BRepAlgoAPI_Section
from OCP.gp import gp_Dir, gp_Pln, gp_Pnt

MODEL_UID = "fan-seat-sample"
PART_ID = "fan-seat"
PARAMETERS = {
    "units": "mm",
    "width": 48.0,
    "thickness": 6.0,
    "fan_opening_radius": 13.0,
    "hole_centres": [[-18.0, -18.0], [-18.0, 18.0], [18.0, -18.0], [18.0, 18.0]],
    "hole_radius": 1.7,
    "recess_radius": 3.5,
    "recess_depth": 1.8,
    "edited_hole": [18.0, 18.0],
}
SECTION = {
    "units": "mm",
    "coordinate_system": "right-handed CAD XYZ; plate bottom Z=0; top Z=6",
    "origin": [0.0, 18.0, 0.0],
    "normal": [0.0, 1.0, 0.0],
    "view_direction": [0.0, 1.0, 0.0],
    "horizontal_axis": [1.0, 0.0, 0.0],
    "vertical_axis": [0.0, 0.0, 1.0],
    "equation": "Y = 18 mm",
}
VARIANTS = {"a-countersink": "conical", "b-counterbore": "flat"}


def make_model(variant: str) -> cq.Shape:
    recess = VARIANTS[variant]
    p = PARAMETERS
    solid = cq.Solid.makeBox(p["width"], p["width"], p["thickness"], (-24, -24, 0))
    solid = solid.cut(cq.Solid.makeCylinder(p["fan_opening_radius"], 6))
    for x, y in p["hole_centres"]:
        bore = cq.Solid.makeCylinder(p["hole_radius"], 6, (x, y, 0))
        origin = (x, y, p["thickness"] - p["recess_depth"])
        if [x, y] == p["edited_hole"] and recess == "flat":
            pocket = cq.Solid.makeCylinder(p["recess_radius"], p["recess_depth"], origin)
        else:
            pocket = cq.Solid.makeCone(p["hole_radius"], p["recess_radius"], p["recess_depth"], origin)
        solid = solid.cut(bore.fuse(pocket))
    solid = solid.clean()
    if not solid.isValid() or len(solid.Solids()) != 1:
        raise ValueError("CAD construction did not produce one valid solid")
    return solid


def section_shape(shape: cq.Shape) -> cq.Shape:
    plane = gp_Pln(gp_Pnt(*SECTION["origin"]), gp_Dir(*SECTION["normal"]))
    operation = BRepAlgoAPI_Section(shape.wrapped, plane, False)
    operation.ComputePCurveOn1(True)
    operation.Approximation(False)
    operation.Build()
    if not operation.IsDone():
        raise ValueError("CAD section failed")
    section = cq.Shape.cast(operation.Shape())
    if not section.Edges():
        raise ValueError("CAD section is empty")
    return section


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

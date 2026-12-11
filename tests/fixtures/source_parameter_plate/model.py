import cadquery as cq

from .dimensions import RADIUS_MM, THICKNESS_MM

PARAMETERS = {"opening_radius_mm": RADIUS_MM, "thickness_mm": THICKNESS_MM}


def make_model(_variant):
    return (cq.Workplane("XY").box(40, 24, THICKNESS_MM, centered=(True, True, False))
            .faces(">Z").workplane().hole(2 * RADIUS_MM).val())

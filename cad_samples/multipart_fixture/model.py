"""Public test geometry. Dimensions and placement in millimetres."""
import cadquery as cq


def model(radius, base_height=6):
    base = cq.Solid.makeBox(18, 16, base_height, cq.Vector(-22, -8, 0))
    pin = cq.Solid.makeCylinder(radius, 6, cq.Vector(13, 0, 0))
    return cq.Compound.makeCompound([base, pin])


def r1_model(left_height, right_height=8):
    """Independent synthetic R1 geometry, in the same datum as the FreeCAD fixture."""
    return cq.Compound.makeCompound([
        cq.Solid.makeBox(40, 24, 3),
        cq.Solid.makeBox(8, 8, left_height, cq.Vector(5, 8, 3)),
        cq.Solid.makeCylinder(4, right_height, cq.Vector(30, 12, 3)),
    ])

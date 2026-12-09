"""Public test geometry. Dimensions and placement in millimetres."""
import cadquery as cq


def model(radius, base_height=6):
    base = cq.Solid.makeBox(18, 16, base_height, cq.Vector(-22, -8, 0))
    pin = cq.Solid.makeCylinder(radius, 6, cq.Vector(13, 0, 0))
    return cq.Compound.makeCompound([base, pin])

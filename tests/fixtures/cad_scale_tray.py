"""Public synthetic one-piece tray. Dimensions in millimetres."""
import cadquery as cq

PARAMETERS = {"hole_diameter": 5.2, "rib_width": 4.0}
WIDTH, LENGTH = 220, 164
FLOOR = 5.0
DENSE_HOLES = 84
RIBS = (-56, -28, 0, 28, 56)


def hole_centres(variant):
    if variant == "ordinary":
        return [(x, y) for x in range(-90, 91, 18) for y in (-67, -43, -16, 16, 43, 67)]
    if variant == "dense":
        grid = [(x, y) for x in range(-90, 91, 12)
                for y in (-70, -61, -47, -37, -21, -10, 10, 21, 37, 47, 61, 70)]
        return [grid[index * len(grid) // DENSE_HOLES] for index in range(DENSE_HOLES)]
    raise ValueError(f"Unknown public tray variant: {variant}")


def rounded_plate(width, length, height, corner):
    return cq.Workplane("XY").rect(width, length).extrude(height).edges("|Z").fillet(corner).val()


def make_model(variant):
    floor = rounded_plate(WIDTH, LENGTH, FLOOR, 8)
    outside = rounded_plate(WIDTH, LENGTH, 9, 8)
    inside = rounded_plate(WIDTH - 7, LENGTH - 7, 9, 4.5)
    rim = outside.cut(inside).translate((0, 0, FLOOR - 0.25))
    width = PARAMETERS["rib_width"]
    ribs = [cq.Workplane("XY").rect(190, width).extrude(5)
            .edges("|X").fillet(1.0).val().translate((0, y, FLOOR - 0.25)) for y in RIBS]
    body = floor.fuse(rim, *ribs)
    radius = PARAMETERS["hole_diameter"] / 2
    cutters = cq.Compound.makeCompound(
        [cq.Solid.makeCylinder(radius, FLOOR + 2, (x, y, -1)) for x, y in hole_centres(variant)]
    )
    solid = body.cut(cutters).clean()
    assert solid.isValid() and len(solid.Solids()) == 1
    return solid

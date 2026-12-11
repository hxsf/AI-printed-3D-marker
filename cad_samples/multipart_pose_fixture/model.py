"""Public synthetic local solids with explicit stable IDs and rigid placements."""
import cadquery as cq

# Each archived model.py replaces this literal with its own frozen settings.
PARAMETERS = {
    "schema": "public-part-pose-fixture/v1",
    "part_order": ["pose-block", "bored-plate"],
    "pose-block": {"size_mm": [18, 16, 6], "translation_mm": [-30, 0, 0], "rotation_z_degrees": 0},
    "bored-plate": {"size_mm": [40, 24, 5], "translation_mm": [20, 0, 0],
                    "rotation_z_degrees": 0, "hole_diameter_mm": 8},
}


def make_parts(parameters):
    block = parameters["pose-block"]
    plate = parameters["bored-plate"]
    shapes = {
        "pose-block": cq.Solid.makeBox(*block["size_mm"]),
        "bored-plate": (cq.Workplane("XY").box(*plate["size_mm"], centered=(True, True, False))
                        .faces(">Z").workplane().hole(plate["hole_diameter_mm"]).val()),
    }
    result = []
    for part_id in parameters["part_order"]:
        spec = parameters[part_id]
        placement = cq.Location(cq.Vector(*spec["translation_mm"]), cq.Vector(0, 0, 1), spec["rotation_z_degrees"])
        result.append((part_id, shapes[part_id].moved(placement)))
    if len(result) != 2 or {part_id for part_id, _ in result} != set(shapes):
        raise ValueError("Declare each stable fixture part ID exactly once")
    return result


def make_model(_variant=None):
    return cq.Compound.makeCompound([solid for _, solid in make_parts(PARAMETERS)])

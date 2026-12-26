"""Recompute a numeric copy. This process never receives the uploaded archive."""
import json
from pathlib import Path
import sys

sys.path.insert(0, "/usr/lib/freecad/lib")
import FreeCAD as App
# Headless builds need this registration before creating a Part feature.
# Otherwise FreeCAD serializes ShapeMaterial with an invalid type.
import Materials
import Part  # registers the built-in Part::Box

payload = json.load(sys.stdin)
document = App.newDocument("BoxCopy")
for name, dimensions in payload["boxes"].items():
    box = document.addObject("Part::Box", name)
    if box.Name != name:
        raise ValueError("Cannot preserve part name")
    box.Label = payload["labels"][name]
    box.Length = dimensions["Length"]
    box.Width = dimensions["Width"]
    box.Height = dimensions["Height"]
    box.Placement = App.Placement(App.Vector(*dimensions["xyz_mm"]), App.Rotation())
    box.Visibility = True
document.recompute()

edit = payload["edit"]
target = document.getObject(edit["part"])
field = edit["field"]
if (field not in ("Length", "Width", "Height") or target.TypeId != "Part::Box"
        or abs(getattr(target, field).Value - edit["expected_mm"]) > 1e-8):
    raise ValueError("Wrong target")
setattr(target, field, float(edit["value_mm"]))
document.recompute()
if any(obj.Shape.isNull() or not obj.Shape.isValid() for obj in document.Objects):
    raise ValueError("Invalid recomputed box")
document.saveAs(str(Path.cwd() / "model.FCStd"))
App.closeDocument(document.Name)

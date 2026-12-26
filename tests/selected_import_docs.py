"""Create two synthetic FreeCAD 1.0 inputs from scratch, without loading documents."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


_BUILD = """
import sys
from pathlib import Path
sys.path.insert(0, "/usr/lib/freecad/lib")
import FreeCAD as App
import Part, Sketcher
sys.path.insert(0, "/usr/share/freecad/Mod")
import PartDesign

for key, dims in (("Alpha", (80, 50, 12, 11, 8, 25, 16, 4)), ("Beta", (66, 42, 9, 27, 17, 19, 12, 3.25))):
    length, width, thickness, x, y, dx, dy, depth = dims
    doc = App.newDocument("Local" + key)
    body = doc.addObject("PartDesign::Body", "Piece" + key)
    stock = body.newObject("PartDesign::AdditiveBox", "Stock" + key)
    stock.Length, stock.Width, stock.Height = length, width, thickness
    stock.Placement = App.Placement(App.Vector(0, 0, -thickness), App.Rotation())
    doc.recompute()
    sketch = body.newObject("Sketcher::SketchObject", "Outline" + key)
    corners = [(x, y), (x + dx, y), (x + dx, y + dy), (x, y + dy)]
    for p, q in zip(corners, corners[1:] + corners[:1]):
        sketch.addGeometry(Part.LineSegment(App.Vector(*p, 0), App.Vector(*q, 0)), False)
    doc.recompute()
    pocket = body.newObject("PartDesign::Pocket", "Recess" + key)
    pocket.Profile = sketch
    pocket.Length = depth
    doc.recompute()
    assert pocket.Shape.isValid() and len(pocket.Shape.Solids) == 1
    doc.saveAs(str(Path(key + ".FCStd").resolve()))
    App.closeDocument(doc.Name)
"""


def make_documents(directory):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise ValueError("Use a fresh fixture directory")
    with TemporaryDirectory(dir=directory) as tmp:
        env = {"HOME": tmp, "TMPDIR": tmp, "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin",
               "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
        subprocess.run(["/usr/bin/python3", "-I", "-B", "-c", _BUILD], cwd=directory, env=env,
                       check=True, capture_output=True, timeout=45)
    return directory / "Alpha.FCStd", directory / "Beta.FCStd"

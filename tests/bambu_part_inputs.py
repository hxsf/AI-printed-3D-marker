"""Check two part-specific 3MF inputs without a slicer or a CAD installation."""
from contextlib import chdir
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from slicer import bambu_job as bambu


def tetrahedron(x, width, depth, height):
    a, b, c, d = (x, 0, 0), (x + width, 0, 0), (x, depth, 0), (x, 0, height)
    return [struct.pack("<12fH", 0, 0, 0, *u, *v, *w, 0)
            for u, v, w in [(a, c, b), (a, b, d), (a, d, c), (b, c, d)]]


def stl(facets):
    return struct.pack("<80sI", b"fixture", len(facets)) + b"".join(facets)


def main():
    parts = [tetrahedron(-10, 12, 8, 3), tetrahedron(80, 22, 16, 7)]
    whole = stl([face for pair in zip(*parts) for face in pair])
    plates = []
    for number, faces in enumerate(parts, 1):
        data = stl(faces)
        Path(f"plate_{number}.stl").write_bytes(data)
        plates.append({"part_id": f"part-{number}", "part_stl_sha256": bambu.sha(data),
                       "orientation": "upright" if number == 1 else "flipped_x", "center_mm": [100, 100]})
    job = {"approval": {"model_stl_sha256": bambu.sha(whole)}, "slice_id": "two-parts",
           "plan": {"plates": plates}}
    expected = bambu.input_project(job, bambu.load_meshes(job, whole))
    with ZipFile("input.3mf") as archive:
        model = ET.fromstring(archive.read("3D/3dmodel.model"))
    objects = model.findall("./{*}resources/{*}object")
    assert len(objects) == len(expected) == 2
    for plate, plan, obj, faces in zip(plates, expected, objects, parts):
        assert all(plan[key] == value for key, value in plate.items())
        points = [tuple(float(v.get(axis)) for axis in "xyz") for v in obj.findall(".//{*}vertex")]
        assert points == list(bambu.stl_mesh(stl(faces))[0])
        assert len(obj.findall(".//{*}triangle")) == plan["triangle_count"] == 4
    assert [p["bbox_mm"] for p in expected] == [[94, 96, 106, 104], [89, 92, 111, 108]]
    assert [p["height_mm"] for p in expected] == [3, 7]


if __name__ == "__main__":
    with TemporaryDirectory() as tmp, chdir(tmp):
        main()

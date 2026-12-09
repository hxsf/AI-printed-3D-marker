#!/usr/bin/env python3
"""Run the public unequal-height fixture and test the archive gate with real H2C output."""

import argparse
from contextlib import chdir
from hashlib import md5
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cad_samples.multipart_fixture.__main__ import build
from slicer import bambu_job as bambu


def mutate_xml(files, name, mutate):
    root = ET.fromstring(files[name])
    mutate(root)
    files[name] = ET.tostring(root, encoding="utf-8")


def second_item(root):
    return root.findall("./{*}build/{*}item")[1]


def modify_transform(root, index, value):
    item = second_item(root)
    transform = item.attrib["transform"].split()
    transform[index] = str(value)
    item.set("transform", " ".join(transform))


def substitute_vertex(root):
    # Leave the box extrema and triangle count alone.
    vertices = root.findall(".//{*}vertex")
    vertex = next(node for node in vertices if 12 < float(node.attrib["x"]) < 18)
    vertex.set("x", str(float(vertex.attrib["x"]) + 0.04))


def reverse_triangle(root):
    facet = root.find(".//{*}triangle")
    facet.attrib["v2"], facet.attrib["v3"] = facet.attrib["v3"], facet.attrib["v2"]


def misassign_plate(root):
    plate = root.findall("./plate")[1]
    instance = plate.find("./model_instance/metadata[@key='object_id']")
    instance.set("value", root.find("./plate/model_instance/metadata[@key='object_id']").attrib["value"])


def extend_past_bed(files):
    name = "Metadata/plate_2.json"
    receipt = json.loads(files[name])
    receipt["bbox_all"][0] = receipt["bbox_objects"][0]["bbox"][0] = -0.5
    files[name] = json.dumps(receipt).encode()


def export(files):
    with ZipFile("sliced.3mf", "w") as result:
        for name, content in files.items():
            result.writestr(name, content)


def exercise(directory, studio, profiles, output):
    fixture = directory / "fixture"
    build(fixture, base_height=4)
    job = {
        "slice_id": "public-multipart-asymmetric",
        "approval": {},
        "plan": {"enable_support": True, "plates": [
            {"center_mm": [100, 110], "orientation": "upright"},
            {"center_mm": [104, 130], "orientation": "flipped_x"},
        ]},
    }
    stl = (fixture / "fixture-v2/model.stl").read_bytes()
    job["approval"]["model_stl_sha256"] = bambu.sha(stl)
    mesh = bambu.stl_mesh(stl)
    (directory / "slice").mkdir()
    case_results = {}
    with chdir(directory / "slice"):
        Path("model.stl").write_bytes(stl)
        bambu.write_json("job.json", job)
        bambu.main(studio, profiles)
        observations = json.loads(Path("observations.json").read_bytes())
        correctly_placed = observations["plates"][1]
        assert correctly_placed["observed_model_bbox_mm"] == [84.5, 122.0, 123.5, 138.0]
        assert correctly_placed["observed_bbox_mm"][0] < 83
        assert correctly_placed["support_used"]
        expected = [json.loads(Path(f"plate_{number}-input.json").read_bytes())["placement"] for number in (1, 2)]
        marker = "; marker_slice_job=public-multipart-asymmetric"
        with ZipFile("sliced.3mf") as accepted:
            original = {name: accepted.read(name) for name in accepted.namelist()}
        gcode_path = Path("plate_2.gcode")
        model_path = "3D/3dmodel.model"
        component_path = "3D/Objects/object_2.model"

        def rejected(case, diagnostic, mutate):
            files = original.copy()
            try:
                mutate(files)
                export(files)
                bambu.capture(job, expected, marker, mesh)
            except ValueError as error:
                assert diagnostic in str(error), (case, error)
                case_results[case] = str(error)
            else:
                raise AssertionError(f"Validation accepted {case}")
            finally:
                gcode_path.write_bytes(original["Metadata/plate_2.gcode"])

        def wrong_gcode(files):
            moved = files["Metadata/plate_1.gcode"]
            gcode_path.write_bytes(moved)
            files["Metadata/plate_2.gcode"] = moved
            files["Metadata/plate_2.gcode.md5"] = md5(moved, usedforsecurity=False).hexdigest().encode()

        rejected("translated model", "vertices or placement differ",
                 lambda files: mutate_xml(files, model_path, lambda root: modify_transform(root, 9, 500.5)))
        rejected("wrong rotation", "effective orientation differs",
                 lambda files: mutate_xml(files, model_path, lambda root: modify_transform(root, 4, 1)))
        rejected("substituted mesh with same bounds", "vertices or placement differ",
                 lambda files: mutate_xml(files, component_path, substitute_vertex))
        rejected("wrong triangle winding", "triangles differ",
                 lambda files: mutate_xml(files, component_path, reverse_triangle))
        rejected("incorrect plate object", "repeats an exported object",
                 lambda files: mutate_xml(files, "Metadata/model_settings.config", misassign_plate))
        rejected("wrong plate G-code with matching checksums", "belongs to a different plate", wrong_gcode)
        rejected("first layer outside bed", "footprint is outside the H2C bed", extend_past_bed)
        export(original)
        assert bambu.capture(job, expected, marker, mesh) == observations
        for filename in ("job.json", "plate_1-input.json", "plate_2-input.json", "result.json"):
            shutil.copyfile(filename, output / filename)

    unsupported = directory / "without-support"
    unsupported.mkdir()
    with chdir(unsupported):
        job["slice_id"] += "-unsupported"
        job["plan"]["enable_support"] = False
        Path("model.stl").write_bytes(stl)
        bambu.write_json("job.json", job)
        try:
            bambu.main(studio, profiles)
        except ValueError as error:
            assert "floating geometry without support" in str(error), error
            case_results["real flipped model without support"] = str(error)
        else:
            raise AssertionError("Validation accepted unsupported floating geometry")
    upright = directory / "single-upright"
    upright.mkdir()
    with chdir(upright):
        job["slice_id"] = "public-multipart-asymmetric-upright"
        job["plan"]["plates"] = job["plan"]["plates"][:1]
        Path("model.stl").write_bytes(stl)
        bambu.write_json("job.json", job)
        bambu.main(studio, profiles)
        single, = json.loads(Path("observations.json").read_bytes())["plates"]
        assert single["support_used"] is False
        assert single["observed_model_bbox_mm"] == [80.5, 102.0, 119.5, 118.0]

    bambu.write_json(output / "placement.json", {
        "stl_sha256": bambu.sha(stl), "slicer": observations["slicer"],
        "plates": observations["plates"], "rejections": case_results, "single_upright": single,
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studio", required=True, type=Path)
    parser.add_argument("--profiles", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="marker-asymmetric-") as temporary:
        exercise(Path(temporary), args.studio.resolve(), args.profiles.resolve(), output)


if __name__ == "__main__":
    main()

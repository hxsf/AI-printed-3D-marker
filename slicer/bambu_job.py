"""Trusted, one-shot Bambu Studio adapter. The API supplies an empty private cwd."""
import hashlib
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile


PRESETS = {
    "machine": "Bambu Lab H2C 0.4 nozzle",
    "process": "0.20mm Standard @BBL H2C",
    "filament": "Bambu PETG Basic @BBL H2C 0.4 nozzle",
}
BED = "Textured PEI Plate"
# Bambu's H2C plate 2 is one printable width plus a 20% gap to the right.
PLATE_PITCH = 396
CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
REL = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, sort_keys=True, allow_nan=False) + "\n")


def verify(condition, message):
    if not condition:
        raise ValueError(message)


def metadata(parent, **fields):
    for key, value in fields.items():
        ET.SubElement(parent, "metadata", key=key, value=str(value))


def read_metadata(parent):
    return {entry.attrib["key"]: entry.attrib["value"] for entry in parent.findall("metadata") if "key" in entry.attrib}


def flatten(root, kind, name, sources, chain=()):
    verify(name not in chain and Path(name).name == name, "Invalid preset inheritance")
    file = root / kind / (name + ".json")
    data = file.read_bytes()
    sources[f"{kind}/{file.name}"] = sha(data)
    settings = json.loads(data)
    parent = settings.pop("inherits", "")
    return {**(flatten(root, kind, parent, sources, (*chain, name)) if parent else {}), **settings}


def stl_mesh(data):
    count = struct.unpack_from("<I", data, 80)[0] if len(data) >= 84 else 0
    if count and len(data) == 84 + 50 * count:
        points = (
            vertex
            for index in range(count)
            for vertex in struct.iter_unpack("<3f", data[96 + 50 * index:132 + 50 * index])
        )
    else:
        points = (
            tuple(map(float, words[1:]))
            for line in data.decode("ascii").splitlines()
            if (words := line.split()) and words[0] == "vertex"
        )
    vertices = {}
    indices = []
    for point in points:
        verify(len(point) == 3 and all(map(math.isfinite, point)), "Invalid mesh vertex")
        indices.append(vertices.setdefault(point, len(vertices)))
    verify(indices and len(indices) % 3 == 0, "Expected a nonempty triangulated STL")
    bounds = tuple(zip(*((min(axis), max(axis)) for axis in zip(*vertices))))
    return vertices, indices, bounds


def input_project(job, stl):
    vertices, indices, (lo, hi) = stl_mesh(stl)
    model = ET.Element("model", unit="millimeter", xmlns=CORE, attrib={"xmlns:BambuStudio": "http://schemas.bambulab.com/package/2021"})
    ET.SubElement(model, "metadata", name="BambuStudio:3mfVersion").text = "1"
    resources = ET.SubElement(model, "resources")
    build = ET.SubElement(model, "build")
    settings = ET.Element("config")
    expected = []
    for number, plate in enumerate(job["plan"]["plates"], 1):
        x, y = plate["center_mm"]
        width, depth, height = (upper - lower for lower, upper in zip(lo, hi))
        bbox = [x - width / 2, y - depth / 2, x + width / 2, y + depth / 2]
        verify(bbox[0] >= 0 and bbox[1] >= 0 and bbox[2] <= 330 and bbox[3] <= 320,
               f"Plate {number} geometry exceeds the H2C bed rectangle")
        flip = plate["orientation"] == "flipped_x"
        sign = -1 if flip else 1
        shift = [x - (lo[0] + hi[0]) / 2 + (number - 1) * PLATE_PITCH,
                 y - sign * (lo[1] + hi[1]) / 2, hi[2] if flip else -lo[2]]
        transform = [1, 0, 0, 0, sign, 0, 0, 0, sign, *shift]
        name = f"marker-{job['slice_id']}-plate-{number}"
        obj = ET.SubElement(resources, "object", id=str(number), type="model", name=name)
        mesh = ET.SubElement(obj, "mesh")
        verts = ET.SubElement(mesh, "vertices")
        for point in vertices:
            ET.SubElement(verts, "vertex", dict(zip("xyz", map(str, point))))
        faces = ET.SubElement(mesh, "triangles")
        for offset in range(0, len(indices), 3):
            ET.SubElement(faces, "triangle", dict(zip(("v1", "v2", "v3"), map(str, indices[offset:offset + 3]))))
        ET.SubElement(build, "item", objectid=str(number), printable="1",
                      transform=" ".join(map(str, transform)))
        item = ET.SubElement(settings, "plate")
        metadata(item, plater_id=number, plater_name=f"Plate {number}", locked="false")
        metadata(ET.SubElement(item, "model_instance"), object_id=number, instance_id=0, identify_id=20 + number)
        expected.append({"plate": number, **plate, "object_name": name, "transform": transform,
                         "triangle_count": len(indices) // 3, "bbox_mm": bbox, "height_mm": height})

    with zipfile.ZipFile("input.3mf", "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml",
                         '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                         '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
                         '</Types>')
        archive.writestr("_rels/.rels",
                         '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                         f'<Relationship Target="/3D/3dmodel.model" Id="rel1" Type="{REL}"/></Relationships>')
        archive.writestr("3D/3dmodel.model", ET.tostring(model, encoding="utf-8"))
        archive.writestr("Metadata/model_settings.config", ET.tostring(settings, encoding="utf-8"))
    return expected


def metric(value, source):
    valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
    return {"value": value if valid else None, "status": "reported" if valid else "unavailable",
            "source": source}


def packed_metric(packed, key):
    try:
        value = float(packed.get(key, "nan"))
    except (TypeError, ValueError):
        value = None
    return metric(value, f"slice-info.xml:plate/metadata[@key='{key}']")


def reconcile(number, field, primary, packed, tolerance):
    if primary["value"] is None:
        return packed
    if packed["value"] is not None:
        verify(abs(primary["value"] - packed["value"]) <= tolerance,
               f"Plate {number} {field} reports disagree")
    return primary


def estimates(number, reported, packed):
    time = reconcile(number, "time",
                     metric(reported.get("total_predication"), "result.json:sliced_plates[].total_predication"),
                     packed_metric(packed, "prediction"), 1)
    weights = [f.get("total_used_g") for f in reported.get("filaments", [])]
    valid_weights = weights and all(type(value) in (int, float) and math.isfinite(value) and value >= 0
                                    for value in weights)
    material = reconcile(number, "material",
                         metric(sum(weights) if valid_weights else None,
                                "result.json:sum(sliced_plates[].filaments[].total_used_g)"),
                         packed_metric(packed, "weight"), 0.02)
    support_used = {"true": True, "false": False}.get(packed.get("support_used"))
    support_source = "slice-info.xml:plate/metadata[@key='support_used']"
    return {
        "estimated_seconds": time,
        "total_filament_g": material,
        "support_used": support_used,
        "support_used_source": support_source,
        "support_filament_g": metric(0 if support_used is False else None,
                                     support_source if support_used is False else
                                     "slice-info.xml/result.json: no verified support-only mass"),
        "warning": reported.get("warning_message"),
    }


def capture(job, expected, marker):
    report = json.loads(Path("result.json").read_bytes())
    verify(report.get("return_code") == 0, "Slicer report does not attest success")
    reports = {entry["id"]: entry for entry in report["sliced_plates"]}
    plate_numbers = set(range(1, len(expected) + 1))
    verify(len(report["sliced_plates"]) == len(expected) and reports.keys() == plate_numbers,
           "Report does not contain exactly the requested plates")
    with zipfile.ZipFile("sliced.3mf") as archive:
        names = archive.namelist()
        verify(len(set(names)) == len(names) and archive.testzip() is None, "Invalid sliced 3MF ZIP")
        verify({name for name in names if name.endswith(".gcode")} ==
               {f"Metadata/plate_{number}.gcode" for number in plate_numbers}, "Unexpected 3MF G-code inventory")
        effective = archive.read("Metadata/project_settings.config")
        conf = json.loads(effective)
        verify(conf["printer_settings_id"] == PRESETS["machine"]
               and conf["print_settings_id"] == PRESETS["process"]
               and conf["filament_settings_id"] == [PRESETS["filament"]]
               and conf["filament_type"] == ["PETG"] and conf["nozzle_diameter"] == ["0.4", "0.4"]
               and float(conf["layer_height"]) == 0.2 and conf["curr_bed_type"] == BED
               and conf["enable_support"] == str(int(job["plan"]["enable_support"]))
               and marker in conf["machine_start_gcode"].splitlines(),
               "Exported configuration differs from the selected inputs")
        Path("effective-config.json").write_bytes(effective)
        packed = archive.read("Metadata/slice_info.config")
        Path("slice-info.xml").write_bytes(packed)
        model_settings = archive.read("Metadata/model_settings.config")
        Path("model-settings.xml").write_bytes(model_settings)
        root = ET.fromstring(packed)
        version = root.find("./header/header_item[@key='X-BBL-Client-Version']").attrib["value"]
        verify(bool(version), "Missing Bambu Studio version")
        xml_plates = root.findall("plate")
        packed_plates = {int(read_metadata(plate)["index"]): plate for plate in xml_plates}
        verify(len(xml_plates) == len(expected) and packed_plates.keys() == plate_numbers,
               "3MF slice metadata does not contain the requested plates")
        layout = ET.fromstring(model_settings)
        layout_plates = {int(read_metadata(item)["plater_id"]): item for item in layout.findall("plate")}
        layout_names = {item.attrib["id"]: read_metadata(item)["name"] for item in layout.findall("object")}
        verify(len(layout.findall("plate")) == len(expected) and layout_plates.keys() == plate_numbers,
               "3MF model metadata does not contain the requested plates")
        model = ET.fromstring(archive.read("3D/3dmodel.model"))
        items = {item.attrib["objectid"]: item for item in model.findall(f"./{{{CORE}}}build/{{{CORE}}}item")}
        plates = []
        for plan in expected:
            number, object_name = plan["plate"], plan["object_name"]
            reported, xml_plate, layout_plate = reports[number], packed_plates[number], layout_plates[number]
            object_keys = [read_metadata(item)["object_id"] for item in layout_plate.findall("model_instance")]
            observed = [(obj["name"], obj["triangle_count"]) for obj in reported["objects"]]
            verify(observed == [(object_name, plan["triangle_count"])]
                   and [layout_names[key] for key in object_keys] == [object_name]
                   and [(obj.attrib["name"], obj.attrib.get("skipped")) for obj in xml_plate.findall("object")] ==
                   [(object_name, "false")] and read_metadata(xml_plate).get("outside") == "false",
                   f"Plate {number} geometry does not match the frozen plan")
            item = items[object_keys[0]]
            transform = [float(value) for value in item.attrib["transform"].split()]
            verify(len(transform) == 12 and item.attrib["printable"] == "1"
                   and all(abs(a - b) < 1e-5 for a, b in zip(transform[:9], plan["transform"][:9])),
                   f"Plate {number} effective orientation differs from the requested placement")
            plate_path = f"Metadata/plate_{number}.json"
            placement = archive.read(plate_path)
            placed = json.loads(placement)["bbox_objects"]
            observed_bbox = placed[0]["bbox"] if len(placed) == 1 else []
            verify(len(observed_bbox) == 4 and placed[0]["name"] == object_name and
                   all(abs(a - b) < 0.03 for a, b in zip(observed_bbox, plan["bbox_mm"])),
                   f"Plate {number} effective XY differs from the requested placement")
            Path(f"plate_{number}.json").write_bytes(placement)

            name = f"plate_{number}.gcode"
            gcode = Path(name).read_bytes()
            verify(read_metadata(layout_plate).get("gcode_file") == f"Metadata/{name}"
                   and gcode == archive.read(f"Metadata/{name}")
                   and hashlib.md5(gcode, usedforsecurity=False).hexdigest().lower() ==
                   archive.read(f"Metadata/{name}.md5").decode().strip().lower(),
                   f"Plate {number} loose, packaged or MD5 G-code differs")
            # Require the marker emitted by the actual start template, outside
            # the slicer's commented configuration dump.
            verify(("\n" + marker + "\n").encode() in gcode
                   and f"; BambuStudio {version}".encode() in gcode[:256],
                   f"Plate {number} G-code is missing this invocation's marker or version")
            plates.append({**plan, "observed_bbox_mm": observed_bbox, "observed_build_transform": transform,
                           "gcode_artifact": name,
                           "input_artifact": f"plate_{number}-input.json",
                           "placement_artifact": f"plate_{number}.json",
                           **estimates(number, reported, read_metadata(xml_plate))})
        return {"slicer": {"name": "Bambu Studio", "version": version}, "plates": plates}


def check_runtime(studio, profiles):
    """Exercise the same CLI and check inheritance before enabling the server."""
    for kind, name in PRESETS.items():
        try:
            flatten(Path(profiles), kind, name, {})
        except (OSError, ValueError, TypeError, RecursionError) as error:
            raise ValueError(f"Cannot resolve {kind} preset {name} in {profiles}: {error}") from error
    env = {key: value for key, value in os.environ.items() if key not in ("DISPLAY", "WAYLAND_DISPLAY")}
    with tempfile.TemporaryDirectory(prefix="marker-bambu-check-") as tmp:
        env.update({"LC_ALL": "C", "XDG_CONFIG_HOME": tmp, "XDG_CACHE_HOME": tmp, "XDG_RUNTIME_DIR": tmp})
        command = subprocess.run([studio, "--help"], cwd=tmp, env=env, timeout=20,
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True)
        version = next((line for line in command.stdout.splitlines() if line.startswith("BambuStudio-")), "")
        verify(command.returncode == 0 and version and "--slice" in command.stdout and "--export-3mf" in command.stdout,
               f"Bambu Studio CLI at {studio} did not report slicing support: {command.stderr.strip()}")
        print(version.rstrip(":"))


def main(studio, profiles):
    job = json.loads(Path("job.json").read_bytes())
    stl = Path("model.stl").read_bytes()
    verify(sha(stl) == job["approval"]["model_stl_sha256"], "Frozen STL digest differs")
    sources = {}
    prepared = {kind: flatten(Path(profiles), kind, name, sources) for kind, name in PRESETS.items()}
    verify(prepared["machine"]["printable_area"] == ["0x0", "330x0", "330x320", "0x320"],
           "Installed H2C plate geometry differs from the adapter")
    marker = f"; marker_slice_job={job['slice_id']}"
    prepared["machine"]["machine_start_gcode"] += "\n" + marker + "\n"
    prepared["process"]["curr_bed_type"] = BED
    prepared["process"]["enable_support"] = str(int(job["plan"]["enable_support"]))
    for kind, profile in prepared.items():
        write_json(f"{kind}.json", profile)
    write_json("preset-sources.json", {"resolved_presets": PRESETS, "source_file_sha256": sources})
    expected = input_project(job, stl)
    inputs = {name: sha(Path(name).read_bytes()) for name in
              ("machine.json", "process.json", "filament.json", "input.3mf", "preset-sources.json")}
    for plate in expected:
        number = plate["plate"]
        write_json(f"plate_{number}-input.json",
                   {"slice_id": job["slice_id"], "approval": job["approval"],
                    "input_sha256": inputs, "placement": plate})
    data = Path.cwd()
    for name in ("xdg-config", "xdg-cache", "xdg-runtime", "bambu-data"):
        (data / name).mkdir(mode=0o700)
    env = {key: value for key, value in os.environ.items() if key not in ("DISPLAY", "WAYLAND_DISPLAY")}
    env.update({"LC_ALL": "C", "XDG_CONFIG_HOME": str(data / "xdg-config"),
                "XDG_CACHE_HOME": str(data / "xdg-cache"), "XDG_RUNTIME_DIR": str(data / "xdg-runtime")})
    subprocess.run([studio, "--datadir", str(data / "bambu-data"),
                    "--load-settings", "machine.json;process.json", "--load-filaments", "filament.json",
                    "--arrange", "0", "--orient", "0",
                    "--slice", "0", "--outputdir", str(data), "--export-3mf", "sliced.3mf", "input.3mf"],
                   check=True, timeout=150, env=env)
    verify(all(sha(Path(name).read_bytes()) == digest for name, digest in inputs.items()),
           "A prepared project or preset changed during slicing")
    write_json("observations.json", capture(job, expected, marker))


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--check"]:
            check_runtime(*sys.argv[2:])
        else:
            main(*sys.argv[1:])
    except (ValueError, TypeError, OSError, KeyError, zipfile.BadZipFile, ET.ParseError, subprocess.SubprocessError) as error:
        print(f"Slice unpublished: {error}", file=sys.stderr)
        sys.exit(1)

"""Trusted, one-shot Bambu Studio adapter. The API supplies an empty private cwd."""
from collections import Counter, defaultdict
import hashlib
from itertools import product
import json
import math
import os
import re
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
PRODUCTION = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
IDENTITY = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]
MESH_TOLERANCE_MM = 0.0001
PLACEMENT_TOLERANCE_MM = 0.03
NEIGHBORS = tuple(product((-1, 0, 1), repeat=3))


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


def binary_triangle_count(data):
    count = struct.unpack_from("<I", data, 80)[0] if len(data) >= 84 else 0
    return count if len(data) == 84 + 50 * count else 0


def stl_mesh(data):
    count = binary_triangle_count(data)
    if count:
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


def load_meshes(job, stl):
    verify(sha(stl) == job["approval"]["model_stl_sha256"], "Frozen STL digest differs")
    plates = job["plan"]["plates"]
    if not any("part_id" in p or "part_stl_sha256" in p for p in plates):
        return stl_mesh(stl)

    # The API binds each ID to its indexed triangles and digest. Check the
    # exact ordered records against the approved binary STL in a single scan.
    total = binary_triangle_count(stl)
    bound = {}
    meshes = {}
    for number, plate in enumerate(plates, 1):
        part, digest = plate.get("part_id"), plate.get("part_stl_sha256")
        verify(isinstance(part, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", part)
               and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
               and bound.setdefault(part, digest) == digest,
               f"Plate {number} has an incomplete or inconsistent part binding")
        path = Path(f"plate_{number}.stl")
        verify(not path.is_symlink() and path.is_file() and path.stat().st_size < len(stl),
               f"Plate {number} requires a separate part STL")
        data = path.read_bytes()
        verify(sha(data) == digest and data[:80] == stl[:80] and 0 < binary_triangle_count(data) < total,
               f"Plate {number} part STL differs from the frozen input")
        cursor = 84
        for offset in range(84, len(stl), 50):
            if stl[offset:offset + 50] == data[cursor:cursor + 50]:
                cursor += 50
                if cursor == len(data):
                    break
        verify(cursor == len(data), f"Plate {number} is not an ordered subset of the approved STL")
        meshes[number, part, digest] = stl_mesh(data)
    return meshes


def plate_mesh(mesh, number, plate):
    if not isinstance(mesh, dict):
        verify("part_id" not in plate and "part_stl_sha256" not in plate,
               f"Plate {number} cannot use the whole STL for a part")
        return mesh
    key = (number, plate.get("part_id"), plate.get("part_stl_sha256"))
    verify(key in mesh, f"Plate {number} part binding differs from the prepared mesh")
    return mesh[key]


def input_project(job, mesh):
    model = ET.Element("model", unit="millimeter", xmlns=CORE, attrib={"xmlns:BambuStudio": "http://schemas.bambulab.com/package/2021"})
    ET.SubElement(model, "metadata", name="BambuStudio:3mfVersion").text = "1"
    resources = ET.SubElement(model, "resources")
    build = ET.SubElement(model, "build")
    settings = ET.Element("config")
    expected = []
    for number, plate in enumerate(job["plan"]["plates"], 1):
        vertices, indices, (lo, hi) = plate_mesh(mesh, number, plate)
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
        surface = ET.SubElement(obj, "mesh")
        verts = ET.SubElement(surface, "vertices")
        for point in vertices:
            ET.SubElement(verts, "vertex", dict(zip("xyz", map(str, point))))
        faces = ET.SubElement(surface, "triangles")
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


def indexed(records, key):
    result = {key(record): record for record in records}
    verify(len(result) == len(records), "Duplicate plate, object or build item")
    return result


def contains_footprint(bbox):
    return (isinstance(bbox, list) and len(bbox) == 4
            and all(type(value) in (int, float) and math.isfinite(value) for value in bbox)
            and -MESH_TOLERANCE_MM <= bbox[0] < bbox[2] <= 330 + MESH_TOLERANCE_MM
            and -MESH_TOLERANCE_MM <= bbox[1] < bbox[3] <= 320 + MESH_TOLERANCE_MM)


def transform_point(point, transform):
    return tuple(sum(point[axis] * transform[3 * axis + output] for axis in range(3))
                 + transform[9 + output] for output in range(3))


def mesh_cell(point):
    return tuple(math.floor(value / MESH_TOLERANCE_MM) for value in point)


def oriented_triangle(indices):
    a, b, c = indices
    return min((a, b, c), (b, c, a), (c, a, b))


def check_exported_mesh(archive, wrapper, item, plan, mesh):
    number = plan["plate"]
    verify(item.attrib.get("printable") == "1", f"Plate {number} object is not printable")
    transform = list(map(float, item.attrib["transform"].split()))
    verify(len(transform) == 12 and all(map(math.isfinite, transform))
           and all(abs(a - b) < 1e-5 for a, b in zip(transform[:9], plan["transform"][:9])),
           f"Plate {number} effective orientation differs from the requested placement")

    components = wrapper.findall(f"./{{{CORE}}}components/{{{CORE}}}component")
    verify(len(components) == 1 and wrapper.find(f"{{{CORE}}}mesh") is None,
           f"Plate {number} must have exactly one exported mesh component")
    component = components[0]
    path = component.attrib[f"{{{PRODUCTION}}}path"]
    verify(re.fullmatch(r"/3D/Objects/object_[0-9]+\.model", path)
           and list(map(float, component.get("transform", "").split())) == IDENTITY,
           f"Plate {number} has an unsupported exported component transform or path")
    document = ET.fromstring(archive.read(path[1:]))
    objects = document.findall(f"./{{{CORE}}}resources/{{{CORE}}}object")
    verify(document.get("unit") == "millimeter" and len(objects) == 1
           and objects[0].get("id") == component.get("objectid")
           and objects[0].find(f"{{{CORE}}}components") is None,
           f"Plate {number} exported mesh object differs from the frozen plan")
    surface = objects[0].find(f"{{{CORE}}}mesh")
    verify(surface is not None, f"Plate {number} exported mesh is missing")

    source_vertices, source_indices, _ = mesh
    expected_points = [transform_point(point, plan["transform"]) for point in source_vertices]
    cells = defaultdict(list)
    for index, point in enumerate(expected_points):
        cells[mesh_cell(point)].append(index)
    vertices = surface.findall(f"./{{{CORE}}}vertices/{{{CORE}}}vertex")
    verify(len(vertices) == len(source_vertices), f"Plate {number} exported mesh vertex count differs")
    observed_points = []
    vertex_map = []
    for vertex in vertices:
        point = transform_point(tuple(float(vertex.attrib[axis]) for axis in "xyz"), transform)
        verify(all(map(math.isfinite, point)), f"Plate {number} exported mesh coordinates are invalid")
        observed_points.append(point)
        cell = mesh_cell(point)
        # Match by transformed position to allow a different XML vertex order.
        candidates = (index for offset in NEIGHBORS
                      for index in cells.get(tuple(a + b for a, b in zip(cell, offset)), ()))
        index = min(candidates, key=lambda i: math.dist(point, expected_points[i]), default=None)
        verify(index is not None and math.dist(point, expected_points[index]) <= MESH_TOLERANCE_MM,
               f"Plate {number} exported mesh vertices or placement differ from the frozen plan")
        vertex_map.append(index)
    verify(len(set(vertex_map)) == len(expected_points),
           f"Plate {number} exported mesh does not cover the frozen vertices")

    facets = surface.findall(f"./{{{CORE}}}triangles/{{{CORE}}}triangle")
    verify(len(facets) == plan["triangle_count"], f"Plate {number} exported triangle count differs")
    actual = Counter()
    for facet in facets:
        corners = [int(facet.attrib[name]) for name in ("v1", "v2", "v3")]
        verify(all(0 <= index < len(vertex_map) for index in corners),
               f"Plate {number} exported triangle indexes are invalid")
        actual[oriented_triangle(vertex_map[index] for index in corners)] += 1
    expected = Counter(oriented_triangle(corners) for corners in zip(
        source_indices[0::3], source_indices[1::3], source_indices[2::3], strict=True))
    verify(actual == expected, f"Plate {number} exported mesh triangles differ from the frozen plan")

    x, y, z = zip(*observed_points)
    pitch = (number - 1) * PLATE_PITCH
    bounds = [min(x) - pitch, min(y), max(x) - pitch, max(y)]
    verify(contains_footprint(bounds) and abs(min(z)) <= MESH_TOLERANCE_MM,
           f"Plate {number} exported model is outside the H2C bed")
    return transform, bounds


def check_report_bounds(reported, plan, model_bbox):
    bbox = reported["bbox"]
    x, y, z, width, depth, height = (bbox[key] for key in ("x", "y", "z", "width", "depth", "height"))
    verify(all(type(value) in (int, float) and math.isfinite(value)
               for value in (x, y, z, width, depth, height)),
           f"Plate {plan['plate']} report model bounds are invalid")
    x -= (plan["plate"] - 1) * PLATE_PITCH
    actual = [x, y, x + width, y + depth, z, height]
    expected = [*model_bbox, 0, plan["height_mm"]]
    verify(all(abs(a - b) < PLACEMENT_TOLERANCE_MM for a, b in zip(actual, expected)),
           f"Plate {plan['plate']} report model bounds differ from the verified export")


def capture(job, expected, marker, mesh):
    report = json.loads(Path("result.json").read_bytes())
    verify(report.get("return_code") == 0, "Slicer report does not attest success")
    reports = indexed(report["sliced_plates"], lambda entry: entry["id"])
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
        packed_plates = indexed(xml_plates, lambda plate: int(read_metadata(plate)["index"]))
        verify(len(xml_plates) == len(expected) and packed_plates.keys() == plate_numbers,
               "3MF slice metadata does not contain the requested plates")
        layout = ET.fromstring(model_settings)
        layout_plates = indexed(layout.findall("plate"), lambda plate: int(read_metadata(plate)["plater_id"]))
        layout_objects = indexed(layout.findall("object"), lambda obj: obj.attrib["id"])
        verify(len(layout.findall("plate")) == len(expected) and layout_plates.keys() == plate_numbers,
               "3MF model metadata does not contain the requested plates")
        model = ET.fromstring(archive.read("3D/3dmodel.model"))
        items = indexed(model.findall(f"./{{{CORE}}}build/{{{CORE}}}item"), lambda item: item.attrib["objectid"])
        objects = indexed(model.findall(f"./{{{CORE}}}resources/{{{CORE}}}object"), lambda obj: obj.attrib["id"])
        verify(model.get("unit") == "millimeter" and items.keys() == objects.keys() == layout_objects.keys()
               and len(items) == len(expected), "Unexpected exported 3MF object inventory")
        plates = []
        used = set()
        for plan in expected:
            number, object_name = plan["plate"], plan["object_name"]
            reported, xml_plate, layout_plate = reports[number], packed_plates[number], layout_plates[number]
            instances = [read_metadata(item) for item in layout_plate.findall("model_instance")]
            identify_id = str(20 + number)
            verify(len(instances) == 1 and instances[0]["instance_id"] == "0"
                   and instances[0]["identify_id"] == identify_id,
                   f"Plate {number} does not contain its expected build instance")
            key = instances[0]["object_id"]
            verify(key not in used, f"Plate {number} repeats an exported object assigned to another plate")
            used.add(key)
            packed_meta = read_metadata(xml_plate)
            observed = [(obj["name"], obj["triangle_count"]) for obj in reported["objects"]]
            verify(observed == [(object_name, plan["triangle_count"])]
                   and read_metadata(layout_objects[key])["name"] == object_name
                   and [(obj.get("identify_id"), obj.get("name"), obj.get("skipped"))
                        for obj in xml_plate.findall("object")] == [(identify_id, object_name, "false")]
                   and packed_meta.get("outside") == "false",
                   f"Plate {number} geometry does not match the frozen plan")
            transform, model_bbox = check_exported_mesh(
                archive, objects[key], items[key], plan, plate_mesh(mesh, number, plan))
            check_report_bounds(reported["objects"][0], plan, model_bbox)
            plate_path = f"Metadata/plate_{number}.json"
            placement = archive.read(plate_path)
            first_layer = json.loads(placement)
            placed = first_layer["bbox_objects"]
            observed_bbox = placed[0]["bbox"] if len(placed) == 1 else []
            # This is a first-layer footprint, which can include support beyond the
            # model or omit a suspended part. The exported mesh proves placement.
            verify(len(placed) == 1 and placed[0]["name"] == object_name,
                   f"Plate {number} first-layer footprint belongs to an unexpected object")
            whole_footprint = first_layer["bbox_all"]
            verify(contains_footprint(observed_bbox) and contains_footprint(whole_footprint)
                   and all(abs(a - b) <= MESH_TOLERANCE_MM for a, b in zip(whole_footprint, observed_bbox)),
                   f"Plate {number} first-layer footprint is outside the H2C bed or inconsistent")
            # Keep rejecting incomplete first-layer geometry when Studio reports
            # an unsupported feature and actually emitted no support.
            warning = (reported.get("warning_message") or "").lower()
            if packed_meta.get("support_used") != "true" and "enable support generation" in warning:
                verify(all(abs(a - b) < PLACEMENT_TOLERANCE_MM for a, b in zip(observed_bbox, model_bbox)),
                       f"Plate {number} has floating geometry without support. Enable support or use upright placement.")
            Path(f"plate_{number}.json").write_bytes(placement)

            name = f"plate_{number}.gcode"
            gcode = Path(name).read_bytes()
            verify(read_metadata(layout_plate).get("gcode_file") == f"Metadata/{name}"
                   and gcode == archive.read(f"Metadata/{name}")
                   and hashlib.md5(gcode, usedforsecurity=False).hexdigest().lower() ==
                   archive.read(f"Metadata/{name}.md5").decode().strip().lower(),
                   f"Plate {number} loose, packaged or MD5 G-code differs")
            object_ids = set(re.findall(rb"^; OBJECT_ID: (\d+)\r?$", gcode, re.MULTILINE))
            verify(object_ids == {identify_id.encode()}, f"Plate {number} G-code belongs to a different plate")
            # Require the marker emitted by the actual start template, outside
            # the slicer's commented configuration dump.
            verify(("\n" + marker + "\n").encode() in gcode
                   and f"; BambuStudio {version}".encode() in gcode[:256],
                   f"Plate {number} G-code is missing this invocation's marker or version")
            plates.append({**plan, "observed_bbox_mm": observed_bbox, "observed_model_bbox_mm": model_bbox,
                           "observed_build_transform": transform,
                           "gcode_artifact": name,
                           "input_artifact": f"plate_{number}-input.json",
                           "placement_artifact": f"plate_{number}.json",
                           **estimates(number, reported, packed_meta)})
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
    mesh = load_meshes(job, Path("model.stl").read_bytes())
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
    expected = input_project(job, mesh)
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
    write_json("observations.json", capture(job, expected, marker, mesh))


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--check"]:
            check_runtime(*sys.argv[2:])
        else:
            main(*sys.argv[1:])
    except (ValueError, TypeError, OSError, KeyError, zipfile.BadZipFile, ET.ParseError, subprocess.SubprocessError) as error:
        print(f"Slice unpublished: {error}", file=sys.stderr)
        sys.exit(1)

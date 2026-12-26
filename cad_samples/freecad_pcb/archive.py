"""Bridge one trusted FCStd fixture to the existing CAD snapshot and review tools."""

from copy import deepcopy
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

import cadquery as cq

from ..generate import artifacts, compare_parts, export_step
from ..mesh import export_meshes
from ..model import bbox, describe
from ..review.references import indexed_reference
from ..review.section import section
from ..snapshot import digest, load_snapshot, part_ids_for_shape, write_json

MODEL = Path(__file__).with_name("model.py").resolve()
R1_MODEL = MODEL.parents[1] / "selected_drivers" / "r1_model.py"
R1_PARTS = ["base", "left", "right"]
PARTDESIGN_UID = "public-freecad-partdesign"
PARTS = ["Board", "Panel", "Housing"]
MOVING = ("Board", "KnobHole", "Recess", "Stop")
PROFILE = {"id": "public-harness-v1", "axis": "+X", "sweep_size_mm": [18, 6, 6],
           "axis_yz_mm": [13, 12], "minimum_gap_mm": 1}
EPS = 1e-7


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def native(snapshot, x, parent, old, expected_old_mm, *, r1=False):
    # No caller-selected path, environment, program, Python expression or document.
    parameter = "left_height_mm" if r1 else "board_x_mm"
    with TemporaryDirectory(dir=snapshot.parent) as workspace:
        work = Path(workspace)
        if parent:
            copy = work / "parent.FCStd"
            shutil.copyfile(parent / "model.FCStd", copy)
            if digest(copy) != old["fcstd_sha256"]:
                raise ValueError("Native parent changed before recompute")
        job = {parameter: x, "expected_old_mm": expected_old_mm}
        subprocess.run(["/usr/bin/python3", "-I", str(R1_MODEL if r1 else MODEL)], cwd=work, check=True,
                       input=json.dumps(job, allow_nan=False), text=True, capture_output=True, timeout=30,
                       env={"HOME": workspace, "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"})
        for name in ("model.FCStd", "model.brep", "readback.json"):
            (work / name).rename(snapshot / name)
    readback = json.loads((snapshot / "readback.json").read_text())
    if (readback["parts"] != (R1_PARTS if r1 else PARTS) or readback[parameter] != x
            or (not r1 and set(readback["expressions"]) != set(MOVING))):
        raise ValueError("Native readback differs from the requested layout")
    return readback


def geometry_index(shape, output, identity, *, parts=PARTS):
    owners = part_ids_for_shape(shape, parts)
    mesh = export_meshes(shape, output, identity, part_ids=owners)
    index = {"schema": "cad-geometry-index/v1", "identity": identity,
             "units": "mm", "coordinate_system": "right-handed CAD XYZ"}
    if parts != [identity["part_id"]]:
        index["parts"] = parts
    for kind, elements in (("face", shape.Faces()), ("edge", shape.Edges())):
        rows = []
        for ordinal, element in enumerate(elements, 1):
            name = f"{kind}-{ordinal:04d}"
            ref = {**identity, "part_id": owners[name], "kind": kind, "element_id": name}
            rows.append({"element_id": name, "ordinal": ordinal, "reference": ref,
                         "description": describe(element, kind), **mesh[kind + "s"][name]})
        index[kind + "s"] = rows
    write_json(output / "geometry-index.json", index)
    return index


def selections(shape, index, x):
    # These six semantic sites belong only to this fixture. Resolve each on the
    # actual final solid, including the recess floor and cylindrical bore walls.
    sites = {
        "Board": ("Board", "PLANE", (x, 13, 12.6), (0, 0, 0)),
        "KnobHole": ("Panel", "CYLINDER", (x, 1, 10), (2.5, 0, 0)),
        "Recess": ("Panel", "PLANE", (x + 5.5, 1, 8.5), (0, 0, 0)),
        "Stop": ("Panel", "PLANE", (x - 6, 4, 9), (0, 0, 0)),
        "Housing": ("Housing", "PLANE", (0, 14.5, 10), (0, 0, 0)),
        "CableOpening": ("Housing", "CYLINDER", (45, 13, 12), (0, 3, 0)),
    }
    faces = list(zip(index["faces"], shape.Faces(), strict=True))
    result = {}
    for feature, (part, kind, centre, offset) in sites.items():
        matches = [(entry, face) for entry, face in faces
                   if entry["reference"]["part_id"] == part and face.geomType() == kind
                   and math.dist(face.Center().toTuple(), centre) < EPS]
        if len(matches) != 1:
            raise ValueError(f"Missing or ambiguous public feature: {feature}")
        entry, face = matches[0]
        anchor = [round(c + d, 8) for c, d in zip(face.Center(), offset, strict=True)]
        if face.distance(cq.Vertex.makeVertex(*anchor)) > EPS:
            raise ValueError("Public anchor is off the indexed face")
        result[feature] = {"feature": feature, "reference": entry["reference"], "anchor_mm": anchor}
    return result


def clearance(shape):
    board, panel, housing = shape.Solids()
    x = board.BoundingBox().xmax
    y, z = PROFILE["axis_yz_mm"]
    length, width, height = PROFILE["sweep_size_mm"]
    sweep = cq.Solid.makeBox(length, width, height, (x, y - width / 2, z - height / 2))
    obstacles = cq.Compound.makeCompound([panel, housing])
    overlap = obstacles.intersect(sweep).Volume()
    gap = obstacles.distance(sweep)
    return {"basis": deepcopy(PROFILE), "sweep_bbox_mm": bbox(sweep), "overlap_mm3": overlap,
            "gap_mm": gap, "passes": overlap < EPS and gap + EPS >= PROFILE["minimum_gap_mm"]}


def pin(snapshot):
    manifest = json.loads((snapshot / "manifest.json").read_text())
    return {"identity": manifest["identity"], "manifest_sha256": digest(snapshot / "manifest.json"),
            "fcstd_sha256": manifest["artifacts"]["model.FCStd"]["sha256"]}


def verify_files(snapshot, version):
    """Check a pinned package without opening any CAD files on an idempotent replay."""
    snapshot = snapshot.absolute()
    if digest(snapshot / "manifest.json") != version["manifest_sha256"]:
        raise ValueError("The selected source version changed")
    manifest = json.loads((snapshot / "manifest.json").read_text())
    entries = manifest["artifacts"]
    if (manifest["identity"] != version["identity"]
            or entries["model.FCStd"]["sha256"] != version["fcstd_sha256"]
            or entries["model.brep"]["sha256"] != version["identity"]["geometry_sha256"]):
        raise ValueError("Source identity mismatch")
    for name, item in entries.items():
        path = snapshot / name
        if (not path.is_relative_to(snapshot) or path.resolve(strict=True) != path
                or path.stat().st_size != item["bytes"] or digest(path) != item["sha256"]):
            raise ValueError("Snapshot bytes changed")
    source = snapshot.parent / "source"
    inventory = json.loads((source / "inventory.json").read_text())
    if (fingerprint(inventory) != manifest["source"]["sha256"]
            or {p.name for p in source.iterdir()} != set(inventory) | {"inventory.json"}
            or any(digest(source / name) != entry["sha256"] for name, entry in inventory.items())):
        raise ValueError("Source inventory changed")


def frozen(snapshot, version, *, binding=None):
    verify_files(snapshot, version)
    manifest, index, shape = load_snapshot(snapshot)
    identity = version["identity"]
    rect = identity["version"] in ("rect-pocket-v1", "rect-pocket-v2")
    if binding is not None and not rect:
        raise ValueError("Unexpected selected-document binding")
    if rect:
        # A pinned archive can be checked read-only. Trial admission separately
        # requires the exact retained producer, its original pin and its binding.
        from ..selected_drivers.rect import check_archive
        check_archive(snapshot, version, manifest, index, shape, binding)
    if rect or identity["model_uid"] == PARTDESIGN_UID:
        # load_snapshot checks single-solid ownership. Also bind every original
        # ordinal and its description to this exact version of Body.
        if "parts" in index or identity["part_id"] != "Body":
            raise ValueError("Expected the single PartDesign Body")
        for kind, elements in (("face", shape.Faces()), ("edge", shape.Edges())):
            for i, (row, element) in enumerate(zip(index[kind + "s"], elements, strict=True), 1):
                indexed_reference(row, element, identity, kind, i)
        return manifest, index, shape
    parts = R1_PARTS if identity["model_uid"] == "public-review-fixture-r1" else PARTS
    if index["parts"] != parts:
        raise ValueError("Unexpected public part inventory")
    return manifest, index, shape


def prepare_snapshot(root, value, parent, old, expected_old_mm, *, r1=False):
    source, snapshot = root / "source", root / "snapshot"
    source.mkdir(parents=True)
    snapshot.mkdir()
    readback = native(snapshot, value, parent, old, expected_old_mm, r1=r1)
    name = "left_height_mm" if r1 else "board_x_mm"
    parameters = {"units": "mm", name: readback[name]}
    shutil.copyfile(R1_MODEL if r1 else MODEL, source / "model.py")
    write_json(source / "layout.json", parameters)
    inventory = artifacts(source)
    write_json(source / "inventory.json", inventory)
    shape = cq.Shape.importBrep(str(snapshot / "model.brep"))
    if not shape.isValid():
        raise ValueError("Invalid native BREP")
    export_step(shape, snapshot / "model.step")
    kernel = {**readback["kernel"], "cadquery": cq.__version__,
              "cadquery-ocp": importlib.metadata.version("cadquery-ocp")}
    return shape, parameters, fingerprint(inventory), kernel


def finish_snapshot(root, identity, shape, parameters, source_hash, kernel, provenance, *, r1=False, binding=None):
    snapshot = root / "snapshot"
    old = provenance["parent"]
    write_json(snapshot / "provenance.json", provenance)
    manifest = {"schema": "cad-sample-snapshot/v1", "identity": identity,
                "base_preview_id": old["identity"]["preview_id"] if old else None,
                "units": {"CAD": "mm", "STL": "mm", "GLB": "m"}, "parameters": parameters,
                "source": {"path": "../source", "sha256": source_hash}, "kernel": kernel,
                "meshing": {"linear_deflection_mm": 0.05, "angular_deflection_radians": 0.12},
                "bbox_mm": bbox(shape), "volume_mm3": shape.Volume(), "artifacts": artifacts(snapshot)}
    write_json(snapshot / "manifest.json", manifest)
    if binding is not None:
        from ..selected_drivers.rect_values import valid_binding
        if not valid_binding(binding) or binding != provenance.get("binding") or r1:
            raise ValueError("Missing verified rectangular pocket dimensions")
        y, dy = binding["dims100"][4:7:2]
        name, origin, normal = "pocket-centre", [0, (2 * y + dy) / 200, 0], [0, 1, 0]
    elif identity["model_uid"] == PARTDESIGN_UID:
        name, origin, normal = "pocket-y0", [0, 0, 0], [0, 1, 0]
    elif r1:
        name, origin, normal = "r1-y12", [0, 12, 0], [0, 1, 0]
    else:
        name, origin, normal = "panel-z9.5", [0, 0, 9.5], [0, 0, 1]
    cut = section(snapshot, root / "section", section_id=name, revision=1, origin=origin, normal=normal)
    if cut["status"] != "intersected":
        raise ValueError("Expected an exact datum section")
    if binding is not None:
        # The shared renderer labels its original sample as a Z=0..6 plate.
        cut["plane"]["coordinate_system"] = "right-handed CAD XYZ"
        write_json(root / "section" / "section.json", cut)
    (root / "section").rename(snapshot / "section")
    manifest["artifacts"] = artifacts(snapshot)
    write_json(snapshot / "manifest.json", manifest)
    version = pin(snapshot)
    frozen(snapshot, version, binding=binding)
    return version, provenance


def write_snapshot(root, x, *, parent=None, mark=None, expected_old_mm=None, with_harness=False):
    snapshot = root / "snapshot"
    old = mark["source_version"] if parent else None
    shape, parameters, source_hash, kernel = prepare_snapshot(root, x, parent, old, expected_old_mm)
    provenance = {"parent": old, "mark": mark, "driver": "Layout.BoardX",
                  "expected_old_mm": expected_old_mm, "board_x_mm": x,
                  "clearance": clearance(shape) if with_harness else None}
    geometry = digest(snapshot / "model.brep")
    seed = [geometry, digest(snapshot / "model.FCStd"), source_hash, kernel, provenance]
    identity = {"model_uid": "public-freecad-pcb", "part_id": "pcb-assembly",
                "version": "pcb-v2" if parent else "pcb-v1", "geometry_sha256": geometry,
                "preview_id": "preview-" + fingerprint(seed)}
    index = geometry_index(shape, snapshot, identity)
    sites = selections(shape, index, x)
    provenance["selections"] = sites
    if parent:
        before, previous, base = frozen(parent, old)
        prior = selections(base, previous, before["parameters"]["board_x_mm"])
        delta = {key: [round(a - b, 8) for a, b in zip(site["anchor_mm"], prior[key]["anchor_mm"], strict=True)]
                 for key, site in sites.items()}
        provenance["delta_mm"] = delta
        dx = round(x - expected_old_mm, 8)
        if any(d != [dx if key in MOVING else 0, 0, 0] for key, d in delta.items()):
            raise ValueError("Unexpected feature motion")
        pairs = zip(PARTS, base.Solids(), shape.Solids(), strict=True)
        diff = compare_parts(pairs, old["identity"], identity, snapshot / "diff")
        if [item["part_id"] for item in diff["changes"]] != ["Board", "Panel"]:
            raise ValueError("Unexpected solid differences")
    return finish_snapshot(root, identity, shape, parameters, source_hash, kernel, provenance)

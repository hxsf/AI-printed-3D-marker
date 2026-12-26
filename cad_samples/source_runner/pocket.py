"""Build a single-Worker pocket snapshot from an API-frozen recipe or its pinned parent."""
import base64
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO
import json
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from uuid import UUID

import cadquery as cq

from ..generate import artifacts, compare_part
from ..model import bbox
from ..review.references import indexed_reference
from ..review.section import section
from ..snapshot import digest, load_snapshot, write_json
from .pocket_values import units100, valid_binding, valid_dims

WORKER = Path(__file__).with_name("pocket_native.py").resolve()
DRIVER = "Pocket.Length"


def _valid_id(value):
    try:
        return type(value) is str and str(UUID(value)) == value
    except ValueError:
        return False


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _layout(root, depth, root_sha256):
    source = root / "source"
    source.mkdir()
    parameters = {"units": "mm", "pocket_depth_mm": depth}
    # The archive format requires a non-empty source. This is a declaration
    # of the immutable input, never loaded or executed by the producer.
    (source / "model.py").write_text(f'ROOT_SHA256 = "{root_sha256}"\n')
    write_json(source / "layout.json", parameters)
    inventory = artifacts(source)
    write_json(source / "inventory.json", inventory)
    return parameters, fingerprint(inventory)


def floor(shape, index, depth, *, dims):
    """Resolve the final face geometrically on each independently indexed solid."""
    _, _, _, x, y, dx, dy, _ = [n / 100 for n in dims]
    hits = []
    for row, face in zip(index["faces"], shape.Faces(), strict=True):
        if (face.geomType() != "PLANE" or face.normalAt().z < 1 - 1e-7
                or abs(face.Area() - dx * dy) > 1e-5):
            continue
        box = face.BoundingBox()
        if (math.dist((box.xmin, box.ymin, box.zmin), (x, y, -depth)) <= 1e-5
                and math.dist((box.xmax, box.ymax, box.zmax), (x + dx, y + dy, -depth)) <= 1e-5):
            hits.append((row["reference"], face))
    if len(hits) != 1:
        raise ValueError("Missing or ambiguous pocket floor")
    return hits[0]


def _identity(uid, geometry, source, native, depth, binding, mark):
    version = "rect-pocket-v2" if mark is not None else "rect-pocket-v1"
    seed = [uid, version, geometry, source, native, depth, binding, mark]
    return {"model_uid": uid, "part_id": "Body", "version": version, "geometry_sha256": geometry,
            "preview_id": "preview-" + fingerprint(seed)}


def check_archive(snapshot, manifest, index, shape, retained):
    """Check a frozen packet. This does not confer edit rights."""
    proof = json.loads((snapshot / "provenance.json").read_bytes())
    actual = json.loads((snapshot / "readback.json").read_bytes())
    cut = json.loads((snapshot / "section/section.json").read_bytes())
    binding = proof["binding"]
    if binding != retained or not valid_binding(binding):
        raise ValueError("Unexpected pocket binding")
    dims = binding["dims100"]
    length, width, t, _, y, dx, dy, d = dims
    ident = manifest["identity"]
    uid = ident["model_uid"]
    depth = actual["pocket_depth_mm"]
    z = units100(depth)
    ref, _ = floor(shape, index, depth, dims=dims)
    mark, parent = proof["mark"], proof["parent"]
    native = manifest["artifacts"]["model.FCStd"]["sha256"]
    for box in (manifest["bbox_mm"], bbox(shape)):
        if (not math.dist(box["min"], (0, 0, -t / 100)) <= 1e-5
                or not math.dist(box["max"], (length / 100, width / 100, 0)) <= 1e-5):
            raise ValueError("Unexpected stock envelope")
    volume = shape.Volume()
    if (type(uid) is not str or not uid.startswith("local-pocket-") or not _valid_id(uid.removeprefix("local-pocket-"))
            or ident != _identity(uid, ident["geometry_sha256"], manifest["source"]["sha256"],
                                  native, depth, binding, mark)
            or native != actual["native_file_sha256"] or native == binding["input_sha256"]
            or proof["driver"] != DRIVER or proof["feature"] != "Pocket" or proof["pocket_floor_reference"] != ref
            or actual["feature"] != "Pocket" or actual["type"] != "Length" or actual["part_id"] != "Body"
            or actual["floor_z_mm"] != -depth or manifest["parameters"] != {"units": "mm", "pocket_depth_mm": depth}
            or (len(shape.Faces()), len(shape.Edges())) != (11, 24)
            or not abs(volume - (length * width * t - dx * dy * z) / 1e6) <= 1e-4
            or not abs(manifest["volume_mm3"] - volume) <= 1e-4
            or cut["status"] != "intersected" or cut["identity"] != ident
            or cut["plane"]["origin"] != [0, (2 * y + dy) / 200, 0] or cut["plane"]["normal"] != [0, 1, 0]):
        raise ValueError("Inconsistent rectangular pocket archive")
    if mark is None:
        if (z != d or parent is not None or manifest["base_preview_id"] is not None
                or proof["root_fcstd_sha256"] != native):
            raise ValueError("Inconsistent rectangular pocket root")
        return
    root, origin = mark["root_version"], mark["origin"]
    old = units100(proof["expected_old_mm"])
    if origin is None:
        if parent != root or old != d:
            raise ValueError("Unexpected root pocket depth")
    elif (not d < old or parent["identity"]["version"] != "rect-pocket-v2"
          or not _valid_id(origin["request_id"]) or origin["request_id"] == mark["request_id"]
          or origin != {"kind": "candidate", "request_id": origin["request_id"],
                        "candidate_id": parent["identity"]["preview_id"],
                        "manifest_sha256": parent["manifest_sha256"]}
          or parent["fcstd_sha256"] in (root["fcstd_sha256"], binding["input_sha256"])):
        raise ValueError("Unexpected archived pocket parent")
    if (not old < z <= t - 100 or parent != mark["source_version"]
            or root["identity"]["model_uid"] != uid or root["identity"]["version"] != "rect-pocket-v1"
            or parent["identity"]["model_uid"] != uid or parent["identity"]["part_id"] != "Body"
            or manifest["base_preview_id"] != parent["identity"]["preview_id"]
            or proof["root_fcstd_sha256"] != root["fcstd_sha256"]
            or native in (parent["fcstd_sha256"], root["fcstd_sha256"])
            or not valid_binding(mark["inspection"]["binding"]) or mark["inspection"]["binding"] != binding
            or units100(mark["before_mm"]) != old or units100(proof["pocket_depth_mm"]) != z
            or proof["floor_z_mm"] != -depth or not valid_dims(proof["native_checks"]["dims100"])
            or proof["native_checks"] != {"dependents": [], "dims100": [*dims[:7], old]}
            or not abs(proof["removed_mm3"] - dx * dy * (z - old) / 1e6) <= 1e-4):
        raise ValueError("Inconsistent rectangular pocket child")


def _run_native(snapshot, dims, target, parent):
    """One isolated process. Parent bytes and their pin come only from a verified producer."""
    if (parent is None) != (target == dims[-1]):
        raise ValueError("Missing native parent")
    with TemporaryDirectory(dir=snapshot.parent) as workspace:
        work = Path(workspace)
        if parent is not None:
            data, pin = parent
            if not 0 < len(data) <= 32768 or sha256(data).hexdigest() != pin:
                raise ValueError("Native parent changed before copy")
            for name, content in (("parent.FCStd", data), ("parent.sha256", pin.encode("ascii"))):
                with (work / name).open("xb") as stream:
                    stream.write(content)
                (work / name).chmod(0o400)
        env = {"HOME": workspace, "TMPDIR": workspace, "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin",
               "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
        subprocess.run(["/usr/bin/python3", "-I", "-B", str(WORKER)], cwd=work, env=env,
                       input=json.dumps([dims, target]), text=True, timeout=45,
                       capture_output=True, check=True)
        observed = json.loads((work / "observed.json").read_bytes())
        actual, checks = observed["readback"], observed["checks"]
        if not valid_dims(checks["dims100"]) or checks != {"dependents": [], "dims100": dims}:
            raise ValueError("Inconsistent native inspection")
        for name in ("model.FCStd", "model.brep"):
            (work / name).rename(snapshot / name)
    if (actual["pocket_depth_mm"] != target / 100 or actual["floor_z_mm"] != -target / 100
            or actual["native_file_sha256"] != digest(snapshot / "model.FCStd")):
        raise ValueError("Unexpected generated pocket readback")
    write_json(snapshot / "readback.json", actual)
    return actual, checks


def _parent(job, mark, dims):
    """Open only the two pinned artifacts of the selected Worker version."""
    parent = mark["source_version"]
    native = base64.b64decode(job["fcstd"], validate=True)
    brep = base64.b64decode(job["brep"], validate=True)
    old, target = units100(mark["before_mm"]), units100(mark["after_mm"])
    if (not dims[-1] <= old < target < dims[2] - 100
            or sha256(native).hexdigest() != parent["fcstd_sha256"]
            or sha256(brep).hexdigest() != parent["identity"]["geometry_sha256"]):
        raise ValueError("Pocket parent or depth changed")
    before = cq.Shape.importBrep(BytesIO(brep))
    if not before.isValid() or len(before.Solids()) != 1:
        raise ValueError("Expected one valid parent Body")
    return before, (native, parent["fcstd_sha256"]), [*dims[:7], old], target


def _verify(stage, expected, binding):
    snapshot, source = stage / "snapshot", stage / "source"
    manifest, index, shape = load_snapshot(snapshot)
    identity = expected["identity"]
    inventory = json.loads((source / "inventory.json").read_bytes())
    if (manifest != expected or "parts" in index or identity["part_id"] != "Body"
            or manifest["artifacts"]["model.brep"]["sha256"] != identity["geometry_sha256"]
            or fingerprint(inventory) != manifest["source"]["sha256"]
            or {p.name for p in source.iterdir()} != set(inventory) | {"inventory.json"}
            or any(digest(source / name) != entry["sha256"] for name, entry in inventory.items())):
        raise ValueError("Pocket snapshot or source changed")
    for name, entry in manifest["artifacts"].items():
        path = snapshot / name
        if path.resolve(strict=True) != path or path.stat().st_size != entry["bytes"]:
            raise ValueError("Pocket artifact changed")
    for kind, elements in (("face", shape.Faces()), ("edge", shape.Edges())):
        for i, (row, element) in enumerate(zip(index[kind + "s"], elements, strict=True), 1):
            indexed_reference(row, element, identity, kind, i)
    check_archive(snapshot, manifest, index, shape, binding)
    return manifest, inventory


def write_snapshot(stage, job, mesh_and_index):
    """Produce a frozen root or child with the same geometry, diff and source contracts."""
    if "edit" in job:
        mark = job["edit"]
        binding, request_id = mark["inspection"]["binding"], mark["request_id"]
    else:
        mark = None
        binding, request_id = job["binding"], job["request_id"]
    if not valid_binding(binding) or not _valid_id(request_id):
        raise ValueError("Invalid pocket specification")
    dims = binding["dims100"]
    parent = mark["source_version"] if mark is not None else None
    if mark is None:
        uid = "local-pocket-" + request_id
        before, pinned, opened, target = None, None, dims, dims[-1]
    else:
        uid = parent["identity"]["model_uid"]
        before, pinned, opened, target = _parent(job, mark, dims)

    stage.mkdir(mode=0o700)
    snapshot = stage / "snapshot"
    snapshot.mkdir()
    actual, checks = _run_native(snapshot, opened, target, pinned)
    depth, native = actual["pocket_depth_mm"], actual["native_file_sha256"]
    root_hash = mark["root_version"]["fcstd_sha256"] if mark is not None else native
    params, source_hash = _layout(stage, depth, root_hash)
    brep = snapshot / "model.brep"
    identity = _identity(uid, digest(brep), source_hash, native, depth, binding, mark)
    body = cq.Shape.importBrep(str(brep))
    if not body.isValid() or len(body.Solids()) != 1:
        raise ValueError("Expected one valid Body")
    settings = {"linear_deflection_mm": 0.05, "angular_deflection_radians": 0.12}
    body, index = mesh_and_index(body, snapshot, identity, settings, None)
    write_json(snapshot / "geometry-index.json", index)
    ref, _ = floor(body, index, depth, dims=dims)
    proof = {"driver": DRIVER, "feature": "Pocket", "pocket_floor_reference": ref,
             "root_fcstd_sha256": root_hash, "parent": parent, "mark": mark, "binding": binding}
    if parent is not None:
        diff = compare_part(before, body, parent["identity"], identity, "Body", snapshot / "diff")
        change, = diff["changes"]
        regions = change["regions"]
        if regions["added"] is not None or not regions["removed"]:
            raise ValueError("Expected only a pocket subtraction")
        proof.update(expected_old_mm=mark["before_mm"], native_checks=checks, pocket_depth_mm=depth,
                     floor_z_mm=actual["floor_z_mm"], removed_mm3=regions["removed"]["volume_mm3"])
    write_json(snapshot / "provenance.json", proof)
    kernel = {"FreeCAD": actual["kernel"]["FreeCAD"], "FreeCAD-OCC": actual["kernel"]["OCC"],
              "cadquery": cq.__version__, "cadquery-ocp": version("cadquery-ocp")}
    manifest = {"schema": "cad-sample-snapshot/v1", "identity": identity,
                "base_preview_id": parent["identity"]["preview_id"] if parent else None,
                "units": {"CAD": "mm", "STL": "mm", "GLB": "m"}, "parameters": params,
                "source": {"path": "../source", "sha256": source_hash}, "kernel": kernel,
                "meshing": settings, "bbox_mm": bbox(body), "volume_mm3": body.Volume(),
                "artifacts": artifacts(snapshot)}
    write_json(snapshot / "manifest.json", manifest)
    y, dy = dims[4:7:2]
    cut = section(snapshot, stage / "section", section_id="pocket-centre", revision=1,
                  origin=[0, (2 * y + dy) / 200, 0], normal=[0, 1, 0])
    if cut["status"] != "intersected":
        raise ValueError("Expected an exact pocket section")
    cut["plane"]["coordinate_system"] = "right-handed CAD XYZ"
    write_json(stage / "section" / "section.json", cut)
    (stage / "section").rename(snapshot / "section")
    manifest["artifacts"] = artifacts(snapshot)
    write_json(snapshot / "manifest.json", manifest)
    return _verify(stage, manifest, binding)

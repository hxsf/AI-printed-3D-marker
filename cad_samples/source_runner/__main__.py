"""Build a versioned CAD project in a disposable, mount-free container."""
import base64
from contextlib import redirect_stdout
import hashlib
import importlib
import importlib.metadata
import math
import json
from pathlib import Path
import resource
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile

# Python is started in isolated mode. Only the immutable installed exporter and
# then the disposable project's package are explicitly placed on sys.path.
sys.path.insert(0, "/app")
resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))

import cadquery as cq
from OCP.BRep import BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface

from cad_samples.generate import artifacts, compare_parts, export_step
from cad_samples.mesh import export_meshes
from cad_samples.model import bbox, describe
from cad_samples.part_comparison import verify_unchanged_part
from cad_samples.snapshot import digest, part_ids_for_shape, write_json
from cad_samples.source_runner.bores import bind_bores

PARAMETER_DIFF_MODE = "parameter-archive-diff/v1"
SNAPSHOT_LIMITS = json.loads(Path(__file__).resolve().with_name("snapshot_limits.json").read_bytes())


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def encoded(path):
    return base64.b64encode(path.read_bytes()).decode("ascii")


def check_part_scope(target):
    """Match the API's frozen ordered names. No pairing by label or geometry."""
    if not isinstance(target, dict) or set(target) != {"inventory", "edit"}:
        raise ValueError("Missing native part inventory and edit scope")
    inventory, edit = target["inventory"], target["edit"]
    if not isinstance(edit, dict) or set(edit) != {"parts", "add"}:
        raise ValueError("Invalid native part edit")
    changed, added = edit["parts"], edit["add"]
    for names in (inventory, changed, added):
        if (not isinstance(names, list) or len(names) > 8
                or not all(isinstance(n, str) and n.isascii() and n.isidentifier()
                           and len(n) <= 100 and n != "model" for n in names)
                or len(set(names)) != len(names)):
            raise ValueError("Expected unique native feature names")
    if (not inventory or not (changed or added) or not 2 <= len(inventory) + len(added) <= 8
            or not set(changed).issubset(inventory) or set(added).intersection(inventory)
            or (len(inventory) == 1 and changed)):
        raise ValueError("Native edits must preserve the parent inventory and append new parts")


def parameter_diff_base(root, job, base):
    """Read the API-selected frozen parent; never infer a pair from geometry."""
    if "parameter_diff_base" not in job:
        return None
    declared = job["parameter_diff_base"]
    if (base is None or not isinstance(declared, dict)
            or set(declared) - {"selected_part"} != {"identity", "brep_base64", "brep_sha256"}
            or declared["identity"] != base):
        raise ValueError("Parameter difference must bind the selected frozen parent")
    data = base64.b64decode(declared["brep_base64"], validate=True)
    if sha256(data) != declared["brep_sha256"] or declared["brep_sha256"] != base["geometry_sha256"]:
        raise ValueError("Parameter difference parent BREP digest mismatch")
    path = root / "parameter-diff-base.brep"
    path.write_bytes(data)
    shape = cq.Shape.importBrep(str(path))
    if not shape.isValid():
        raise ValueError("Invalid frozen parent")
    if "selected_part" in declared:
        target = declared["selected_part"]
        if base["version"] != "managed-freecad-v1":
            raise ValueError("Only managed FreeCAD supports native part scopes")
        check_part_scope(target)
        part_ids_for_shape(shape, target["inventory"])
    elif len(shape.Solids()) != 1:
        raise ValueError("Parameter difference requires one valid frozen parent solid")
    return shape, declared["brep_sha256"]


def native_document(root, directory):
    # System FreeCAD and the mesh exporter use different Python/OCC ABIs.
    # Keep both processes in the same mount-free, offline disposable container.
    worker = Path(__file__).resolve().with_name("native.py")
    env = {"HOME": str(root), "TMPDIR": str(root), "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin",
           "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
    for phase in ("author", "readback"):
        command = ["/usr/bin/python3", "-I", "-B", str(worker), phase]
        with TemporaryFile(dir=root) as diagnostic:
            fds = (diagnostic.fileno(),)
            child = subprocess.run([*command, *map(str, fds)], cwd=root, env=env, pass_fds=fds,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=20)
            if child.returncode == 65:
                diagnostic.seek(0)
                payload = diagnostic.read(129)
                if 0 < len(payload) <= 128:
                    # The supervisor decodes a closed fault schema in either phase.
                    sys.stdout.buffer.write(payload)
                    raise SystemExit(0)
            child.check_returncode()
    observed = json.loads((root / "observed.json").read_bytes())
    for name, key in (("model.FCStd", "sha256"), ("model.brep", "geometry_sha256")):
        path = root / name
        if path.is_symlink() or not path.is_file() or digest(path) != observed["native"][key]:
            raise ValueError("Native file changed after readback")
        path.rename(directory / name)
    return observed


def round_geometry(element, kind, geometry_type):
    """Read the supporting circle/cylinder in CAD coordinates, not mesh bounds."""
    if kind == "edge" and geometry_type == "CIRCLE":
        curve = BRepAdaptor_Curve(element.wrapped)
        support = curve.Circle()
        closed = BRep_Tool.IsClosed_s(element.wrapped)
        sweep = math.degrees(curve.LastParameter() - curve.FirstParameter())
        facts = {"circle_center_mm": support.Location().Coord(),
                 "closed": closed,
                 "sweep_deg": 360.0 if closed and math.isclose(sweep, 360.0) else sweep}
    elif kind == "face" and geometry_type == "CYLINDER":
        support = BRepAdaptor_Surface(element.wrapped).Cylinder()
        # The origin of the cylinder's axis need not lie within the trimmed face.
        facts = {"axis_point_mm": support.Location().Coord()}
    else:
        return None
    return {**facts, "diameter_mm": 2 * support.Radius(), "axis_xyz": support.Axis().Direction().Coord()}


def mesh_and_index(shape, directory, identity, mesh_settings, names, check_mesh):
    owners = part_ids_for_shape(shape, names) if names else None
    mesh = export_meshes(shape, directory, identity, *mesh_settings.values(), part_ids=owners,
                         check_mesh=check_mesh)
    shape = cq.Shape.importBrep(str(directory / "model.brep"))
    index = {"schema": "cad-geometry-index/v1", "identity": identity, "units": "mm",
             "coordinate_system": "right-handed CAD XYZ"}
    if names:
        index["parts"] = names
    for kind, elements in (("face", shape.Faces()), ("edge", shape.Edges())):
        index[kind + "s"] = []
        for ordinal, element in enumerate(elements, 1):
            element_id = f"{kind}-{ordinal:04d}"
            owner = owners[element_id] if owners else identity["part_id"]
            description = describe(element, kind, directions=identity["version"] == "managed-freecad-v1")
            row = {"element_id": element_id, "ordinal": ordinal,
                   "reference": {**identity, "part_id": owner, "kind": kind, "element_id": element_id},
                   "description": description, **mesh[kind + "s"][element_id]}
            if identity["version"] == "managed-freecad-v1":
                # Review compares description exactly to describe() on the BREP.
                if facts := round_geometry(element, kind, description["geometry_type"]):
                    row["analytic"] = facts
            index[kind + "s"].append(row)
    return shape, index


def import_fcstd(root, job):
    from cad_samples.source_runner.frozen_fcstd import recompute_copy, saved_parts

    data = base64.b64decode(job["frozen_fcstd"], validate=True)
    if not 0 < len(data) <= 1024**2:
        raise ValueError("Invalid FCStd size")
    directory = root / "preview"
    directory.mkdir()
    brep = directory / "model.brep"
    labels, shape, boxes = saved_parts(data, brep)
    edit = job.get("box_edit")
    if edit:
        if sha256(data) != edit["parent_sha256"]:
            raise ValueError("Changed FCStd parent")
        data, shape = recompute_copy(root, edit, labels, boxes, brep)
    path = "model.FCStd" if edit else "origin.FCStd"
    (directory / path).write_bytes(data)
    names = list(labels) if len(labels) > 1 else None
    root_id = next(iter(labels)) if not names else next(
        name for name in ("assembly" + str(i) for i in range(9)) if name not in labels)
    geometry = digest(brep)
    identity = {"model_uid": job["model_uid"], "part_id": root_id,
                "version": "fcstd-frozen-v1", "preview_id": "fcstd-" + (sha256(data) if edit else geometry),
                "geometry_sha256": geometry}
    settings = {"linear_deflection_mm": 0.05, "angular_deflection_radians": 0.12}
    shape, index = mesh_and_index(shape, directory, identity, settings, names, mesh_budget(directory))
    write_json(directory / "geometry-index.json", index)
    manifest = {"schema": "cad-sample-snapshot/v1", "identity": identity,
                "base_preview_id": edit["base"] if edit else None, "units": {"CAD": "mm", "STL": "mm", "GLB": "m"},
                "parameters": {"units": "mm", "part_labels": labels},
                "source": {"kind": "frozen_fcstd", "path": path,
                           "sha256": sha256(data), "byte_length": len(data), "read_only": True},
                "kernel": {"cadquery": cq.__version__, "cadquery-ocp": importlib.metadata.version("cadquery-ocp")},
                "meshing": settings, "volume_mm3": shape.Volume(), "bbox_mm": bbox(shape),
                "artifacts": artifacts(directory)}
    if boxes:
        manifest["parameters"]["boxes"] = boxes
    if edit:
        manifest["box_edit"] = edit
    write_json(directory / "manifest.json", manifest)
    return package(directory, manifest)


def build(root, job):
    if "frozen_fcstd" in job:
        return import_fcstd(root, job)
    source = root / "cad_project"
    source.mkdir()
    for name, text in job["files"].items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    # Source inventory comes from the exact submitted bytes.
    inventory = artifacts(source)
    source_hash = sha256(json.dumps(inventory, sort_keys=True).encode())
    base = job.get("base_identity")
    identity_seed = job["root_identity"] if base is None else base
    compared_base = parameter_diff_base(root, job, base)
    directory = root / "preview"
    directory.mkdir()
    brep = directory / "model.brep"
    native = None
    if identity_seed["version"] == "managed-freecad-v1":
        native = native_document(root, directory)
        parameters = native["parameters"]
    else:
        sys.path.insert(0, str(root))
        with redirect_stdout(sys.stderr):
            project = importlib.import_module("cad_project.model")
            shape = project.make_model(identity_seed["version"])
            parameters = dict(getattr(project, "PARAMETERS", {}), units="mm")
        if not isinstance(shape, cq.Shape) or not shape.isValid() or len(shape.Solids()) != 1:
            raise ValueError("The project entry point must return one valid CadQuery solid")
        shape.exportBrep(str(brep))
    shape = cq.Shape.importBrep(str(brep))
    parts = native["native"].get("parts") if native else None
    if native and (not shape.isValid() or len(shape.Solids()) != (len(parts) if parts else 1)
                   or abs(native["volume_mm3"] - shape.Volume()) > 1e-4):
        raise ValueError("Native and preview kernels disagree")
    target = job.get("parameter_diff_base", {}).get("selected_part")
    if base is not None and (parts or target):
        if (not parts or not target
                or target["inventory"] + target["edit"]["add"] != [part["tip"] for part in parts]):
            raise ValueError("Native output must match the parent plus the ordered additions")
    if parts:
        for part, solid in zip(parts, shape.Solids(), strict=True):
            if (abs(part["volume_mm3"] - solid.Volume()) > 1e-4 or
                    math.dist(part["center_mm"], solid.Center().toTuple()) > 1e-5):
                raise ValueError("Native part order changed in the preview kernel")
    export_step(shape, directory / "model.step")
    geometry = digest(brep)
    kernel = {"cadquery": cq.__version__, "cadquery-ocp": importlib.metadata.version("cadquery-ocp")}
    if native:
        kernel.update(native["kernel"])
    mesh_settings = {"linear_deflection_mm": 0.05, "angular_deflection_radians": 0.12}
    fingerprint_inputs = [identity_seed, source_hash, geometry, kernel, mesh_settings]
    if native:
        fingerprint_inputs.extend([native["native"], "index-directions/v2"])
    if compared_base is not None:
        # The same source/geometry may already exist without comparison assets.
        # A new archive mode must not reuse that immutable producer preview ID.
        fingerprint_inputs.append({"mode": PARAMETER_DIFF_MODE, "base_brep_sha256": compared_base[1]})
        if target:
            # The same shape may have a different authorized comparison order.
            fingerprint_inputs.append(target)
    fingerprint = json.dumps(fingerprint_inputs, sort_keys=True).encode()
    identity = {**identity_seed, "preview_id": "preview-" + sha256(fingerprint), "geometry_sha256": geometry}
    names = [part["tip"] for part in parts] if parts else None
    check_mesh = mesh_budget(directory)
    shape, index = mesh_and_index(shape, directory, identity, mesh_settings, names, check_mesh)
    if native and not parts:
        bind_bores(shape, index, native["cutters"])
    write_json(directory / "geometry-index.json", index)
    if compared_base is not None:
        # Always compare in document coordinates. The report binds the two
        # root identities; each material region belongs to one named part.
        old = compared_base[0]
        with redirect_stdout(sys.stderr):
            if target:
                edit = target["edit"]
                before = dict(zip(target["inventory"], old.Solids(), strict=True))
                after = dict(zip(index["parts"], shape.Solids(), strict=True))
                for name, solid in before.items():
                    if name not in edit["parts"]:
                        verify_unchanged_part(solid, after[name])
                pairs = [(name, before[name], after[name]) for name in edit["parts"]]
                pairs.extend((name, None, after[name]) for name in edit["add"])
            else:
                pairs = [(identity["part_id"], old, shape)]
            diff = compare_parts(pairs, base, identity, directory / "diff", check_mesh=check_mesh)
            if target and len(diff["changes"]) != len(pairs):
                raise ValueError("Every authorized part must have a geometric change")
    manifest = {"schema": "cad-sample-snapshot/v1", "identity": identity,
                "base_preview_id": None if base is None else base["preview_id"], "units": {"CAD": "mm", "STL": "mm", "GLB": "m"},
                "parameters": parameters, "source": {"path": "../source", "sha256": source_hash},
                "kernel": kernel, "meshing": mesh_settings, "volume_mm3": shape.Volume(),
                "bbox_mm": bbox(shape), "artifacts": artifacts(directory)}
    if native:
        manifest["native"] = native["native"]
    write_json(directory / "manifest.json", manifest)
    write_json(source / "inventory.json", inventory)
    return package(directory, manifest, source, inventory)


class SnapshotLimit(Exception):
    pass


def check_budget(sizes, frozen):
    limits = SNAPSHOT_LIMITS

    def cap(name):
        if name.startswith("source/"):
            return limits["source_bytes"]
        if frozen and name in ("origin.FCStd", "model.FCStd"):
            return limits["frozen_fcstd_bytes"]
        return limits["file_bytes"].get(name, limits["artifact_bytes"])

    total = sum(sizes.values())
    name = max(sizes, key=lambda n: (sizes[n] > cap(n), sizes[n]))
    if (len(sizes) > limits["file_count"] or total > limits["total_bytes"]
            or sizes[name] > cap(name)):
        # No logs, geometry or free-form error messages. The API determines
        # the policy violation and formats the feedback from local constants.
        raise SnapshotLimit({"snapshot_file": name, "actual_bytes": sizes[name], "total_bytes": total,
                             "file_count": len(sizes), "frozen_fcstd": frozen})


def mesh_budget(directory):
    # Count each complete mesh and its BREP, including both sides of every
    # changed part. Reject before writing a mesh that cannot be delivered.
    sizes = {}

    def check(target, stl, glb):
        for name, size in (("model.stl", stl), ("model.glb", glb),
                           ("model.brep", (target / "model.brep").stat().st_size)):
            sizes[(target / name).relative_to(directory).as_posix()] = size
        check_budget(sizes, frozen=False)

    return check


def package(directory, manifest, source=None, inventory=None):
    # Measure before encoding. Even with all diff regions, a valid 8 MiB
    # snapshot plus base64 and bounded names fits the 12 MiB build pipe.
    frozen = source is None
    files = {name: directory / name for name in manifest["artifacts"]}
    sources = {} if frozen else {name: source / name for name in [*inventory, "inventory.json"]}
    sizes = {"manifest.json": (directory / "manifest.json").stat().st_size,
             **{name: path.stat().st_size for name, path in files.items()},
             **{"source/" + name: path.stat().st_size for name, path in sources.items()}}
    check_budget(sizes, frozen)
    return {"manifest_base64": encoded(directory / "manifest.json"),
            "artifacts": {name: encoded(path) for name, path in files.items()},
            "source_files": {name: encoded(path) for name, path in sources.items()}}


if __name__ == "__main__":
    with TemporaryDirectory(dir="/tmp") as scratch:
        try:
            result = build(Path(scratch), json.load(sys.stdin))
        except SnapshotLimit as failure:
            result = failure.args[0]
        json.dump(result, sys.stdout, allow_nan=False)

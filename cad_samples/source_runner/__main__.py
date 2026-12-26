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

from cad_samples.generate import artifacts, compare_part, export_step
from cad_samples.mesh import export_meshes
from cad_samples.model import bbox, describe
from cad_samples.part_comparison import verify_unchanged_part
from cad_samples.snapshot import digest, part_ids_for_shape, write_json
from cad_samples.source_runner.bores import bind_bores

PARAMETER_DIFF_MODE = "parameter-archive-diff/v1"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def encoded(path):
    return base64.b64encode(path.read_bytes()).decode("ascii")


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
        if (base["version"] != "managed-freecad-v1" or
                not 2 <= len(target["parts"]) <= 8 or target["part_id"] not in target["parts"]):
            raise ValueError("Expected one selected native part")
        part_ids_for_shape(shape, target["parts"])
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
            fds = (diagnostic.fileno(),) if phase == "author" else ()
            child = subprocess.run([*command, *map(str, fds)], cwd=root, env=env, pass_fds=fds,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=20)
            if phase == "author" and child.returncode == 65:
                diagnostic.seek(0)
                payload = diagnostic.read(129)
                if 0 < len(payload) <= 128:
                    # The supervisor accepts only a typed line and error class.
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


def mesh_and_index(shape, directory, identity, mesh_settings, names):
    owners = part_ids_for_shape(shape, names) if names else None
    mesh = export_meshes(shape, directory, identity, *mesh_settings.values(), part_ids=owners)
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
            description = describe(element, kind)
            row = {"element_id": element_id, "ordinal": ordinal,
                   "reference": {**identity, "part_id": owner, "kind": kind, "element_id": element_id},
                   "description": description, **mesh[kind + "s"][element_id]}
            if identity["version"] == "managed-freecad-v1":
                # Review compares description exactly to describe() on the BREP.
                if facts := round_geometry(element, kind, description["geometry_type"]):
                    row["analytic"] = facts
                # A constant direction only. A curved surface requires a point.
                if kind == "face" and description["geometry_type"] == "PLANE":
                    description["normal_xyz"] = list(element.normalAt().toTuple())
                elif kind == "edge" and description["geometry_type"] == "LINE":
                    description["tangent_xyz"] = list(element.tangentAt(0.5).toTuple())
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
    shape, index = mesh_and_index(shape, directory, identity, settings, names)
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
    return {"manifest_base64": encoded(directory / "manifest.json"), "source_files": {},
            "artifacts": {name: encoded(directory / name) for name in manifest["artifacts"]}}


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
        if not parts or not target or target["parts"] != [part["tip"] for part in parts]:
            raise ValueError("A native edit must preserve the ordered names of all parts")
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
    fingerprint = json.dumps(fingerprint_inputs, sort_keys=True).encode()
    identity = {**identity_seed, "preview_id": "preview-" + sha256(fingerprint), "geometry_sha256": geometry}
    names = [part["tip"] for part in parts] if parts else None
    shape, index = mesh_and_index(shape, directory, identity, mesh_settings, names)
    if native and not parts:
        bind_bores(shape, index, native["cutters"])
    write_json(directory / "geometry-index.json", index)
    if compared_base is not None:
        # Compare the selected pair in world coordinates. The root identities
        # stay on the report, the changed part owns the material regions.
        old, new, part_id = compared_base[0], shape, identity["part_id"]
        with redirect_stdout(sys.stderr):
            if target:
                part_id = target["part_id"]
                before = dict(zip(target["parts"], old.Solids(), strict=True))
                after = dict(zip(index["parts"], new.Solids(), strict=True))
                for name in before:
                    if name != part_id:
                        verify_unchanged_part(before[name], after[name])
                old, new = before[part_id], after[part_id]
            diff = compare_part(old, new, base, identity, part_id, directory / "diff")
            if target and not diff["changes"]:
                raise ValueError("The selected part did not change")
    manifest = {"schema": "cad-sample-snapshot/v1", "identity": identity,
                "base_preview_id": None if base is None else base["preview_id"], "units": {"CAD": "mm", "STL": "mm", "GLB": "m"},
                "parameters": parameters, "source": {"path": "../source", "sha256": source_hash},
                "kernel": kernel, "meshing": mesh_settings, "volume_mm3": shape.Volume(),
                "bbox_mm": bbox(shape), "artifacts": artifacts(directory)}
    if native:
        manifest["native"] = native["native"]
    write_json(directory / "manifest.json", manifest)
    write_json(source / "inventory.json", inventory)
    return package(directory, source, manifest, inventory)


def _deepen(root, job):
    """Open the archived native parent in isolated scratch, never a user-supplied path."""
    from io import BytesIO
    import cadquery as cq
    from cad_samples.selected_drivers.continuation import write_depth_child
    from cad_samples.selected_drivers.partdesign import _PocketProducer
    from cad_samples.selected_drivers.rect_values import units100, valid_binding

    mark = job["edit"]
    parent = mark["source_version"]
    binding = mark["inspection"]["binding"]
    native = base64.b64decode(job["fcstd"], validate=True)
    brep = base64.b64decode(job["brep"], validate=True)
    if (not valid_binding(binding) or hashlib.sha256(native).hexdigest() != parent["fcstd_sha256"]
            or hashlib.sha256(brep).hexdigest() != parent["identity"]["geometry_sha256"]
            or not units100(mark["before_mm"]) < units100(mark["after_mm"]) < binding["dims100"][2] - 100):
        raise ValueError("Pocket parent or depth changed")
    shape = cq.Shape.importBrep(BytesIO(brep))
    if not shape.isValid() or len(shape.Solids()) != 1:
        raise ValueError("Expected one valid parent Body")
    events = _PocketProducer()
    events.diagnostics = []
    stage = root / "pocket"
    write_depth_child(events, stage, shape, native, mark)
    directory, source = stage / "snapshot", stage / "source"
    return package(directory, source, json.loads((directory / "manifest.json").read_bytes()),
                   json.loads((source / "inventory.json").read_bytes()))


def build_pocket(root, job):
    """The frozen plan determines creation or a pinned native edit."""
    if "edit" in job:
        return _deepen(root, job)
    from cad_samples.selected_drivers import RectPocketTools
    binding = job["binding"]
    tools = RectPocketTools.create(root / "pocket", request_id=job["request_id"],
                                   dims100=binding["dims100"], input_sha256=binding["input_sha256"])
    if tools.binding != binding:
        raise ValueError("Pocket specification changed")
    inspection = tools.inspect()  # verifies manifest, source, native digest and unique floor
    directory = tools._base
    source = directory.parent / "source"
    manifest = json.loads((directory / "manifest.json").read_bytes())
    inventory = json.loads((source / "inventory.json").read_bytes())
    if manifest["identity"] != inspection["source_version"]["identity"] or manifest["base_preview_id"] is not None:
        raise ValueError("Pocket root identity changed")
    return package(directory, source, manifest, inventory)


def package(directory, source, manifest, inventory):
    return {"manifest_base64": encoded(directory / "manifest.json"),
            "artifacts": {name: encoded(directory / name) for name in manifest["artifacts"]},
            "source_files": {name: encoded(source / name) for name in [*inventory, "inventory.json"]}}


if __name__ == "__main__":
    with TemporaryDirectory(dir="/tmp") as scratch:
        json.dump(build(Path(scratch), json.load(sys.stdin)), sys.stdout, allow_nan=False)

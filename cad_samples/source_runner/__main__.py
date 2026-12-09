"""Build a versioned single-solid project in a disposable, mount-free container."""
import base64
from contextlib import redirect_stdout
import hashlib
import importlib
import importlib.metadata
import json
from pathlib import Path
import resource
import sys
from tempfile import TemporaryDirectory

# Python is started in isolated mode. Only the immutable installed exporter and
# then the disposable project's package are explicitly placed on sys.path.
sys.path.insert(0, "/app")
resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))

import cadquery as cq

from cad_samples.generate import artifacts, export_step
from cad_samples.mesh import export_meshes
from cad_samples.model import bbox, describe
from cad_samples.snapshot import digest, write_json


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def encoded(path):
    return base64.b64encode(path.read_bytes()).decode("ascii")


def build(root, job):
    default_mesh = {"linear_deflection_mm": 0.05, "angular_deflection_radians": 0.12}
    mesh_settings = job.get("meshing", default_mesh)
    if "meshing" in job and mesh_settings != {**default_mesh, "angular_deflection_radians": 0.28, "profile": "compact"}:
        raise ValueError("Unknown managed source mesh profile")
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
    sys.path.insert(0, str(root))
    with redirect_stdout(sys.stderr):
        project = importlib.import_module("cad_project.model")
        shape = project.make_model(identity_seed["version"])
        parameters = dict(getattr(project, "PARAMETERS", {}), units="mm")
    if not isinstance(shape, cq.Shape) or not shape.isValid() or len(shape.Solids()) != 1:
        raise ValueError("The project entry point must return one valid CadQuery solid")

    directory = root / "preview"
    directory.mkdir()
    brep = directory / "model.brep"
    shape.exportBrep(str(brep))
    shape = cq.Shape.importBrep(str(brep))
    export_step(shape, directory / "model.step")
    geometry = digest(brep)
    kernel = {"cadquery": cq.__version__, "cadquery-ocp": importlib.metadata.version("cadquery-ocp")}
    fingerprint = json.dumps([identity_seed, source_hash, geometry, kernel, mesh_settings], sort_keys=True).encode()
    identity = {**identity_seed, "preview_id": "preview-" + sha256(fingerprint), "geometry_sha256": geometry}
    mesh = export_meshes(shape, directory, identity,
                         mesh_settings["linear_deflection_mm"], mesh_settings["angular_deflection_radians"])
    shape = cq.Shape.importBrep(str(brep))
    index = {"schema": "cad-geometry-index/v1", "identity": identity, "units": "mm",
             "coordinate_system": "right-handed CAD XYZ"}
    for kind, elements in (("face", shape.Faces()), ("edge", shape.Edges())):
        index[kind + "s"] = []
        for ordinal, element in enumerate(elements, 1):
            element_id = f"{kind}-{ordinal:04d}"
            index[kind + "s"].append({
                "element_id": element_id, "ordinal": ordinal,
                "reference": {**identity, "kind": kind, "element_id": element_id},
                "description": describe(element, kind), **mesh[kind + "s"][element_id],
            })
    write_json(directory / "geometry-index.json", index)
    manifest = {"schema": "cad-sample-snapshot/v1", "identity": identity,
                "base_preview_id": None if base is None else base["preview_id"],
                "units": {"CAD": "mm", "STL": "mm", "GLB": "m"},
                "parameters": parameters, "source": {"path": "../source", "sha256": source_hash},
                "kernel": kernel, "meshing": mesh_settings, "volume_mm3": shape.Volume(),
                "bbox_mm": bbox(shape), "artifacts": artifacts(directory)}
    write_json(directory / "manifest.json", manifest)
    write_json(source / "inventory.json", inventory)
    return {"manifest_base64": encoded(directory / "manifest.json"),
            "artifacts": {name: encoded(directory / name) for name in manifest["artifacts"]},
            "source_files": {name: encoded(source / name) for name in [*inventory, "inventory.json"]}}


if __name__ == "__main__":
    with TemporaryDirectory(dir="/tmp") as scratch:
        json.dump(build(Path(scratch), json.load(sys.stdin)), sys.stdout, allow_nan=False)

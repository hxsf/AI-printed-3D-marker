"""Generate two frozen public assemblies: one moved part and one changed bore."""
import argparse
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
from pprint import pformat
import shutil

import cadquery as cq

from ..generate import artifacts, empty_directory, export_step
from ..mesh import export_meshes
from ..model import bbox, describe
from ..part_comparison import compare_snapshots
from ..snapshot import digest, part_ids_for_shape, write_json
from .model import make_parts


def parameters(version):
    edited = version == "v2"
    return {"schema": "public-part-pose-fixture/v1",
            "part_order": ["bored-plate", "pose-block"] if edited else ["pose-block", "bored-plate"],
            "pose-block": {"size_mm": [18, 16, 6], "translation_mm": [-27, 2, 0] if edited else [-30, 0, 0],
                           "rotation_z_degrees": 30 if edited else 0},
            "bored-plate": {"size_mm": [40, 24, 5], "translation_mm": [20, 0, 0],
                            "rotation_z_degrees": 0, "hole_diameter_mm": 9 if edited else 8}}


def write_snapshot(root, version, settings, base_identity=None):
    empty_directory(root)
    source, snapshot = root / "source", root / "snapshot"
    source.mkdir()
    snapshot.mkdir()
    template = Path(__file__).with_name("model.py").read_text()
    start = template.index("PARAMETERS = ")
    end = template.index("\n\n\ndef make_parts", start)
    (source / "model.py").write_text(template[:start] + "PARAMETERS = " + pformat(settings, sort_dicts=True) + template[end:])
    shutil.copyfile(Path(__file__).parents[1] / "requirements.txt", source / "requirements.txt")
    inventory = artifacts(source)
    source_hash = hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()
    write_json(source / "inventory.json", inventory)
    declared = make_parts(settings)
    ids = [part_id for part_id, _ in declared]
    assembly = cq.Compound.makeCompound([solid for _, solid in declared])
    assembly.exportBrep(str(snapshot / "model.brep"))
    saved = cq.Shape.importBrep(str(snapshot / "model.brep"))
    assert saved.isValid() and len(saved.Solids()) == len(ids)
    # Each snapshot declares its own inventory order; comparison never zips versions.
    owners = part_ids_for_shape(saved, ids)
    geometry = digest(snapshot / "model.brep")
    export_step(saved, snapshot / "model.step")
    kernel = {"cadquery": cq.__version__, "cadquery-ocp": importlib.metadata.version("cadquery-ocp")}
    model_uid = "public-part-pose-comparison"
    fingerprint = json.dumps([model_uid, version, geometry, source_hash, kernel, base_identity], sort_keys=True).encode()
    identity = {"model_uid": model_uid, "part_id": "pose-shape-assembly", "version": version,
                "preview_id": "preview-" + hashlib.sha256(fingerprint).hexdigest(), "geometry_sha256": geometry}
    mesh = export_meshes(saved, snapshot, identity, part_ids=owners)
    index = {"schema": "cad-geometry-index/v1", "identity": identity, "parts": ids,
             "units": "mm", "coordinate_system": "right-handed CAD XYZ"}
    for kind, elements in (("face", saved.Faces()), ("edge", saved.Edges())):
        index[kind + "s"] = []
        for ordinal, element in enumerate(elements, 1):
            name = f"{kind}-{ordinal:04d}"
            index[kind + "s"].append({"element_id": name, "ordinal": ordinal,
                                      "reference": {**identity, "kind": kind, "element_id": name, "part_id": owners[name]},
                                      "description": describe(element, kind), **mesh[kind + "s"][name]})
    write_json(snapshot / "geometry-index.json", index)
    manifest = {"schema": "cad-sample-snapshot/v1", "identity": identity,
                "base_preview_id": None if base_identity is None else base_identity["preview_id"],
                "units": {"CAD": "mm", "STL": "mm", "GLB": "m"},
                "parameters": {"units": "mm", "hole_diameter_mm": settings["bored-plate"]["hole_diameter_mm"]},
                "source": {"path": "../source", "sha256": source_hash}, "kernel": kernel,
                "meshing": {"linear_deflection_mm": 0.05, "angular_deflection_radians": 0.12},
                "bbox_mm": bbox(saved), "volume_mm3": sum(solid.Volume() for solid in saved.Solids()),
                "artifacts": artifacts(snapshot)}
    write_json(snapshot / "manifest.json", manifest)
    return manifest


def build(root: Path):
    root = Path(root)
    empty_directory(root)
    old = write_snapshot(root / "v1", "v1", parameters("v1"))
    new = write_snapshot(root / "v2", "v2", parameters("v2"), old["identity"])
    report = compare_snapshots(root / "v1/snapshot", root / "v2/snapshot", root / "v2/snapshot/comparison")
    parts = {row["part_id"]: row for row in report["parts"]}
    moved, bored = parts["pose-block"], parts["bored-plate"]
    assert moved["classification"] == "placement_changed" and moved["regions"] == {"removed": None, "added": None}
    assert bored["classification"] == "shape_changed" and bored["regions"]["added"] is None
    assert math.isclose(bored["regions"]["removed"]["volume_mm3"], 21.25 * math.pi, rel_tol=0, abs_tol=1e-7)
    assert old["source"]["sha256"] != new["source"]["sha256"]
    new["artifacts"] = artifacts(root / "v2/snapshot")
    write_json(root / "v2/snapshot/manifest.json", new)
    receipt = {"schema": "cad-part-comparison-fixture/v1", "model_uid": old["identity"]["model_uid"],
               "snapshots": [{"snapshot": "v1/snapshot", "source": "v1/source", "identity": old["identity"]},
                             {"snapshot": "v2/snapshot", "source": "v2/source", "identity": new["identity"]}],
               "comparison": "v2/snapshot/comparison/parts.json", "comparison_id": report["comparison_id"],
               "declared_order_reversed": True,
               "classifications": {part_id: row["classification"] for part_id, row in parts.items()}}
    write_json(root / "pair.json", receipt)
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.output), indent=2))

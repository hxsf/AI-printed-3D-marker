"""Build two reproducible revisions of an original public CAD fixture."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil

import cadquery as cq

from ..generate import artifacts, empty_directory, export_step
from ..mesh import export_meshes
from ..model import SECTION, bbox, describe
from ..snapshot import digest, part_ids_for_shape, write_json
from .model import model


def build(root: Path, base_height=6):
    empty_directory(root)
    source = root / "source"
    source.mkdir()
    shutil.copyfile(Path(__file__).with_name("model.py"), source / "model.py")
    shutil.copyfile(Path(__file__).parents[1] / "requirements.txt", source / "requirements.txt")
    inventory = artifacts(source)
    source_digest = hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()
    write_json(source / "inventory.json", inventory)

    base = None
    parts = ["base", "pin"]
    for version, radius in (("fixture-v1", 3), ("fixture-v2", 4)):
        out = root / version
        out.mkdir()
        model(radius, base_height).exportBrep(str(out / "model.brep"))
        solid = cq.Shape.importBrep(str(out / "model.brep"))
        owners = part_ids_for_shape(solid, parts)
        # Match the declared ordering to the part containing its design-space centre.
        assert owners and solid.Solids()[0].Center().x < 0 < solid.Solids()[1].Center().x
        geometry = digest(out / "model.brep")
        export_step(solid, out / "model.step")
        fingerprint = json.dumps([version, geometry, source_digest, cq.__version__, base]).encode()
        identity = {"model_uid": "public-review-fixture", "part_id": "fixture-assembly", "version": version,
                    "preview_id": "preview-" + hashlib.sha256(fingerprint).hexdigest(), "geometry_sha256": geometry}
        mesh = export_meshes(solid, out, identity, part_ids=owners)
        index = {"schema": "cad-geometry-index/v1", "identity": identity, "parts": parts,
                 "units": "mm", "coordinate_system": SECTION["coordinate_system"]}
        for kind, elements in (("face", solid.Faces()), ("edge", solid.Edges())):
            rows = []
            for ordinal, element in enumerate(elements, 1):
                name = f"{kind}-{ordinal:04d}"
                rows.append({"element_id": name, "ordinal": ordinal,
                             "reference": {**identity, "kind": kind, "element_id": name, "part_id": owners[name]},
                             "description": describe(element, kind), **mesh[f"{kind}s"][name]})
            index[f"{kind}s"] = rows
        write_json(out / "geometry-index.json", index)
        write_json(out / "manifest.json", {
            "schema": "cad-sample-snapshot/v1", "base_preview_id": base, "identity": identity,
            "units": {"CAD": "mm", "STL": "mm", "GLB": "m"}, "parameters": {"units": "mm", "pin_radius_mm": radius, "base_height_mm": base_height},
            "source": {"path": "../source", "sha256": source_digest}, "kernel": {"cadquery": cq.__version__},
            "meshing": {"linear_deflection_mm": 0.05, "angular_deflection_radians": 0.12},
            "bbox_mm": bbox(solid), "volume_mm3": sum(part.Volume() for part in solid.Solids()),
            "artifacts": artifacts(out),
        })
        base = identity["preview_id"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--base-height", type=int, choices=(4, 6), default=6)
    args = parser.parse_args()
    build(args.output, args.base_height)

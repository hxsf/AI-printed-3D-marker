"""Read exact snapshot geometry; never resolve an ordinal against another version."""

import hashlib
import json
from pathlib import Path

import cadquery as cq

from .model import describe


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def load_snapshot(directory: Path):
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest.get("schema") != "cad-sample-snapshot/v1":
        raise ValueError("Unsupported snapshot schema")
    required = {"model.brep", "model.glb", "model.stl", "geometry-index.json"}
    if not required.issubset(manifest["artifacts"]):
        raise ValueError("Incomplete snapshot artifact inventory")
    for name in manifest["artifacts"]:
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("Artifact path must remain inside the snapshot")
        if digest(directory / name) != manifest["artifacts"][name]["sha256"]:
            raise ValueError(f"Artifact digest mismatch: {name}")
    identity = manifest["identity"]
    if digest(directory / "model.brep") != identity["geometry_sha256"]:
        raise ValueError("Geometry identity mismatch")
    index = json.loads((directory / "geometry-index.json").read_text())
    if index["identity"] != identity:
        raise ValueError("Index identity mismatch")
    shape = cq.Shape.importBrep(str(directory / "model.brep"))
    if not shape.isValid() or len(shape.Solids()) != 1:
        raise ValueError("Invalid snapshot CAD solid")
    return manifest, index, shape


def resolve(directory: Path, reference: dict) -> dict:
    manifest, index, shape = load_snapshot(directory)
    identity = manifest["identity"]
    # Do this before reading an ordinal. Even unchanged faces are not auto-rebound.
    if any(reference.get(key) != value for key, value in identity.items()):
        raise ValueError("Reference version mismatch; explicit remapping is required")
    kind = reference.get("kind")
    if kind not in ("face", "edge"):
        raise ValueError("Unsupported reference kind")
    entries = index["faces" if kind == "face" else "edges"]
    matches = [entry for entry in entries if entry["element_id"] == reference.get("element_id")]
    if len(matches) != 1 or matches[0]["reference"] != reference:
        raise ValueError("Unknown or malformed geometry reference")
    entry = matches[0]
    elements = shape.Faces() if kind == "face" else shape.Edges()
    element = elements[entry["ordinal"] - 1]
    actual = describe(element, kind)
    # The index is tied to these exact BREP bytes, not a newly built shape.
    if actual != entry["description"]:
        raise ValueError("Geometry index does not match the stored BREP")
    return {"reference": reference, "description": actual,
            "glb_node": entry["glb_node"], "status": "resolved"}

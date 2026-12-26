"""Read exact snapshot geometry; never resolve an ordinal against another version."""

import hashlib
import json
from pathlib import Path

import cadquery as cq
from OCP.TopTools import TopTools_IndexedMapOfShape

from .model import describe_indexed


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def part_ids_for_shape(shape, names):
    """Index each archived compound element by the solid that owns its topology."""
    solids = shape.Solids()
    if len(solids) != len(names) or len(set(names)) != len(names):
        raise ValueError("Part inventory does not match the archived solids")
    result = {}
    for kind, getter in (("face", "Faces"), ("edge", "Edges")):
        elements = getattr(shape, getter)()
        ordinals = TopTools_IndexedMapOfShape()
        for element in elements:
            ordinals.Add(element.wrapped)
        owners = {}
        for name, solid in zip(names, solids, strict=True):
            for element in getattr(solid, getter)():
                ordinal = ordinals.FindIndex(element.wrapped)
                if ordinal == 0 or ordinal in owners:
                    raise ValueError("A part element must belong to exactly one solid")
                owners[ordinal] = name
        if len(owners) != len(elements):
            raise ValueError("The parts do not cover the archived geometry")
        result.update({f"{kind}-{ordinal:04d}": name for ordinal, name in owners.items()})
    return result


def reference_in_snapshot(reference, identity, parts):
    # Version identity remains root-level. The component namespace is checked separately.
    return (reference.get("part_id") in parts
            and all(reference.get(key) == value for key, value in identity.items() if key != "part_id"))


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
    if not shape.isValid():
        raise ValueError("Invalid snapshot CAD solid")
    if "parts" in index:
        parts = index["parts"]
        if not isinstance(parts, list) or len(parts) < 2 or identity["part_id"] in parts:
            raise ValueError("Invalid multipart inventory")
        owners = part_ids_for_shape(shape, parts)
        actual = {entry["element_id"]: entry["reference"]["part_id"]
                  for key in ("faces", "edges") for entry in index[key]}
        if actual != owners:
            raise ValueError("Geometry index part ownership does not match the archived solids")
    elif len(shape.Solids()) != 1 or any(
        entry["reference"]["part_id"] != identity["part_id"]
        for key in ("faces", "edges") for entry in index[key]
    ):
        raise ValueError("Invalid snapshot CAD solid or geometry namespace")
    return manifest, index, shape


def resolve(directory: Path, reference: dict) -> dict:
    manifest, index, shape = load_snapshot(directory)
    identity = manifest["identity"]
    # Do this before reading an ordinal. Even unchanged faces are not auto-rebound.
    if not reference_in_snapshot(reference, identity, index.get("parts", [identity["part_id"]])):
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
    actual = describe_indexed(element, kind, entry["description"])
    # The index is tied to these exact BREP bytes, not a newly built shape.
    if actual != entry["description"]:
        raise ValueError("Geometry index does not match the stored BREP")
    return {"reference": reference, "description": actual,
            "glb_node": entry["glb_node"], "status": "resolved"}

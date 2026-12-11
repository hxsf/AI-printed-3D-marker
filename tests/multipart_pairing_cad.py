"""Narrow, synthetic two-part checks; no API, network, model or slicing calls."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cadquery as cq

from cad_samples.generate import artifacts, empty_directory, export_step
from cad_samples.mesh import export_meshes
from cad_samples.model import bbox, describe
from cad_samples.part_comparison import compare_snapshots
from cad_samples.snapshot import digest, load_snapshot, part_ids_for_shape, write_json


def derived_snapshot(template, root, version, ids, source_text, shape=None):
    """Freeze a deliberately altered test producer with matching source and mesh."""
    empty_directory(root)
    source, snapshot = root / "source", root / "snapshot"
    shutil.copytree(template.parent / "source", source)
    shutil.copytree(template, snapshot, ignore=shutil.ignore_patterns("comparison"))
    (source / "inventory.json").unlink()
    (source / "model.py").write_text(source_text)
    inventory = artifacts(source)
    write_json(source / "inventory.json", inventory)
    source_hash = hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()
    manifest = json.loads((snapshot / "manifest.json").read_text())
    if shape is not None:
        shape.exportBrep(str(snapshot / "model.brep"))
    saved = cq.Shape.importBrep(str(snapshot / "model.brep"))
    geometry_hash = digest(snapshot / "model.brep")
    identity = {**manifest["identity"], "version": version, "geometry_sha256": geometry_hash,
                "preview_id": "preview-" + hashlib.sha256((version + geometry_hash + source_hash).encode()).hexdigest()}
    owners = part_ids_for_shape(saved, ids)
    mesh = export_meshes(saved, snapshot, identity, part_ids=owners)
    export_step(saved, snapshot / "model.step")
    index = {"schema": "cad-geometry-index/v1", "identity": identity, "parts": ids,
             "units": "mm", "coordinate_system": "right-handed CAD XYZ"}
    for kind, elements in (("face", saved.Faces()), ("edge", saved.Edges())):
        index[kind + "s"] = []
        for ordinal, element in enumerate(elements, 1):
            element_id = f"{kind}-{ordinal:04d}"
            index[kind + "s"].append({"element_id": element_id, "ordinal": ordinal,
                                      "reference": {**identity, "part_id": owners[element_id],
                                                    "kind": kind, "element_id": element_id},
                                      "description": describe(element, kind), **mesh[kind + "s"][element_id]})
    write_json(snapshot / "geometry-index.json", index)
    manifest.update(identity=identity, source={"path": "../source", "sha256": source_hash},
                    parameters={"units": "mm", "test_case": version}, base_preview_id=None,
                    bbox_mm=bbox(saved), volume_mm3=sum(s.Volume() for s in saved.Solids()),
                    artifacts=artifacts(snapshot))
    write_json(snapshot / "manifest.json", manifest)
    load_snapshot(snapshot)
    return snapshot


def run(fixtures, output):
    empty_directory(output)
    before = fixtures / "v1/snapshot"
    original_source = (fixtures / "v1/source/model.py").read_text()
    renamed = derived_snapshot(before, output / "renamed", "renamed-id",
                               ["renamed-block", "bored-plate"], original_source.replace("pose-block", "renamed-block"))
    report = compare_snapshots(before, renamed, output / "renamed-comparison")
    rows = {row["part_id"]: row for row in report["parts"]}
    for name in ("pose-block", "renamed-block"):
        assert rows[name]["classification"] == "unpaired"
        assert rows[name]["reason"] == "part-id-only-on-one-side"
        assert rows[name]["shape_changed"] is None and rows[name]["placement_changed"] is None
    assert rows["bored-plate"]["classification"] == "unchanged"

    baked_paths = []
    for version, x in (("baked-before", -30), ("baked-after", -27)):
        source_text = ("import cadquery as cq\n\ndef make_model(_variant=None):\n"
                       f"    return cq.Compound.makeCompound([cq.Solid.makeBox(18, 16, 6, cq.Vector({x}, 0, 0)),\n"
                       "                                     cq.Solid.makeBox(12, 10, 5, cq.Vector(20, 0, 0))])\n")
        namespace = {}
        exec(compile(source_text, version, "exec"), namespace)
        shape = namespace["make_model"]()
        assert all(s.wrapped.Location().IsIdentity() for s in shape.Solids())
        baked_paths.append(derived_snapshot(before, output / version, version, ["baked-block", "fixed-block"], source_text, shape))
    baked = compare_snapshots(*baked_paths, output / "baked-comparison")
    assert all(row["classification"] == "unpaired" and row["reason"] == "placement-unavailable"
               and row["shape_changed"] is None and row["placement_changed"] is None
               and row["regions"] == {"removed": None, "added": None} for row in baked["parts"])
    assert not baked["artifacts"]

    missing = output / "missing-parts"
    shutil.copytree(before, missing)
    index = json.loads((missing / "geometry-index.json").read_text())
    del index["parts"]
    write_json(missing / "geometry-index.json", index)
    manifest = json.loads((missing / "manifest.json").read_text())
    manifest["artifacts"] = artifacts(missing)
    write_json(missing / "manifest.json", manifest)
    try:
        compare_snapshots(before, missing, output / "invalid-output")
    except ValueError as error:
        missing_error = str(error)
        assert missing_error == "Invalid snapshot CAD solid or geometry namespace"
    else:
        raise AssertionError("Malformed multipart with absent explicit parts was accepted")
    assert not (output / "invalid-output").exists()

    source_checks = []
    for version in ("v1", "v2"):
        directory = fixtures / version
        shape = runpy.run_path(str(directory / "source/model.py"))["make_model"]()
        path = output / f"{version}-source-rebuilt.brep"
        shape.exportBrep(str(path))
        original = digest(directory / "snapshot/model.brep")
        assert digest(path) == original
        assert not (directory / "source/parameters.json").exists()
        source_checks.append({"version": version, "source_sha256": digest(directory / "source/model.py"),
                              "rebuilt_brep_sha256": original, "matches_frozen_brep": True})
    result = {"schema": "cad-part-comparison-negative-evidence/v1", "fixture": str(fixtures),
              "renamed_id": {name: rows[name]["classification"] for name in sorted(rows)},
              "baked_placement": [{"part_id": row["part_id"], "classification": row["classification"],
                                    "reason": row["reason"]} for row in baked["parts"]],
              "missing_parts": {"status": "rejected-before-output", "error": missing_error},
              "archived_python_reproduction": source_checks,
              "scope": "Synthetic two-part frozen CAD only; no HTTP, UI, Agent, model API or slicing"}
    write_json(output / "checks.json", result)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.fixtures, args.output)

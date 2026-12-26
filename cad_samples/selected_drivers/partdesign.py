"""A local producer for one pinned system example. No document or code import API."""

from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from importlib.metadata import version
import json
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import cadquery as cq

from ..freecad_pcb.archive import (PARTDESIGN_UID, fingerprint, finish_snapshot, frozen,
                                  geometry_index)
from ..generate import artifacts, compare_parts, empty_directory
from ..snapshot import digest, write_json
from .partdesign_native import ROOT_SHA256

EXAMPLE = Path("/usr/share/freecad/examples/examples/PartDesignExample.FCStd")
WORKER = Path(__file__).with_name("partdesign_native.py").resolve()
ROOT_BREP = "b67e2d9ebfc48b871e7b35d27958d93d5a298876207f2efc4b144cebfb03979c"
DRIVER = "Pocket.Length"


def pocket_floor(shape, index, depth):
    """Identify the remaining floor of the rectangular cut after the circular cut."""
    matches = []
    for row, face in zip(index["faces"], shape.Faces(), strict=True):
        if (face.geomType() != "PLANE" or face.normalAt().z < 1 - 1e-7
                or not 1633 < face.Area() < 1634):
            continue
        box = face.BoundingBox()
        if (math.dist((box.xmin, box.ymin, box.zmin), (-45, -10, -depth)) < 1e-5
                and math.dist((box.xmax, box.ymax, box.zmax), (55, 10, -depth)) < 1e-5):
            matches.append((row["reference"], face))
    if len(matches) != 1:
        raise ValueError("Expected one Pocket floor on the final Body")
    return matches[0]


def _layout(root, depth, root_sha256=ROOT_SHA256):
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


class _PocketProducer:
    """Shared diagnostics and output format for trusted single-Body producers."""

    @contextmanager
    def record(self, stage, request_id):
        outcome = "failed"
        try:
            yield
            outcome = "ok"
        finally:
            self.diagnostics.append({"request_id": request_id, "stage": stage, "outcome": outcome})

    def _package(self, root, mark, actual, params, source, identity, root_sha256, find_floor, *, binding=None):
        snapshot = root / "snapshot"
        depth = actual["pocket_depth_mm"]
        shape = cq.Shape.importBrep(str(snapshot / "model.brep"))
        if not shape.isValid() or len(shape.Solids()) != 1:
            raise ValueError("Expected one valid Body")
        index = geometry_index(shape, snapshot, identity, parts=["Body"])
        ref, _ = find_floor(shape, index, depth)
        proof = {"driver": DRIVER, "feature": actual["feature"], "pocket_floor_reference": ref,
                 "root_fcstd_sha256": root_sha256, "parent": None, "mark": mark}
        if binding is not None:
            proof["binding"] = binding
        if mark:
            _, _, before = frozen(self._base, self._version, binding=binding)
            diff = compare_parts([("Body", before, shape)], self._version["identity"], identity, snapshot / "diff")
            if len(diff["changes"]) != 1:
                raise ValueError("No change to Body")
            regions = diff["changes"][0]["regions"]
            if regions["added"] or not regions["removed"]:
                raise ValueError("Expected only a Pocket subtraction")
            proof.update(parent=self._version, expected_old_mm=mark["before_mm"], native_checks=self._checks,
                         pocket_depth_mm=depth, floor_z_mm=actual["floor_z_mm"],
                         removed_mm3=regions["removed"]["volume_mm3"])
        kernel = {"FreeCAD": actual["kernel"]["FreeCAD"], "FreeCAD-OCC": actual["kernel"]["OCC"],
                  "cadquery": cq.__version__, "cadquery-ocp": version("cadquery-ocp")}
        return finish_snapshot(root, identity, shape, params, source, kernel, proof, binding=binding)

    def inspect(self):
        with self.record("native_inspect", None):
            archive = frozen(self._base, self._version)
            return self._catalog(*archive, json.loads((self._base / "readback.json").read_bytes()))


class PartDesignTools(_PocketProducer):
    """Retain a host-owned verified copy. Only a numeric depth enters FreeCAD."""

    def __init__(self, root):
        self._root = Path(root).resolve()
        empty_directory(self._root)
        self._base = self._root / "base" / "snapshot"
        self.diagnostics = []
        self._version, _ = self._write(self._base.parent, None)

    def _native(self, snapshot, mark):
        original = self._base / "model.FCStd" if mark else EXAMPLE
        if original.resolve(strict=True) != original or not original.is_file():
            raise ValueError("The trusted PartDesignExample is unavailable")
        data = original.read_bytes()
        if sha256(data).hexdigest() != ROOT_SHA256:
            raise ValueError("Unexpected PartDesignExample digest")
        depth = mark["after_mm"] if mark else 15.0
        rid = mark["request_id"] if mark else "startup"
        with TemporaryDirectory(dir=snapshot.parent) as workspace:
            work = Path(workspace)
            src = work / ("parent.FCStd" if mark else "model.FCStd")
            with src.open("xb") as stream:
                stream.write(data)
            src.chmod(0o400)
            env = {"HOME": workspace, "TMPDIR": workspace, "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin",
                   "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
            try:
                with self.record("freecad_process", rid):
                    subprocess.run(["/usr/bin/python3", "-I", "-B", str(WORKER)], cwd=work, env=env,
                                   input=json.dumps(depth, allow_nan=False), text=True, timeout=45,
                                   capture_output=True, check=True)
            finally:
                log = work / "recomputes"
                if log.exists():
                    self.diagnostics.extend({"request_id": rid, "stage": "recompute", "outcome": value}
                                            for value in log.read_text().splitlines())
            observed = json.loads((work / "observed.json").read_bytes())
            for name in ("model.FCStd", "model.brep"):
                (work / name).rename(snapshot / name)
        actual = observed["readback"]
        if (actual["pocket_depth_mm"] != depth or actual["floor_z_mm"] != -depth
                or actual["native_file_sha256"] != digest(snapshot / "model.FCStd")):
            raise ValueError("Unexpected PartDesign readback")
        if mark:
            if self._checks != observed["checks"]:
                raise ValueError("Fixed PartDesign profiles changed")
        else:
            self._checks = observed["checks"]
        write_json(snapshot / "readback.json", actual)
        return actual

    def _write(self, root, mark):
        snapshot = root / "snapshot"
        snapshot.mkdir(parents=True)
        actual = self._native(snapshot, mark)
        depth = actual["pocket_depth_mm"]
        params, source = _layout(root, depth)
        geometry = digest(snapshot / "model.brep")
        native = actual["native_file_sha256"]
        if not mark and (native != ROOT_SHA256 or geometry != ROOT_BREP):
            raise ValueError("Unexpected PartDesign root geometry")
        seed = [geometry, source, native, depth]
        if mark:
            seed.append(mark)
        identity = {"model_uid": PARTDESIGN_UID, "part_id": "Body", "geometry_sha256": geometry,
                    "version": "partdesign-v2" if mark else "partdesign-v1",
                    "preview_id": "preview-" + fingerprint(seed)}
        return self._package(root, mark, actual, params, source, identity, ROOT_SHA256, pocket_floor)

    def _catalog(self, manifest, index, shape, actual):
        proof = json.loads((self._base / "provenance.json").read_bytes())
        depth = actual["pocket_depth_mm"]
        ref, _ = pocket_floor(shape, index, depth)
        if (self._version["fcstd_sha256"] != ROOT_SHA256 or manifest["identity"]["version"] != "partdesign-v1"
                or actual["native_file_sha256"] != ROOT_SHA256 or actual["type"] != "Length"
                or actual["feature"] != "Pocket" or depth != 15 or actual["floor_z_mm"] != -depth
                or manifest["parameters"]["pocket_depth_mm"] != depth
                or manifest["identity"]["geometry_sha256"] != ROOT_BREP
                or proof["pocket_floor_reference"] != ref or proof["driver"] != DRIVER
                or self._checks["dependents"] != ["Pocket001", "Pocket002"]):
            raise ValueError("PartDesign root mismatch")
        driver = {"name": DRIVER, "value_mm": depth, "range_mm": [15, 17], "editable_feature": "Pocket",
                  "dependents": list(self._checks["dependents"]), "fixed": ["Pad"],
                  "resolution_mm": 0.01, "ops": ["add"], "effect_sign": -1}
        return {"source_version": deepcopy(self._version), "reference": ref, "driver": driver}

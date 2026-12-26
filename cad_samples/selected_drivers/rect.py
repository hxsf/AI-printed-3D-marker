"""Rebuild a trusted rectangular-pocket root using only validated dimensions."""

from copy import deepcopy
from functools import partial
from hashlib import sha256
import json
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from ..freecad_pcb.archive import fingerprint
from ..freecad_pcb.host import _valid_id
from ..generate import empty_directory
from ..model import bbox
from ..snapshot import digest, write_json
from .partdesign import DRIVER, _layout, _PocketProducer
from .rect_input import parse, UnsupportedFCStd
from .rect_values import units100, valid_binding, valid_dims

WORKER = Path(__file__).with_name("rect_native.py").resolve()
CREATE_KIND = "rect-pocket-create-v1"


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


def check_archive(snapshot, version, manifest, index, shape, retained):
    """Check a frozen packet. This does not confer edit rights."""
    proof = json.loads((snapshot / "provenance.json").read_bytes())
    actual = json.loads((snapshot / "readback.json").read_bytes())
    cut = json.loads((snapshot / "section/section.json").read_bytes())
    binding = proof["binding"]
    if (not valid_binding(binding) or (retained is not None and
            (not valid_binding(retained) or binding != retained))):
        raise ValueError("Unexpected pocket binding")
    dims = binding["dims100"]
    length, width, t, _, y, dx, dy, d = dims
    ident = version["identity"]
    uid = ident["model_uid"]
    depth = actual["pocket_depth_mm"]
    z = units100(depth)
    ref, _ = floor(shape, index, depth, dims=dims)
    mark, parent = proof["mark"], proof["parent"]
    native = version["fcstd_sha256"]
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


def _run_native(events, snapshot, dims, target, rid, parent):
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
        try:
            with events.record("freecad_process", rid):
                subprocess.run(["/usr/bin/python3", "-I", "-B", str(WORKER)], cwd=work, env=env,
                               input=json.dumps([dims, target]), text=True, timeout=45,
                               capture_output=True, check=True)
        finally:
            log = work / "recomputes"
            if log.exists():
                events.diagnostics.extend({"request_id": rid, "stage": "recompute", "outcome": state}
                                          for state in log.read_text().splitlines())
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


class RectPocketTools(_PocketProducer):
    """One retained, independently built root. There is no open-by-path API."""

    def __init__(self, root, *, data: bytes, request_id: str, input_sha256: str):
        self.diagnostics = []
        with self.record("static_parse", request_id):
            if not _valid_id(request_id):
                raise UnsupportedFCStd()
            self.__binding = parse(data, input_sha256)
        del data
        self._build(root, request_id)

    @classmethod
    def create(cls, root, *, dims100, request_id, input_sha256):
        """Build a centered pocket from the API's six dimensions and two derived offsets."""
        if not _valid_id(request_id) or not valid_dims(dims100):
            raise ValueError("Invalid pocket specification")
        dims = dims100.copy()
        length, width, _, x, y, dx, dy, _ = dims
        # Exact centering rejects half-grid offsets. The specification uses
        # compact JSON, unlike the existing archive's feature-chain fingerprint.
        spec = json.dumps([CREATE_KIND, dims], separators=(",", ":")).encode("ascii")
        if 2 * x + dx != length or 2 * y + dy != width or sha256(spec).hexdigest() != input_sha256:
            raise ValueError("Inconsistent centered pocket specification")
        tools = cls.__new__(cls)
        tools.diagnostics = []
        tools.__binding = {"kind": "rect-pocket-v1", "input_sha256": input_sha256,
                           "chain_sha256": fingerprint(["Body", "Stock", "Sketch", "Pocket"]), "dims100": dims}
        tools._build(root, request_id)
        return tools

    def _build(self, root, request_id):
        self._request_id = request_id
        self._root = Path(root).resolve()
        empty_directory(self._root)
        self._base = self._root / "base" / "snapshot"
        self._base.parent.mkdir(mode=0o700)
        with self.record("build_root", request_id):
            self._version, _ = self._write(self._base.parent, None)
            self.__pin = deepcopy(self._version)
        for path in self._base.parent.rglob("*"):
            if path.is_file():
                path.chmod(0o400)

    @property
    def binding(self):
        return deepcopy(self.__binding)

    def _retained(self, binding):
        return (valid_binding(binding) and binding == self.__binding and self._version == self.__pin
                and self._base == self._root / "base" / "snapshot")

    def matches(self, pick):
        return (type(pick) is dict and set(pick) == {"cad_reference", "anchor_mm", "manifest_sha256", "binding"}
                and self._retained(pick["binding"]) and pick["manifest_sha256"] == self.__pin["manifest_sha256"])

    def _native(self, snapshot, mark):
        dims = self.__binding["dims100"]
        target, rid = dims[-1], self._request_id
        if mark:
            if (not self.matches(mark["inspection"]) or mark["source_version"] != self.__pin
                    or mark["root_version"] != self.__pin or mark["origin"] is not None
                    or units100(mark["before_mm"]) != dims[-1]):
                raise ValueError("Unexpected native parent")
            target, rid = units100(mark["after_mm"]), mark["request_id"]
            if not dims[-1] < target <= dims[2] - 100:
                raise ValueError("Invalid blind depth")
        parent = None
        if mark:
            original = self._base / "model.FCStd"
            if original.resolve(strict=True) != original or not original.is_file():
                raise ValueError("Missing trusted root")
            parent = original.read_bytes(), self.__pin["fcstd_sha256"]
        actual, checks = _run_native(self, snapshot, dims, target, rid, parent)
        if mark and checks != self._checks:
            raise ValueError("Inconsistent retained root")
        if not mark:
            self._checks = checks
        return actual

    def _write(self, root, mark):
        snapshot = root / "snapshot"
        snapshot.mkdir(parents=True)
        actual = self._native(snapshot, mark)
        depth = actual["pocket_depth_mm"]
        native = actual["native_file_sha256"]
        root_sha = self.__pin["fcstd_sha256"] if mark else native
        params, source = _layout(root, depth, root_sha)
        identity = _identity("local-pocket-" + self._request_id, digest(snapshot / "model.brep"),
                             source, native, depth, self.__binding, mark)
        find_floor = partial(floor, dims=self.__binding["dims100"])
        return self._package(root, mark, actual, params, source, identity, root_sha, find_floor, binding=self.binding)

    def _catalog(self, manifest, index, shape, actual):
        proof = json.loads((self._base / "provenance.json").read_bytes())
        if (not self._retained(proof["binding"])
                or manifest["identity"] != self.__pin["identity"]
                or actual["native_file_sha256"] != self.__pin["fcstd_sha256"]):
            raise ValueError("Root no longer matches retained producer")
        dims = self.__binding["dims100"]
        depth = dims[-1] / 100
        ref, _ = floor(shape, index, depth, dims=dims)
        driver = {"name": DRIVER, "value_mm": depth, "range_mm": [depth, (dims[2] - 100) / 100],
                  "editable_feature": "Pocket", "dependents": [], "fixed": ["Stock", "Sketch"],
                  "frame": "assembly", "axis": "Z", "resolution_mm": 0.01, "ops": ["add"], "effect_sign": -1}
        return {"source_version": deepcopy(self.__pin), "reference": ref, "driver": driver}

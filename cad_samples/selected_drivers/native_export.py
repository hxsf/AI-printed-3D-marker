"""Pack a completed, private rectangular pocket trial without starting CAD.

Geometry was measured by the producer before publication. Verify the exact
pinned bytes of that measurement and its child, never a newly generated file.
"""

from base64 import b64encode
from hashlib import sha256
import json
from pathlib import Path
import stat

from ..freecad_pcb.archive import fingerprint, verify_files
from ..freecad_pcb.host import _ARTIFACTS, _completed, _read, _valid_id
from ..freecad_pcb.selected import lineage
from .rect import RectPocketTools, _identity
from .rect_values import units100, valid_binding
from .verification import VOLUME, _near

EVIDENCE = ("model.glb", "model.stl", "model.brep", "geometry-index.json",
            "provenance.json", "readback.json", "diff/diff.json")
_BASE_FILES = (frozenset(_ARTIFACTS) - {"diff/diff.json"}) | {"model.FCStd", "section/section.brep"}
_CHILD_FILES = _BASE_FILES | {"diff/diff.json", "diff/removed/model.brep",
                              "diff/removed/model.glb", "diff/removed/model.stl"}


def _metadata(data):
    return {"bytes": len(data), "sha256": sha256(data).hexdigest()}


def _manifest(snapshot, version, names):
    raw = _read(snapshot / "manifest.json", limit=65536)
    if sha256(raw).hexdigest() != version["manifest_sha256"]:
        raise ValueError("Native manifest mismatch")
    manifest = json.loads(raw)
    if manifest["identity"] != version["identity"] or set(manifest["artifacts"]) != names:
        raise ValueError("Unexpected native inventory")
    # Check only the fixed producer inventory before verify_files hashes it.
    source = snapshot.parent / "source"
    paths = [snapshot / name for name in names]
    paths.extend(source / name for name in ("inventory.json", "layout.json", "model.py"))
    for path in paths:
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve(strict=True) != path:
            raise ValueError("Unexpected native file")
    return raw, manifest


def _check_edit(tools, job, result, original, manifest, files):
    if (not valid_binding(original["binding"]) or original["binding"] != tools.binding
            or original["root_fcstd_sha256"] != tools._version["fcstd_sha256"]
            or original["pocket_floor_reference"] != job["inspection"]["cad_reference"]):
        raise ValueError("Mismatched root proof")
    _check_child(job, result, manifest, files, tools._version, tools._version,
                 original["pocket_floor_reference"], tools.binding["dims100"][-1])


def _check_child(job, result, manifest, files, root, parent, reference, before):
    base, child = parent["identity"], result["version"]
    proof = json.loads(files["provenance.json"])
    mark, pick = proof["mark"], job["inspection"]
    selection, binding = mark["selection"], pick["binding"]
    length, width, thickness, x, y, dx, dy, initial = binding["dims100"]
    if (not valid_binding(proof["binding"]) or proof["binding"] != binding
            or proof["parent"] != parent or proof["root_fcstd_sha256"] != root["fcstd_sha256"]
            or proof["feature"] != "Pocket"
            or proof["native_checks"] != {"dependents": [], "dims100": [*binding["dims100"][:7], before]}
            or mark["source_version"] != parent or mark["root_version"] != root
            or mark["scope"] != "preview_only" or mark["origin"] != job.get("origin")
            or mark["request_id"] != job["request_id"] or mark["job_sha256"] != result["job_sha256"]
            or fingerprint(mark["inspection"]) != fingerprint(pick)
            or fingerprint(mark["decision"]) != fingerprint(job["decision"])
            or selection["reference"] != reference or selection["feature"] != "Pocket"
            or selection["normal"] != [0, 0, 1]):
        raise ValueError("Native parent or selection mismatch")
    anchor = [*pick["anchor_mm"][:2], -before / 100] if job.get("origin") else pick["anchor_mm"]
    for actual, expected in zip(selection["anchor_mm"], anchor, strict=True):
        _near(actual, expected, 1e-6)

    decision = job["decision"]
    step = units100(decision["operand_mm"])
    after = before + step
    depth = after / 100
    edge = lineage(root, parent, initial / 100, before / 100, depth)
    if (decision["kind"] != "edit" or decision["op"] != "add" or step <= 0 or after > thickness - 100
            or not decision["driver_id"] == result["driver_id"] == proof["driver"] == "Pocket.Length"
            or decision["selection_id"] != result["selection_id"]
            or units100(job["expected_old_mm"]) != before or units100(proof["expected_old_mm"]) != before
            or any(not result[k] == mark[k] == value for k, value in edge.items())):
        raise ValueError("Native trial motion mismatch")

    actual = json.loads(files["readback.json"])
    index = json.loads(files["geometry-index.json"])
    diff = json.loads(files["diff/diff.json"])
    change, = diff["changes"]
    removed = change["regions"]["removed"]
    identity = _identity(base["model_uid"], sha256(files["model.brep"]).hexdigest(),
                         manifest["source"]["sha256"], child["fcstd_sha256"], depth, binding, mark)
    ref = proof["pocket_floor_reference"]
    if (base["version"] != ("rect-pocket-v2" if job.get("origin") else "rect-pocket-v1")
            or base["part_id"] != "Body" or base["model_uid"] != root["identity"]["model_uid"]
            or not child["identity"] == manifest["identity"] == index["identity"] == identity
            or result["candidate_id"] != identity["preview_id"] or identity["version"] != "rect-pocket-v2"
            or identity["geometry_sha256"] == base["geometry_sha256"]
            or manifest["base_preview_id"] != base["preview_id"] or diff["before"] != base or diff["after"] != identity
            or change["part_id"] != "Body" or change["regions"]["added"] is not None
            or not removed or removed["solid_count"] != 1
            or ref["kind"] != "face" or any(ref[k] != value for k, value in identity.items())
            or sum(row["reference"] == ref for row in index["faces"]) != 1
            or actual["native_file_sha256"] != child["fcstd_sha256"]
            or actual["type"] != "Length" or actual["feature"] != "Pocket" or actual["part_id"] != "Body"
            or manifest["parameters"] != {"units": "mm", "pocket_depth_mm": depth}
            or any(units100(row["pocket_depth_mm"]) != after or row["floor_z_mm"] != -depth
                   for row in (result, proof, actual))):
        raise ValueError("Native child readback mismatch")
    _near(manifest["volume_mm3"], (length * width * thickness - dx * dy * after) / 1e6, VOLUME)
    for volume in (result["removed_mm3"], proof["removed_mm3"], removed["volume_mm3"]):
        _near(volume, dx * dy * step / 1e6, VOLUME)
    for key, values in (("min", (x, y, -after)), ("max", (x + dx, y + dy, -before))):
        for coordinate, expected in zip(removed["bbox_mm"][key], values, strict=True):
            _near(coordinate, expected / 100)


def _read_child(output_root, job, result, files, root_version, parent):
    rid = job["request_id"]
    root = Path(output_root).absolute()
    if (not _valid_id(rid) or root.resolve(strict=True) != root
            or result["status"] != "preview_only" or result["origin"] != job.get("origin")
            or result["write_supported"] is not False or result["confirmation_required"] is not True
            or result["parent"] != parent or result["snapshot"] != f"{rid}/candidate/snapshot"
            or result["job_sha256"] != fingerprint(job) or fingerprint(result) != fingerprint(_completed(root, rid))):
        raise ValueError("Not the completed native trial")

    # Neither the receipt's relative path nor manifest keys are file selectors.
    snapshot = root / rid / "candidate" / "snapshot"
    version = result["version"]
    raw, manifest = _manifest(snapshot, version, _CHILD_FILES)
    entries = manifest["artifacts"]
    native = _read(snapshot / "model.FCStd", limit=32768)
    meta = _metadata(native)
    excluded = (job["inspection"]["binding"]["input_sha256"], root_version["fcstd_sha256"], parent["fcstd_sha256"])
    if (meta != entries["model.FCStd"] or meta["sha256"] != version["fcstd_sha256"]
            or meta["sha256"] in excluded
            or set(files) != set(EVIDENCE) or result["artifacts"] != {name: entries[name] for name in _ARTIFACTS}
            or any(_metadata(files[name]) != entries[name] for name in EVIDENCE)):
        raise ValueError("Incomplete or changed native evidence")

    verify_files(snapshot, version)
    return manifest, raw, native


def sealed_native(tools, output_root, job, result, files):
    """Use the producer's typed job, including its native selection ID."""
    if (type(tools) is not RectPocketTools or not tools.matches(job["inspection"])
            or set(job) != {"request_id", "inspection", "decision", "expected_old_mm"}):
        raise ValueError("Unexpected root trial")
    manifest, raw, native = _read_child(output_root, job, result, files, tools._version, tools._version)
    _, base = _manifest(tools._base, tools._version, _BASE_FILES)
    original = _read(tools._base / "provenance.json", limit=65536)
    if _metadata(original) != base["artifacts"]["provenance.json"]:
        raise ValueError("Mismatched root evidence")
    verify_files(tools._base, tools._version)
    _check_edit(tools, job, result, json.loads(original), manifest, files)
    return _encode(raw, native)


def sealed_continuation(output_root, job, result, files, archive):
    """Use the pinned direct parent of this one completed continuation."""
    root, parent = archive["root_version"], archive["version"]
    manifest, raw, native = _read_child(output_root, job, result, files, root, parent)
    _check_child(job, result, manifest, files, root, parent, archive["floor_reference"],
                 units100(job["expected_old_mm"]))
    return _encode(raw, native)


def _encode(raw, native):
    # Encode only the bytes just checked. No path is opened by the encoder.
    return {"schema": "rect-pocket-native/v1", "manifest_base64": b64encode(raw).decode("ascii"),
            "fcstd_base64": b64encode(native).decode("ascii")}

"""One private edit of a server-confirmed rectangular pocket.

The API verifies the ancestry, generation limit and confirmations. The host
receives four files for the direct parent only, plus its independently pinned
base when that differs from the root. Only the new child gets a full snapshot.
"""

from base64 import b64decode, b64encode
from contextlib import contextmanager
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import struct
from tempfile import TemporaryDirectory
from xml.parsers import expat
import zipfile
import zlib

import cadquery as cq
from OCP.BRepExtrema import BRepExtrema_IsInFace

from ..freecad_pcb.archive import fingerprint, finish_snapshot, geometry_index
from ..freecad_pcb.host import _claim, _completed, _valid_id
from ..freecad_pcb.selected import lineage
from ..generate import compare_parts
from ..model import bbox
from ..review.direction import closest_point
from ..review.references import indexed_reference
from ..snapshot import digest
from .native_export import _CHILD_FILES, _metadata
from .partdesign import DRIVER, _layout
from .rect import RectPocketTools, _identity, _run_native, floor
from .rect_input import _document, _parameters
from .rect_values import units100, valid_binding
from .verification import VOLUME, _near, _rect_material, verify_continuation

KIND = "rect-pocket-continue-v1"
MAX_LINE = 384 * 1024
_PICK = ("cad_reference", "anchor_mm", "manifest_sha256", "binding")


class PocketResume:
    """A scoped continuation-only host. It has no import slot or editable root."""

    def __init__(self, project_id, session_id):
        if not _valid_id(project_id) or not _valid_id(session_id):
            raise ValueError("Expected a bound continuation session")
        self.project_id, self.session_id = self._scope = (project_id, session_id)
        self.diagnostics = []
        self._continued = {}

    @contextmanager
    def record(self, stage, request_id):
        outcome = "failed"
        try:
            yield
            outcome = "ok"
        finally:
            self.diagnostics.append({"stage": stage, "request_id": request_id, "outcome": outcome})


def _require(ok):
    if not ok:
        raise ValueError("Invalid private continuation evidence")


def _fields(obj, keys):
    _require(type(obj) is dict and obj.keys() == set(keys.split()))


def _unique(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def strict_json(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=lambda _: _require(False))


def _sha(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value)


def _decode(encoded, maximum):
    _require(type(encoded) is str and 0 < len(encoded) <= 4 * ((maximum + 2) // 3))
    data = b64decode(encoded, validate=True)
    _require(0 < len(data) <= maximum and b64encode(data).decode("ascii") == encoded)
    return data


def _version(value, kind):
    _fields(value, "identity manifest_sha256 fcstd_sha256")
    ident = value["identity"]
    _fields(ident, "model_uid part_id version geometry_sha256 preview_id")
    uid = ident["model_uid"]
    _require(type(uid) is str and uid.startswith("local-pocket-") and _valid_id(uid.removeprefix("local-pocket-"))
             and ident["part_id"] == "Body" and ident["version"] == kind
             and re.fullmatch(r"preview-[0-9a-f]{64}", ident["preview_id"])
             and _sha(ident["geometry_sha256"]) and _sha(value["manifest_sha256"])
             and _sha(value["fcstd_sha256"]))
    return ident


def _source_hash(root_hash, depth):
    # Check the two deterministic declarations of _layout in memory. No source
    # is loaded or executed. Every child layout declares the root's native digest.
    params = {"units": "mm", "pocket_depth_mm": depth}
    layout = (json.dumps(params, indent=2, sort_keys=True) + "\n").encode()
    return fingerprint({"layout.json": _metadata(layout),
                        "model.py": _metadata(f'ROOT_SHA256 = "{root_hash}"\n'.encode())})


def _inspect(pick, root):
    _fields(pick, "intent session_id message_id attachment_id source_context manifest_sha256 cad_identity "
                  "reference cad_reference feature driver missing_measurements write_supported binding "
                  "anchor_mm normal")
    ident = root["identity"]
    context, ref, binding = pick["source_context"], pick["cad_reference"], pick["binding"]
    _fields(context, "base_preview_id source_commit_id expected_input_revision")
    _require(_valid_id(context["base_preview_id"]) and type(context["expected_input_revision"]) is int
             and context["expected_input_revision"] == 1 and re.fullmatch("[0-9a-f]{40}", context["source_commit_id"])
             and type(pick["message_id"]) is int and pick["message_id"] > 0
             and type(pick["attachment_id"]) is str and 0 < len(pick["attachment_id"]) <= 128
             and valid_binding(binding) and pick["manifest_sha256"] == root["manifest_sha256"]
             and pick["cad_identity"] == ident and re.fullmatch(r"face-[0-9]{4}", ref["element_id"])
             and ref == {**ident, "kind": "face", "element_id": ref["element_id"]}
             and pick["reference"] == {"preview_id": context["base_preview_id"], "kind": "face",
                                       "entity_id": "Body/" + ref["element_id"]})
    x, y, dx, dy, initial = binding["dims100"][3:]
    anchor = pick["anchor_mm"]
    _require(type(anchor) is list and len(anchor) == 3
             and all(type(n) in (int, float) and math.isfinite(n) for n in anchor)
             and x / 100 < anchor[0] < (x + dx) / 100 and y / 100 < anchor[1] < (y + dy) / 100
             and abs(anchor[2] + initial / 100) <= 1e-5 and pick["normal"] == [0, 0, 1]
             and all(type(n) in (int, float) for n in pick["normal"])
             and pick["feature"] == "Pocket" and pick["missing_measurements"] == ["operand_mm"]
             and pick["intent"] == "inspect" and pick["write_supported"] is False
             and units100(pick["driver"]["value_mm"]) == initial
             and pick["driver"] == {"name": DRIVER, "value_mm": initial / 100,
                                   "frame": "assembly", "axis": "Z", "dependents": []})
    native = root["fcstd_sha256"]
    _require(ident == _identity(ident["model_uid"], ident["geometry_sha256"],
                                _source_hash(native, initial / 100), native, initial / 100, binding, None))


def live_pin(version, inspection, base_preview_id):
    """Bind a sealed child to its original pick and the CAD version it was cut from."""
    return fingerprint([version, inspection, base_preview_id])


def _request(owner, tools, job):
    _fields(job, "kind project_id request_id inspection origin expected_old_mm decision lineage parent_archive")
    a, pick, origin = job["parent_archive"], job["inspection"], job["origin"]
    extended = "source_base_preview_id" in a
    _fields(a, "root_version version confirmation_id floor_reference "
               "manifest_base64 fcstd_base64 brep_base64 index_base64"
               + (" source_base_preview_id" if extended else ""))
    _require(job["kind"] == KIND and job["project_id"] == owner.project_id
             and pick["session_id"] == owner.session_id and _valid_id(job["request_id"])
             and _valid_id(a["confirmation_id"]) and _valid_id(origin["request_id"]))
    root, parent = a["root_version"], a["version"]
    r, p = _version(root, "rect-pocket-v1"), _version(parent, "rect-pocket-v2")
    # Only the trusted API supplies this edge. Never infer it from the
    # manifest under examination or the order of the host's local results.
    source_base = a.get("source_base_preview_id", r["preview_id"])
    if extended:
        _require(type(source_base) is str and re.fullmatch(r"preview-[0-9a-f]{64}", source_base)
                 and source_base not in (r["preview_id"], p["preview_id"]))
    _inspect(pick, root)
    binding = pick["binding"]
    _require(r["model_uid"] == p["model_uid"] and r["preview_id"] != p["preview_id"]
             and r["geometry_sha256"] != p["geometry_sha256"]
             and len({binding["input_sha256"], root["fcstd_sha256"], parent["fcstd_sha256"]}) == 3
             and len({job["request_id"], origin["request_id"], r["model_uid"].removeprefix("local-pocket-")}) == 3
             and origin == {"kind": "candidate", "request_id": origin["request_id"],
                            "candidate_id": p["preview_id"], "manifest_sha256": parent["manifest_sha256"]})
    if type(tools) is RectPocketTools:
        _require(owner._prepared == (owner.project_id, owner.session_id, tools) and owner.tools is tools
                 and tools._version == root and tools.matches({k: pick[k] for k in _PICK})
                 and job["request_id"] not in owner._receipts
                 and owner._children.get(origin["request_id"]) == live_pin(parent, pick, source_base))
    else:
        _require(type(tools) is PocketResume and tools is owner
                 and tools._scope == (owner.project_id, owner.session_id))
    decision, edge = job["decision"], job["lineage"]
    step = units100(decision["operand_mm"])
    before, initial = units100(job["expected_old_mm"]), binding["dims100"][-1]
    _require(_sha(decision["selection_id"]) and decision == {
        "kind": "edit", "selection_id": decision["selection_id"], "driver_id": DRIVER,
        "op": "add", "operand_mm": step / 100})
    _require(initial < before < before + step <= binding["dims100"][2] - 100)
    _fields(edge, "root_id parent_id before_mm after_mm step_mm total_mm")
    _require(edge["root_id"] == pick["source_context"]["base_preview_id"] and edge["parent_id"] == p["preview_id"]
             and [units100(edge[k]) for k in ("before_mm", "after_mm", "step_mm", "total_mm")]
             == [before, before + step, step, before + step - initial])
    return before, before + step, source_base


def _check_generated(data, dims):
    """Inspect the fixed generated child schema before handing its exact bytes to FreeCAD."""
    try:
        doc, members = _document(data)
        # After saveAs the generated sketch explicitly stores Engine Plane (1).
        # Require that exact encoding and enum list, then use the closed common
        # property checks on the detached XML tree. Never change a ZIP member,
        # run the upload parser or accept a user-selected document here.
        prop = doc.find("./ObjectData/Object[@name='Sketch']/Properties/Property[@name='AttacherEngine']")
        engines = ["Engine 3D", "Engine Plane", "Engine Line", "Engine Point"]
        _require(prop is not None and len(prop) == 2 and prop[0].attrib == {"value": "1", "CustomEnum": "true"}
                 and [e.attrib["value"] for e in prop[1]] == engines)
        prop[0].set("value", "0")
        chain, observed = _parameters(doc, members)
        _require(chain == fingerprint(["Body", "Stock", "Sketch", "Pocket"]) and observed == dims)
        with zipfile.ZipFile(BytesIO(data)) as archive:
            _require(archive.testzip() is None)
    except (ValueError, TypeError, KeyError, IndexError, struct.error, zipfile.BadZipFile,
            zlib.error, expat.ExpatError, NotImplementedError, OverflowError):
        raise ValueError("Unexpected archived child structure") from None


def _restore(job, before, source_base):
    a = job["parent_archive"]
    root, parent = a["root_version"], a["version"]
    binding = job["inspection"]["binding"]
    raw = _decode(a["manifest_base64"], 65536)
    _require(sha256(raw).hexdigest() == parent["manifest_sha256"])
    manifest = strict_json(raw)
    _fields(manifest, "schema identity base_preview_id units parameters source kernel meshing "
                      "bbox_mm volume_mm3 artifacts")
    entries = manifest["artifacts"]
    _fields(manifest["bbox_mm"], "min max")
    _fields(manifest["kernel"], "FreeCAD FreeCAD-OCC cadquery cadquery-ocp")
    source = _source_hash(root["fcstd_sha256"], before / 100)
    _require(manifest["schema"] == "cad-sample-snapshot/v1" and manifest["identity"] == parent["identity"]
             and manifest["base_preview_id"] == source_base
             and manifest["parameters"] == {"units": "mm", "pocket_depth_mm": before / 100}
             and units100(manifest["parameters"]["pocket_depth_mm"]) == before
             and manifest["units"] == {"CAD": "mm", "STL": "mm", "GLB": "m"}
             and manifest["source"] == {"path": "../source", "sha256": source}
             and manifest["meshing"] == {"linear_deflection_mm": .05, "angular_deflection_radians": .12}
             and all(type(v) is str and v for v in manifest["kernel"].values())
             and type(entries) is dict and entries.keys() == _CHILD_FILES)
    for entry in entries.values():
        _fields(entry, "bytes sha256")
        _require(type(entry["bytes"]) is int and entry["bytes"] > 0 and _sha(entry["sha256"]))
    data = _decode(a["fcstd_base64"], 32768)
    brep = _decode(a["brep_base64"], 65536)
    index_raw = _decode(a["index_base64"], 65536)
    _require(entries["model.FCStd"] == _metadata(data)
             and entries["model.FCStd"]["sha256"] == parent["fcstd_sha256"]
             and entries["model.brep"] == _metadata(brep)
             and entries["model.brep"]["sha256"] == parent["identity"]["geometry_sha256"]
             and entries["geometry-index.json"] == _metadata(index_raw))
    dims = [*binding["dims100"][:7], before]
    _check_generated(data, dims)
    index = strict_json(index_raw)
    _fields(index, "schema identity units coordinate_system faces edges")
    _require(index["identity"] == parent["identity"] and index["schema"] == "cad-geometry-index/v1"
             and index["units"] == "mm" and index["coordinate_system"] == "right-handed CAD XYZ"
             and len(index["faces"]) == 11 and len(index["edges"]) == 24)
    shape = cq.Shape.importBrep(BytesIO(brep))
    _require(shape.isValid() and len(shape.Solids()) == 1)
    # The exporter emits face nodes in BREP order, then straight edges.
    # Check the index without rebuilding meshes or requiring unarchived files.
    node = triangles = 0
    for kind, elements in (("face", shape.Faces()), ("edge", shape.Edges())):
        extra = "triangle_count stl_triangle_start" if kind == "face" else "segment_count"
        for i, (row, element) in enumerate(zip(index[kind + "s"], elements, strict=True), 1):
            _fields(row, "element_id ordinal glb_node description reference " + extra)
            _require(row["reference"]["part_id"] == "Body" and row["glb_node"] == node
                     and all(type(row[k]) is int for k in ("ordinal", "glb_node", *extra.split())))
            indexed_reference(row, element, parent["identity"], kind, i)
            if kind == "face":
                _require(row["stl_triangle_start"] == triangles and row["triangle_count"] > 0)
                triangles += row["triangle_count"]
            else:
                _require(element.geomType() == "LINE" and row["segment_count"] == 1)
            node += 1
    _require(entries["model.stl"]["bytes"] == 84 + 50 * triangles)
    _rect_material(shape, before / 100, dims)
    _near(shape.Volume(), manifest["volume_mm3"], VOLUME)
    box = bbox(shape)
    for key in ("min", "max"):
        _near(math.dist(box[key], manifest["bbox_mm"][key]), 0)
    return data, (manifest, index, shape)


def _project(job, old, before):
    pick, a = job["inspection"], job["parent_archive"]
    ref, face = floor(old[2], old[1], before / 100, dims=pick["binding"]["dims100"])
    _require(ref == a["floor_reference"] and ref != pick["cad_reference"])
    point = [*pick["anchor_mm"][:2], -before / 100]
    _, nearest = closest_point(face, point, 1e-5)
    _require(nearest.SupportTypeShape2(1) == BRepExtrema_IsInFace)
    actual = list(cq.Vector(nearest.PointOnShape2(1)).toTuple())
    _near(math.dist(point, actual), 0, 1e-6)
    _near(math.dist(face.normalAt().toTuple(), (0, 0, 1)), 0, 1e-7)
    return {"feature": "Pocket", "reference": ref, "anchor_mm": actual, "normal": list(pick["normal"])}


def _task(job, selection):
    a = job["parent_archive"]
    pick = {k: job["inspection"][k] for k in _PICK}
    token = fingerprint([a["root_version"], a["version"], job["origin"], a["confirmation_id"], pick, selection])
    return {"request_id": job["request_id"], "inspection": pick, "origin": job["origin"],
            "expected_old_mm": job["expected_old_mm"], "decision": {**job["decision"], "selection_id": token}}


def write_depth_child(events, stage, before_shape, data, mark):
    """Only the direct parent's bytes enter the worker. The root binding and source pin stay frozen."""
    snapshot = stage / "snapshot"
    snapshot.mkdir(parents=True)
    binding = mark["inspection"]["binding"]
    root, parent = mark["root_version"], mark["source_version"]
    root_hash = root["fcstd_sha256"]
    dims = [*binding["dims100"][:7], units100(mark["before_mm"])]
    actual, checks = _run_native(events, snapshot, dims, units100(mark["after_mm"]), mark["request_id"],
                                 (data, parent["fcstd_sha256"]))
    depth, native = actual["pocket_depth_mm"], actual["native_file_sha256"]
    _require(native not in (root_hash, binding["input_sha256"], parent["fcstd_sha256"]))
    params, source = _layout(stage, depth, root_hash)
    identity = _identity(parent["identity"]["model_uid"], digest(snapshot / "model.brep"),
                         source, native, depth, binding, mark)
    body = cq.Shape.importBrep(str(snapshot / "model.brep"))
    _require(body.isValid() and len(body.Solids()) == 1)
    index = geometry_index(body, snapshot, identity, parts=["Body"])
    ref, _ = floor(body, index, depth, dims=dims)
    diff = compare_parts([("Body", before_shape, body)], parent["identity"], identity, snapshot / "diff")
    change, = diff["changes"]
    regions = change["regions"]
    _require(regions["added"] is None and regions["removed"])
    proof = {"driver": DRIVER, "feature": "Pocket", "pocket_floor_reference": ref,
             "root_fcstd_sha256": root_hash, "parent": parent, "mark": mark, "binding": binding,
             "expected_old_mm": mark["before_mm"], "native_checks": checks, "pocket_depth_mm": depth,
             "floor_z_mm": actual["floor_z_mm"], "removed_mm3": regions["removed"]["volume_mm3"]}
    kernel = {"FreeCAD": actual["kernel"]["FreeCAD"], "FreeCAD-OCC": actual["kernel"]["OCC"],
              "cadquery": cq.__version__, "cadquery-ocp": version("cadquery-ocp")}
    return finish_snapshot(stage, identity, body, params, source, kernel, proof, binding=binding)[0]


def _compute(events, task, trial, a, old, data, selection, before, after, source_base):
    rid = task["request_id"]
    root, parent = a["root_version"], a["version"]
    initial = task["inspection"]["binding"]["dims100"][-1]
    edge = lineage(root, parent, initial / 100, before / 100, after / 100)
    mark = {"scope": "preview_only", "root_version": root, "source_version": parent,
            "origin": task["origin"], "request_id": rid, "inspection": task["inspection"],
            "selection": selection, "decision": task["decision"], "job_sha256": trial.job_sha256, **edge}
    with TemporaryDirectory(dir=trial.directory) as temp:
        stage = Path(temp) / "candidate"
        with events.record("edit", rid):
            child = write_depth_child(events, stage, old[2], data, mark)
        with events.record("verify", rid):
            result = verify_continuation(old, mark, (stage / "snapshot", child),
                                         source_base_preview_id=source_base)
        stage.rename(trial.directory / "candidate")
    return {"status": "preview_only", "write_supported": False, "confirmation_required": True,
            "version": child, "parent": parent, "origin": task["origin"], "driver_id": DRIVER,
            "selection_id": task["decision"]["selection_id"], "driver": DRIVER,
            "model": "model.glb", "diff": "diff/diff.json", "section": "section/section.json", **result, **edge}


def continue_candidate(owner, tools, job, api_port, output_root, current):
    """Called only on the enabled anonymous channel. Never adopt a claim from another host."""
    before, after, source_base = _request(owner, tools, job)
    rid, root = job["request_id"], Path(output_root).absolute()
    _require(root.resolve() == root and (type(tools) is PocketResume or not root.is_relative_to(tools._root)))
    key = (root, api_port, fingerprint(job))
    if rid in owner._continued:
        prior, receipt_hash, selection = owner._continued[rid]
        _require(prior == key and receipt_hash is not None)
        result = _completed(root, rid)
        _require(fingerprint(result) == receipt_hash)
        return result, _task(job, selection)

    _require(not os.path.lexists(root / rid) and not os.path.lexists(root / f".{rid}.claim"))
    owner._continued[rid] = (key, None, None)
    with tools.record("reproject", rid):
        _require(current(api_port, job["inspection"]))
    with tools.record("restore", rid):
        data, old = _restore(job, before, source_base)
    with tools.record("native_inspect", rid):
        selection = _project(job, old, before)
    task = _task(job, selection)
    result = _claim(task, root, lambda frozen, trial: _compute(
        tools, frozen, trial, job["parent_archive"], old, data, selection, before, after, source_base))
    _require(result["status"] == "preview_only" and result["job_sha256"] == fingerprint(task)
             and result["selection_id"] == task["decision"]["selection_id"])
    owner._continued[rid] = (key, fingerprint(result), selection)
    return result, task

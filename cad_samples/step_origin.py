"""Fixed OCCT producer for a narrow, self-contained AP214 solid profile."""
import base64
import hashlib
import importlib.metadata
import json
import math
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

if __name__ == "__main__":
    import resource

    if sys.argv[1:]:
        raise SystemExit("Only stdin is accepted")
    # Set ceilings before loading the native kernel. Wall time and process
    # group cleanup are supervised independently by the Worker.
    for kind, cap in ((resource.RLIMIT_CPU, 20), (resource.RLIMIT_AS, 2 * 1024**3),
                      (resource.RLIMIT_FSIZE, 12 * 1024**2), (resource.RLIMIT_CORE, 0)):
        soft, hard = resource.getrlimit(kind)
        bound = min(x for x in (soft, hard, cap) if x != resource.RLIM_INFINITY)
        resource.setrlimit(kind, (bound, bound))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cadquery as cq
from OCP.IFSelect import IFSelect_RetDone
from OCP.STEPControl import STEPControl_Reader
from OCP.TColStd import TColStd_SequenceOfAsciiString
from cad_samples.generate import artifacts
from cad_samples.mesh import export_meshes
from cad_samples.model import bbox, describe
from cad_samples.snapshot import digest, load_snapshot, write_json

LIMIT = 512 * 1024

# Only the simple analytic subset emitted by the synthetic producer. No
# assemblies, linked documents, external references, macros or encoded names.
TOKENS = set("""
ADVANCED_BREP_SHAPE_REPRESENTATION ADVANCED_FACE APPLICATION_CONTEXT APPLICATION_PROTOCOL_DEFINITION
AXIS2_PLACEMENT_2D AXIS2_PLACEMENT_3D CARTESIAN_POINT CIRCLE CLOSED_SHELL CONICAL_SURFACE
CONVERSION_BASED_UNIT DIMENSIONAL_EXPONENTS LENGTH_MEASURE_WITH_UNIT
CYLINDRICAL_SURFACE DEFINITIONAL_REPRESENTATION DIRECTION EDGE_CURVE EDGE_LOOP FACE_BOUND FACE_OUTER_BOUND
GEOMETRIC_REPRESENTATION_CONTEXT GLOBAL_UNCERTAINTY_ASSIGNED_CONTEXT GLOBAL_UNIT_ASSIGNED_CONTEXT
LENGTH_MEASURE LENGTH_UNIT LINE MANIFOLD_SOLID_BREP NAMED_UNIT ORIENTED_EDGE PARAMETRIC_REPRESENTATION_CONTEXT
PCURVE PLANE PLANE_ANGLE_UNIT PRODUCT PRODUCT_CONTEXT PRODUCT_DEFINITION PRODUCT_DEFINITION_CONTEXT
PRODUCT_DEFINITION_FORMATION PRODUCT_DEFINITION_SHAPE PRODUCT_RELATED_PRODUCT_CATEGORY REPRESENTATION_CONTEXT
SEAM_CURVE SHAPE_DEFINITION_REPRESENTATION SI_UNIT SOLID_ANGLE_UNIT SURFACE_CURVE UNCERTAINTY_MEASURE_WITH_UNIT
VECTOR VERTEX_POINT E F T METRE MILLI PCURVE_S1 PCURVE_S2 RADIAN STERADIAN
""".split())


def check_profile(raw):
    if not 0 < len(raw) <= LIMIT or b"/" in raw or b"\\" in raw:
        raise ValueError("Expected a standalone STEP")
    text = raw.decode("ascii")
    if not re.search(r"FILE_SCHEMA\s*\(\s*\(\s*'AUTOMOTIVE_DESIGN[ {]", text):
        raise ValueError("Expected AP214")
    plain = re.sub(r"'[^']*'", "''", text)
    records = [record.strip() for record in plain.split(";")]
    if (records[:2] != ["ISO-10303-21", "HEADER"] or records[5:7] != ["ENDSEC", "DATA"]
            or records[-3:] != ["ENDSEC", "END-ISO-10303-21", ""]
            or [x.partition("(")[0].strip() for x in records[2:5]] != ["FILE_DESCRIPTION", "FILE_NAME", "FILE_SCHEMA"]):
        raise ValueError("Unexpected STEP sections")
    entities = records[7:-3]
    if not 1 <= len(entities) <= 12000 or any(not re.match(r"#[0-9]{1,7}\s*=", x) for x in entities):
        raise ValueError("Unexpected STEP records")
    data = " ".join(entities)
    numbers = {record.partition("=")[0].strip() for record in entities}
    if len(numbers) != len(entities) or not set(re.findall(r"#[0-9]+", data)) <= numbers:
        raise ValueError("Duplicate or unresolved STEP record")
    words = re.findall(r"[A-Za-z_][A-Za-z_0-9]*", data)
    if (not set(words) <= TOKENS or words.count("MANIFOLD_SOLID_BREP") != 1
            or words.count("CLOSED_SHELL") != 1 or words.count("PRODUCT") != 1
            or not re.search(r"SI_UNIT\s*\(\s*\.MILLI\.\s*,\s*\.METRE\.\s*\)", data)):
        raise ValueError("Expected one supported solid")
    # A conversion-based inch file also contains a millimetre SI entity.
    # Require the pinned writer's explicit scale as well as OCCT's declaration.
    conversions = words.count("CONVERSION_BASED_UNIT")
    if words.count("GLOBAL_UNIT_ASSIGNED_CONTEXT") != 1 or words.count("LENGTH_UNIT") != 1 + conversions:
        raise ValueError("Expected a single length context")
    if conversions:
        if (conversions != 1 or words.count("LENGTH_MEASURE_WITH_UNIT") != 1
                or not re.search(r"LENGTH_MEASURE_WITH_UNIT\s*\(\s*25\.40*\s*,", data)):
            raise ValueError("Only inch conversion to millimetres is supported")
        return "INCH"
    return "millimetre"


def one_solid(path, expected_unit=None):
    reader = STEPControl_Reader()
    if reader.ReadFile(str(path)) != IFSelect_RetDone:
        raise ValueError("Invalid STEP exchange")
    if expected_unit is not None:
        lengths = TColStd_SequenceOfAsciiString()
        reader.FileUnits(lengths, TColStd_SequenceOfAsciiString(), TColStd_SequenceOfAsciiString())
        if lengths.Length() != 1 or lengths.Value(1).ToCString() != expected_unit:
            raise ValueError("Missing, mixed or unsupported STEP length units")
    # Set transfer units only after ReadFile has created the model.
    reader.SetSystemLengthUnit(1.0)
    model = reader.WS().Model()
    if (model.GlobalCheck().NbFails() or any(model.IsErrorEntity(i) for i in range(1, model.NbEntities() + 1))
            or reader.NbRootsForTransfer() != 1
            or reader.TransferRoots() != 1 or reader.NbShapes() != 1):
        raise ValueError("Expected exactly one transferable STEP root")
    shape = cq.Shape.cast(reader.OneShape())
    # Never pull the first solid out of an assembly or discard other topology.
    if shape.ShapeType() != "Solid" or not shape.isValid():
        raise ValueError("Expected one valid STEP solid")
    bounds = bbox(shape)
    volume = shape.Volume()
    if (not math.isfinite(volume) or volume <= 0 or len(shape.Faces()) > 256 or len(shape.Edges()) > 1024
            or not all(abs(x) <= 10000 for corner in bounds.values() for x in corner)):
        raise ValueError("Outside the STEP preview budget")
    return shape


def prepare(raw, folder):
    unit = check_profile(raw)
    sha = hashlib.sha256(raw).hexdigest()
    step = folder / "origin.step"
    step.write_bytes(raw)
    brep = folder / "model.brep"
    one_solid(step, unit).exportBrep(str(brep))
    identity = dict(model_uid="step-" + sha, part_id="solid", version="step-frozen-v1",
                    preview_id="step-" + digest(brep), geometry_sha256=digest(brep))
    shape = cq.Shape.importBrep(str(brep))
    mesh = export_meshes(shape, folder, identity)
    shape = cq.Shape.importBrep(str(brep))
    index = dict(schema="cad-geometry-index/v1", units="mm", coordinate_system="right-handed CAD XYZ",
                 identity=identity, faces=[], edges=[])
    for kind, elements in (("face", shape.Faces()), ("edge", shape.Edges())):
        for ordinal, element in enumerate(elements, 1):
            key = f"{kind}-{ordinal:04d}"
            reference = dict(identity, kind=kind, element_id=key)
            index[kind+"s"].append(dict(element_id=key, ordinal=ordinal, reference=reference,
                                         description=describe(element, kind), **mesh[kind+"s"][key]))
    write_json(folder / "geometry-index.json", index)
    manifest = dict(schema="cad-sample-snapshot/v1", identity=identity, base_preview_id=None,
                    source=dict(kind="frozen_step", path=step.name, sha256=sha,
                                byte_length=len(raw), read_only=True),
                    units=dict(CAD="mm", STL="mm", GLB="m"), parameters=dict(units="mm"),
                    kernel={"cadquery": cq.__version__, "cadquery-ocp": importlib.metadata.version("cadquery-ocp")},
                    meshing=dict(linear_deflection_mm=0.05, angular_deflection_radians=0.12),
                    volume_mm3=shape.Volume(), bbox_mm=bbox(shape), artifacts=artifacts(folder))
    write_json(folder / "manifest.json", manifest)
    if sum(item["bytes"] for item in manifest["artifacts"].values()) > 8 * 1024 * 1024:
        raise ValueError("Snapshot exceeds archive budget")
    load_snapshot(folder)

    def encode(name):
        return base64.b64encode((folder / name).read_bytes()).decode("ascii")

    return dict(manifest_base64=encode("manifest.json"), source_files={},
                artifacts={key: encode(key) for key in manifest["artifacts"]})


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        json.dump(prepare(sys.stdin.buffer.read(LIMIT + 1), Path(tmp)), sys.stdout, allow_nan=False)

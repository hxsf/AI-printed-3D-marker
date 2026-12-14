"""Unit acceptance for the real STEP Worker, independent of camera fit."""
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import subprocess
from uuid import uuid4

import cadquery as cq
from OCP.IFSelect import IFSelect_RetDone
from OCP.Interface import Interface_Static
from OCP.STEPControl import STEPControl_AsIs, STEPControl_Reader, STEPControl_Writer
from OCP.TColStd import TColStd_SequenceOfAsciiString

import http_contract


def close(values, expected, tolerance=1e-7):
    assert all(abs(x - y) < tolerance for x, y in zip(values, expected, strict=True)), (values, expected)


def export(solid, path, unit, scale):
    # In the pinned runtime exportStep(unit=...) does not set write.step.unit.
    # Set both the STEP declaration and the numeric length used in transfer.
    writer = STEPControl_Writer()
    key = "write.step.unit"
    previous = Interface_Static.CVal_s(key)
    try:
        assert Interface_Static.SetCVal_s(key, unit)
        writer.Model().SetLocalLengthUnit(1.0)
        writer.Model().SetWriteLengthUnit(scale)
        assert writer.Transfer(solid.wrapped, STEPControl_AsIs) == IFSelect_RetDone
        assert writer.Write(str(path)) == IFSelect_RetDone
    finally:
        assert Interface_Static.SetCVal_s(key, previous)
    raw = path.read_bytes()
    reader = STEPControl_Reader()
    assert reader.ReadFile(str(path)) == IFSelect_RetDone
    seq = TColStd_SequenceOfAsciiString
    names = seq()
    reader.FileUnits(names, seq(), seq())
    assert names.Length() == 1 and names.Value(1).ToCString() == ("INCH" if unit == "INCH" else "millimetre")
    [radius] = re.findall(rb"CYLINDRICAL_SURFACE\('',#\d+,([0-9.]+)\)", raw)
    close([float(radius)], [3.175 / scale])
    if unit == "INCH":
        assert b"CONVERSION_BASED_UNIT('INCH'," in raw and b"LENGTH_MEASURE_WITH_UNIT(25.4," in raw
    else:
        assert b"SI_UNIT(.MILLI.,.METRE.)" in raw and b"CONVERSION_BASED_UNIT" not in raw
    return raw


def world_bounds(glb):
    # Load the real archived scene; precise=True walks transformed vertices,
    # rather than trusting manifest or glTF accessor min/max.
    script = """
        import { readFileSync } from 'node:fs';
        import { Box3 } from 'three';
        import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
        const bytes = readFileSync(0);
        const buffer = bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
        const { scene } = await new GLTFLoader().parseAsync(buffer, '');
        scene.updateMatrixWorld(true);
        const box = new Box3().setFromObject(scene, true);
        console.log(JSON.stringify([...box.min.toArray(), ...box.max.toArray()]));
    """
    return json.loads(subprocess.check_output(["node", "--input-type=module", "-e", script],
                                              cwd=http_contract.ROOT / "web", input=glb, timeout=15))


def verify_units(client, put, settled):
    request = client.request
    solid = cq.Solid.makeBox(50.8, 25.4, 12.7).cut(cq.Solid.makeCylinder(3.175, 16, (12.7, 9.525, -1)))
    [part] = solid.Solids()
    scratch = Path(client.temp.name)
    saved = []
    for unit, scale in (("MM", 1.0), ("INCH", 25.4)):
        raw = export(part, scratch / f"{unit}.step", unit, scale)
        receipt = put(str(uuid4()), raw)
        assert settled(receipt, "ready")["exit_code"] == 0
        session = "/v1/sessions/" + receipt["session_id"]
        [p] = request("GET", session + "/previews")
        preview = "/v1/previews/" + p["id"]
        assert request("GET", preview + "/artifacts/origin.step", raw=True) == raw
        digest = sha256(raw).hexdigest()
        assert receipt["sha256"] == digest == p["cad_identity"]["model_uid"].removeprefix("step-")
        brep = request("GET", preview + "/artifacts/model.brep", raw=True)
        assert sha256(brep).hexdigest() == p["cad_identity"]["geometry_sha256"]
        path = scratch / f"{unit}.brep"
        path.write_bytes(brep)
        native = cq.Shape.importBrep(str(path))
        box = native.BoundingBox()
        extents = [box.xlen, box.ylen, box.zlen]
        close(extents, [50.8, 25.4, 12.7])
        close([native.Volume()], [(50.8 * 25.4 - math.pi * 3.175**2) * 12.7])
        bounds = world_bounds(request("GET", preview + "/model.glb", raw=True))
        close(bounds, [0, 0, -0.0254, 0.0508, 0.0127, 0], 1e-8)
        query = dict(operation="section", section_id=str(uuid4()), revision=1,
                     origin_mm=[0, 0, 6.35], normal=[0, 0, 1])
        result = request("POST", preview + "/cad-review", query)["result"]
        assert result["identity"] == p["cad_identity"]
        [circle] = [e for e in result["edges"] if e["geometry_type"] == "CIRCLE"]
        assert circle["closed"]
        close(circle["centre_mm"], [12.7, 9.525, 6.35])
        close([circle["radius_mm"] * 2, circle["length_mm"]], [6.35, math.pi * 6.35])
        # Resolve the circle separately for each cut. No cross-file ordinal mapping.
        source = dict(kind="section_contour", section_id=query["section_id"], name="偏心孔",
                      revision=1, brep_sha256=result["brep"]["sha256"], edge_ordinal=circle["brep_edge_ordinal"],
                      view=dict(x=0, y=0, zoom=1, flipped=False),
                      plane=dict(origin=query["origin_mm"], normal=query["normal"],
                                 horizontal_axis=[1, 0, 0], vertical_axis=[0, 1, 0]))
        ref = dict(id=str(uuid4()), preview_id=p["id"], source=source)
        msg = dict(submission_id=str(uuid4()), text="Ø6.35", attachments=[ref])
        note = request("POST", session + "/messages", msg, 201)
        assert note["attachments"][0]["source"]["section"]["identity"] == p["cad_identity"]
        saved.append((session, preview, digest, query, result, note))
        print("PASS units", unit, digest, "native mm", extents, "world m", bounds,
              "diameter mm", 2 * circle["radius_mm"], "centre mm", circle["centre_mm"], p["id"])
    assert saved[0][2] != saved[1][2] and saved[0][1] != saved[1][1]
    return saved


def reopen_units(client, saved):
    for session, preview, digest, query, result, note in saved:
        assert client.request("GET", session + "/messages") == [note]
        assert client.request("POST", preview + "/cad-review", query)["result"] == result
        raw = client.request("GET", preview + "/artifacts/origin.step", raw=True)
        assert sha256(raw).hexdigest() == digest
    print("PASS reopened both independent circle annotations and exact sections")

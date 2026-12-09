#!/usr/bin/env python3
"""Black-box CAD review checks against marker-api, fake-agent and real OCP."""
import argparse
import base64
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import sys

import cadquery as cq

import http_contract


def ref(preview, kind, ordinal):
    return {
        "preview_id": preview["id"], "kind": kind,
        "entity_id": f"fan-seat/{kind}-{ordinal:04d}",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    parser.add_argument("--cad-python", default=sys.executable)
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    client = http_contract.HttpContract(methodName="runTest")
    client.api_args = ("--cad-python", args.cad_python)
    try:
        client.setUp()
        verify(client)
    finally:
        client.doCleanups()


def verify(client):
    session = client.session()
    attempt_a = client.start(session, 0)
    a = client.fake(attempt_a)
    attempt_b = client.start(session, 1, a["id"])
    b = client.fake(attempt_b, variant="v2")

    # Source paths from both Agent attempts are now wrong. Querying either
    # version must still work through the stored snapshot.
    for attempt in (attempt_a, attempt_b):
        scratch = Path(attempt["workspace_path"])
        for name in ("model.brep", "manifest.json", "geometry-index.json"):
            (scratch / name).write_bytes(b"not archived geometry")

    session_path = f"/v1/sessions/{session['id']}"
    paths = [session_path + suffix for suffix in ("", "/events", "/previews")]
    for preview in (a, b):
        paths.extend(f"/v1/previews/{preview['id']}" + suffix for suffix in (
            "", "/annotations", "/artifacts/manifest.json", "/artifacts/model.brep",
        ))

    def read_state():
        return [client.request("GET", path, raw=True) for path in paths]

    before = read_state()

    def review(preview, payload, expected=200, error_code=None):
        response = client.request("POST", f"/v1/previews/{preview['id']}/cad-review", payload, expected)
        assert response["preview_id"] == preview["id"], response
        if expected == 200:
            assert response["cad_identity"] == preview["cad_identity"], response["cad_identity"]
            result = response["result"]
        else:
            assert response["status"] == "error" and response["error"]["code"] == error_code, response
            result = response
        if payload["operation"] == "section":
            assert result["section_id"] == payload["section_id"]
            assert result["revision"] == payload["revision"]
        return result

    def section_body(section_id, revision, origin, normal):
        return {"operation": "section", "section_id": section_id, "revision": revision,
                "origin_mm": origin, "normal": normal}

    def check_brep(result, expected_types):
        brep = result["brep"]
        data = base64.b64decode(brep["data_base64"], validate=True)
        assert len(data) == brep["byte_length"]
        assert hashlib.sha256(data).hexdigest() == brep["sha256"]
        path = Path(client.temp.name) / "section-readback.brep"
        path.write_bytes(data)
        shape = cq.Shape.importBrep(str(path))
        assert Counter(edge.geomType() for edge in shape.Edges()) == expected_types
        for edge in shape.Edges():
            point = edge.positionAt(0.4).toTuple()
            delta = [coord - origin for coord, origin in zip(point, result["plane"]["origin"])]
            assert abs(math.fsum(d * n for d, n in zip(delta, result["plane"]["normal"]))) < 1e-6

    horizontal = section_body("mounting", 4, [0, 0, 5.1], [0, 0, 2])
    restart_queries = []
    radii = []
    for preview, radius in ((a, 2.6), (b, 3.5)):
        cut = review(preview, horizontal)
        restart_queries.append((preview, horizontal, cut))
        assert cut["status"] == "intersected" and cut["plane"]["normal"] == [0, 0, 1]
        assert cut["identity"] == preview["cad_identity"]
        check_brep(cut, {"LINE": 4, "CIRCLE": 5})
        rim, = (edge for edge in cut["edges"] if edge["geometry_type"] == "CIRCLE"
                and math.dist(edge["centre_mm"], [18, 18, 5.1]) < 1e-7)
        assert math.isclose(rim["radius_mm"], radius)
        radii.append(rim["radius_mm"])

    oblique = review(b, section_body("oblique", 1, [0, 0, 3], [0.025, -0.03, 1]))
    check_brep(oblique, {"LINE": 4, "ELLIPSE": 5})

    angles = (8.10, 8.12)
    origin = [2, -3, 3]
    frames, endpoints = [], []
    for revision, angle in enumerate(angles):
        theta = math.radians(angle)
        normal = [math.sin(theta), 0, math.cos(theta)]
        cut = review(b, section_body("transport-frame", revision, origin, normal))
        assert cut["status"] == "intersected"
        frame = cut["plane"]
        assert frame["origin"] == origin and math.dist(frame["normal"], normal) < 1e-12
        horizontal_axis, vertical_axis = frame["horizontal_axis"], frame["vertical_axis"]
        expected_axes = (([-normal[2], 0, normal[0]], [0, 1, 0]) if revision == 0
                         else ([0, -1, 0], [-normal[2], 0, normal[0]]))
        assert math.dist(horizontal_axis, expected_axes[0]) < 1e-12
        assert math.dist(vertical_axis, expected_axes[1]) < 1e-12
        frames.append({"angle_deg": angle, "origin_mm": frame["origin"],
                       "horizontal_axis": horizontal_axis, "vertical_axis": vertical_axis})
        line_endpoints = []
        for edge in cut["edges"]:
            if edge["geometry_type"] != "LINE":
                continue
            for uv, point in zip(edge["display_polyline_uv_mm"], (edge["start_mm"], edge["end_mm"]), strict=True):
                model = [p + uv[0] * h + uv[1] * v for p, h, v in zip(origin, horizontal_axis, vertical_axis)]
                assert math.dist(model, point) < 1e-8
                line_endpoints.append(point)
        assert line_endpoints
        endpoints.append(line_endpoints)
    axis_dot = math.fsum(u * v for u, v in zip(frames[0]["horizontal_axis"], frames[1]["horizontal_axis"]))
    assert abs(axis_dot) < 1e-12
    endpoint_shift = max(min(math.dist(point, candidate) for candidate in target)
                         for source, target in (endpoints, endpoints[::-1]) for point in source)
    assert endpoint_shift < 0.1, endpoint_shift

    # Ask for the newer revision first. An old request remains a valid read
    # and must carry its own identity and plane rather than the newest result.
    empty = review(b, section_body("top", 2, [0, 0, 6.5], [0, 0, 1]))
    assert empty["status"] == "empty" and not empty["edges"] and empty["brep"] is None
    on = review(b, section_body("top", 1, [0, 0, 6], [0, 0, 1]))
    assert on["status"] == "coincident" and on["coincident_faces"][0]["element_id"] == "face-0003"
    assert on["plane"]["origin"] == [0, 0, 6]
    contact = review(b, section_body("corner", 0, [24, 24, 6], [1, 1, 1]))
    assert contact["status"] == "contact" and contact["isolated_points_mm"] == [[24, 24, 6]]
    check_brep(contact, {})
    review(b, section_body("invalid", 3, [0, 0, 6], [0, 0, 0]), 422, "bad_input")
    review({"id": "missing-preview"}, horizontal, 404, "not_found")

    def pick_body(preview, kind, ordinal, point):
        return {"operation": "pick_direction", "reference": ref(preview, kind, ordinal),
                "point_mm": point, "max_distance_mm": 0.05}

    normals = []
    for preview, point, z in ((a, [20.247821067, 19.297780098, 5.1], math.sqrt(0.5)),
                              (b, [21.030071438, 19.74941256, 5.1], 0)):
        payload = pick_body(preview, "face", 11, point)
        picked = review(preview, payload)
        restart_queries.append((preview, payload, picked))
        assert picked["direction_kind"] == "face_normal"
        assert math.isclose(math.hypot(*picked["direction"]), 1)
        assert math.isclose(picked["direction"][2], z, abs_tol=1e-8)
        normals.append(picked["direction"])
    tangent = review(b, pick_body(b, "edge", 14, [20.474873734, 20.474873734, 6]))
    assert tangent["direction_kind"] == "edge_tangent"
    assert math.dist(tangent["direction"], [-math.sqrt(0.5), math.sqrt(0.5), 0]) < 1e-8
    review(b, pick_body(b, "face", 11, [0, 0, 200]), 422, "pick_unresolved")
    review(b, pick_body(a, "face", 11, [20.247821067, 19.297780098, 5.1]), 422, "invalid_reference")

    for preview in (a, b):
        listed = review(preview, {"operation": "edge_loops", "face": ref(preview, "face", 3)})
        assert listed["status"] == "listed" and len(listed["candidates"]) == 6
        payload = {"operation": "edge_loops", "edge": ref(preview, "edge", 2)}
        ambiguous = review(preview, payload)
        restart_queries.append((preview, payload, ambiguous))
        assert ambiguous["status"] == "ambiguous" and len(ambiguous["candidates"]) == 2
        narrowed = review(preview, {**payload, "face": ref(preview, "face", 3)})
        assert narrowed["status"] == "resolved" and len(narrowed["candidates"]) == 1
        loop = narrowed["candidates"][0]
        assert loop["loop_id"] in {candidate["loop_id"] for candidate in ambiguous["candidates"]}
        assert all(edge["preview_id"] == preview["cad_identity"]["preview_id"]
                   for edge in loop["edge_references"])
        rim = review(preview, {"operation": "edge_loops", "edge": ref(preview, "edge", 14)})
        assert rim["status"] == "resolved"
        assert [edge["element_id"] for edge in rim["candidates"][0]["edge_references"]] == ["edge-0014"]

    no_loop = review(b, {"operation": "edge_loops", "edge": ref(b, "edge", 2), "face": ref(b, "face", 11)})
    assert no_loop["status"] == "not_found" and not no_loop["candidates"]
    for payload in (
        {"operation": "edge_loops", "edge": ref(a, "edge", 14)},
        {"operation": "edge_loops", "edge": ref(b, "edge", 9999)},
        {"operation": "edge_loops", "edge": ref(b, "face", 3)},
    ):
        review(b, payload, 422, "invalid_reference")
    review(b, {"operation": "edge_loops"}, 422, "bad_input")
    assert read_state() == before

    client.stop(client.api)
    client.start_api()
    for preview, payload, result in restart_queries:
        assert review(preview, payload) == result
    assert read_state() == before
    print(json.dumps({
        "status": "passed", "cadquery": cq.__version__,
        "z_5_1_radii_mm": radii, "oblique_ellipses": 5,
        "transport_frame_threshold": {"frames": frames, "horizontal_axis_dot": axis_dot,
                                      "max_nearest_line_endpoint_shift_mm": endpoint_shift},
        "section_statuses": ["intersected", on["status"], empty["status"], contact["status"]],
        "a_b_face_normals": normals, "b_rim_tangent": tangent["direction"],
        "a_b_top_loops": [6, 6], "a_b_shared_edge_candidates": [2, 2],
        "replayed_after_restart": len(restart_queries),
        "session_preview_events_annotations_and_archive_unchanged": True,
    }))


if __name__ == "__main__":
    main()

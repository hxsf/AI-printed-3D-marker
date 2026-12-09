"""Isolate archival limits through the real preview upload API."""
import base64
from collections.abc import Callable
from contextlib import contextmanager
import hashlib
import json
import struct
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from managed_agent_http import ManagedContract

MIB = 1024 * 1024
BOUNDARY_SOURCE = """import cadquery as cq
PARAMETERS = {}
def make_model(variant):
    return cq.Solid.makeBox(180, 120, 5)
"""


def encoded(data):
    return base64.b64encode(data).decode()


def decoded(encoded_data):
    return base64.b64decode(encoded_data, validate=True)


def file_sizes(bundle):
    return {"manifest.json": len(decoded(bundle["manifest_base64"])),
            **{name: len(decoded(value)) for name, value in bundle["artifacts"].items()},
            **{f"source/{name}": len(decoded(value)) for name, value in bundle["source_files"].items()}}


def with_artifact(bundle, name, data):
    manifest = json.loads(decoded(bundle["manifest_base64"]))
    manifest["artifacts"][name] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    return {**bundle, "manifest_base64": encoded(json.dumps(manifest, sort_keys=True).encode()),
            "artifacts": {**bundle["artifacts"], name: encoded(data)}}


@contextmanager
def subdivide_planar_triangle(extra):
    """Split one real planar triangle into strips, preserving its surface and normal."""
    import cadquery as cq
    original = cq.Face.tessellate
    applied = False

    def tessellate(face, tolerance, angular_tolerance):
        nonlocal applied
        points, triangles = original(face, tolerance, angular_tolerance)
        if not applied and face.geomType() == "PLANE" and face.Area() > 10000:
            points, triangles = list(points), list(triangles)
            a, b, c = triangles.pop(0)
            line = points[b] - points[a]
            begin = len(points)
            points.extend(points[a] + line.multiply(i / (extra + 1)) for i in range(1, extra + 1))
            edge = [a, *range(begin, len(points)), b]
            triangles.extend((left, right, c) for left, right in zip(edge, edge[1:]))
            applied = True
        return points, triangles

    cq.Face.tessellate = tessellate
    try:
        yield
        assert applied, "Expected a large planar face for threshold-only tessellation"
    finally:
        cq.Face.tessellate = original


def aggregate(base, target):
    first = with_artifact(base, "padding-one.bin", b"\0" * (4 * MIB))
    remaining = target - sum(file_sizes(first).values()) - 150
    for _ in range(5):
        assert 0 < remaining <= 4 * MIB
        result = with_artifact(first, "padding-two.bin", b"\0" * remaining)
        delta = target - sum(file_sizes(result).values())
        if delta == 0:
            return result
        remaining += delta
    raise AssertionError("Aggregate bytes did not converge")


def post_raw(client, endpoint, body):
    request = Request(client.url + endpoint, body, {"Content-Type": "application/json"}, method="POST")
    try:
        response = urlopen(request, timeout=60)
    except HTTPError as error:
        response = error
    with response:
        return response.status, json.load(response)


def verify(build_seed: Callable):
    base, _ = build_seed("boundary", BOUNDARY_SOURCE)
    base_triangles = struct.unpack_from("<I", decoded(base["artifacts"]["model.stl"]), 80)[0]
    below = (2 * MIB - 84) // 50

    def stl(triangles):
        with subdivide_planar_triangle(triangles - base_triangles):
            bundle, _ = build_seed("boundary", BOUNDARY_SOURCE)
        assert len(decoded(bundle["artifacts"]["model.stl"])) == 84 + 50 * triangles
        return bundle

    def probe(name, passed, rejected, error_code, detail=None, *, exact_http=None):
        client = ManagedContract(methodName="runTest")
        try:
            client.setUp()
            session = client.session()
            root = f"/v1/sessions/{session['id']}"
            attempt = client.start(session, 0)
            endpoint = f"/v1/attempts/{attempt['id']}/previews"

            def submit(snapshot, length):
                data = json.dumps({"input_revision": attempt["input_revision"],
                                   "snapshot": snapshot, "complete": True}).encode()
                if length is not None:
                    assert len(data) <= length
                    data += b" " * (length - len(data))
                status, result = post_raw(client, endpoint, data)
                return {"request_bytes": len(data), "decoded_bytes": sum(file_sizes(snapshot).values()),
                        "artifacts_bytes": file_sizes(snapshot), "http_status": status}, result

            over, error = submit(rejected, None if exact_http is None else exact_http + 1)
            expected_status = 422 if exact_http is None else 413
            assert over["http_status"] == expected_status and error["error"]["code"] == error_code, error
            if detail:
                assert detail in error["error"]["message"], error
            assert client.request("GET", root)["current_preview_id"] is None
            assert client.request("GET", root + "/previews") == []
            under, preview = submit(passed, exact_http)
            assert under["http_status"] == 201 and preview["source_commit_id"], preview
            under["archived_preview"] = preview["id"]
            over["error"] = error["error"]
            return {"limit": name, "accepted": under, "rejected": over}
        finally:
            client.doCleanups()

    results = [probe("binary_stl_2_mib", stl(below), stl(below + 1), "invalid_model")]
    index = decoded(base["artifacts"]["geometry-index.json"])
    padding = MIB - len(index)
    results.append(probe("geometry_index_1_mib",
                         with_artifact(base, "geometry-index.json", index + b" " * padding),
                         with_artifact(base, "geometry-index.json", index + b" " * (padding + 1)),
                         "invalid_snapshot", "file exceeds its size limit"))
    results.append(probe("general_file_4_mib",
                         with_artifact(base, "padding.bin", b"\0" * (4 * MIB)),
                         with_artifact(base, "padding.bin", b"\0" * (4 * MIB + 1)),
                         "invalid_snapshot", "file exceeds its size limit"))
    results.append(probe("decoded_total_8_mib", aggregate(base, 8 * MIB),
                         aggregate(base, 8 * MIB + 1), "invalid_snapshot", "Decoded snapshot exceeds"))
    results.append(probe("http_json_body_12_mib", base, base, "bad_input", exact_http=12 * MIB))
    return results

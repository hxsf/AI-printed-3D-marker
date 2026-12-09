#!/usr/bin/env python3
"""Optional real CAD/browser consumer acceptance, separate from cargo test.

Requires CadQuery 2.7, Python Playwright, /usr/bin/chromium, and
`npm ci --prefix tests/browser`. Run after `cargo build --bins`:
  python3 tests/snapshot_consumer.py --bin-dir target/debug --output /tmp/consumer-evidence
Pass --sample-root to submit a freshly built CAD pair over HTTP instead of
replaying the fixed bundles through fake-agent. The fixed pair is seeded first
in a separate session to check that new exports can coexist with old archives.
The output directory must be new or empty. No product web page is served.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlparse

import http_contract
from cad_snapshot_contract import SAMPLE_ROOT, VARIANTS, bundle, encode, fixture_dir


ROOT = Path(__file__).resolve().parents[1]
BROWSER_PACKAGE = ROOT / "tests" / "browser"
CHROMIUM = "/usr/bin/chromium"
HARNESS = b'''<!doctype html><meta charset="utf-8"><title>Snapshot consumer test</title>
<script type="importmap">{"imports":{
"three":"/__test/vendor/three/build/three.module.js",
"three/addons/":"/__test/vendor/three/examples/jsm/"}}</script>'''


BROWSER_CHECK = r"""async ({previews, phase}) => {
  const THREE = await import('three');
  const {GLTFLoader} = await import('three/addons/loaders/GLTFLoader.js');
  const check = (condition, message) => { if (!condition) throw new Error(message); };
  const same = (a, b) => a && b && Object.keys(a).length === Object.keys(b).length &&
    Object.keys(a).every(key => a[key] === b[key]);
  const json = async (path, body, expected=200) => {
    const response = await fetch(path, body === undefined ? {} : {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)
    });
    check(response.status === expected, `${path}: unexpected HTTP ${response.status}`);
    return response.json();
  };
  const evidence = {three_revision:THREE.REVISION, scope:'Headless GLTFLoader and raycast; no rendered UI or screenshot', models:[]};
  for (const preview of previews) {
    const path = `/v1/previews/${preview.id}`;
    // /v1 is deliberately not intercepted: these requests reach the live Rust API.
    const [gltf, index] = await Promise.all([
      new GLTFLoader().loadAsync(`${path}/model.glb`), json(`${path}/geometry-index.json`)
    ]);
    check(same(gltf.asset.extras.identity, preview.cad_identity), 'GLB asset identity differs from API snapshot');
    check(same(index.identity, preview.cad_identity), 'Index identity differs from API snapshot');
    const meshes = [], edges = [];
    gltf.scene.traverse(node => { if (node.isMesh) meshes.push(node); });
    gltf.scenes[1].traverse(node => { if (node.isLineSegments) edges.push(node); });
    check(meshes.length === index.faces.length, 'Missing face mesh');
    check(edges.length === index.edges.length, 'Missing edge line geometry');
    for (const mesh of meshes) {
      const reference = mesh.userData.cad_reference;
      const entry = index.faces.find(item => same(item.reference, reference));
      check(entry, 'Face node did not retain its original CAD reference');
      check((mesh.geometry.index?.count ?? mesh.geometry.attributes.position.count) / 3 === entry.triangle_count,
            'Loaded face triangle count disagrees with the index');
      for (const material of Array.isArray(mesh.material) ? mesh.material : [mesh.material]) {
        material.side = THREE.DoubleSide;
      }
    }
    for (const edge of edges) {
      const reference = edge.userData.cad_reference;
      const entry = index.edges.find(item => same(item.reference, reference));
      check(entry, 'Edge node did not retain its original CAD reference');
      check((edge.geometry.index?.count ?? edge.geometry.attributes.position.count) / 2 === entry.segment_count,
            'Loaded edge segment count disagrees with the index');
    }
    gltf.scene.updateMatrixWorld(true);
    const ray = new THREE.Raycaster(new THREE.Vector3(.018, .0051, -.018), new THREE.Vector3(1, 0, 0));
    const hit = ray.intersectObjects(meshes, false)[0];
    check(hit, 'Ray did not intersect the actual API model');
    const reference = hit.object.userData.cad_reference;
    check(reference.kind === 'face' && reference.element_id === 'face-0011', 'Ray selected the wrong hole face');
    const expectedX = preview.cad_identity.version === 'a-countersink' ? .0206 : .0215;
    check(Math.abs(hit.point.x - expectedX) < .00002 && Math.abs(hit.point.y-.0051) < 1e-8 &&
          Math.abs(hit.point.z+.018) < 1e-8, 'Ray hit is inconsistent with target recess geometry');
    const apiReference = {preview_id:preview.id, kind:reference.kind,
                         entity_id:`${reference.part_id}/${reference.element_id}`};
    const annotation = await json(`${path}/annotations`, {
      reference:apiReference, text:`${phase}: headless raycast selected this archived CAD face`
    }, 201);
    const resolved = await json(`${path}/resolve`, annotation.reference);
    check(same(resolved.cad_reference, reference), 'Native resolve did not return the selected mesh CAD reference');
    check(same(resolved.api_reference, apiReference), 'Native resolve changed API reference');
    const edge = edges.find(item => item.userData.cad_reference.element_id === 'edge-0014');
    check(edge, 'Target hole-rim edge is absent');
    const edgeReference = edge.userData.cad_reference;
    const edgeResolved = await json(`${path}/resolve`, {
      preview_id:preview.id, kind:edgeReference.kind,
      entity_id:`${edgeReference.part_id}/${edgeReference.element_id}`
    });
    check(same(edgeResolved.cad_reference, edgeReference), 'Native resolve changed loaded edge reference');
    evidence.models.push({
      api_preview_id:preview.id, cad_identity:gltf.asset.extras.identity,
      face_mesh_count:meshes.length, edge_primitive_count:edges.length,
      raycast:{origin_glb_m:[.018,.0051,-.018], direction:[1,0,0],
        point_glb_m:hit.point.toArray(), point_cad_mm:[hit.point.x*1000,-hit.point.z*1000,hit.point.y*1000],
        distance_mm:hit.distance*1000, local_face_index:hit.faceIndex,
        cad_reference:reference, api_reference:apiReference, annotation_id:annotation.id},
      edge:{cad_reference:edgeReference,
        segment_count:(edge.geometry.index?.count ?? edge.geometry.attributes.position.count)/2,
        api_reference:edgeResolved.api_reference}
    });
  }
  return evidence;
}"""


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n")


def download_assets(client, previews, output, sample_root):
    summaries = []
    for variant, preview in previews:
        client.assert_snapshot_assets(preview, variant, sample_root=sample_root)
        directory = output / VARIANTS[variant]
        for artifact in preview["snapshot"]["artifacts"]:
            path = directory / artifact["name"]
            content = client.request("GET", artifact["download_url"], raw=True)
            client.assertEqual(hashlib.sha256(content).hexdigest(), artifact["sha256"])
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                client.assertEqual(path.read_bytes(), content)
            else:
                path.write_bytes(content)
        summaries.append({"api_preview_id": preview["id"], "cad_identity": preview["cad_identity"],
                          "artifact_count": len(preview["snapshot"]["artifacts"]),
                          "snapshot_directory": str(directory),
                          "manifest_sha256": preview["snapshot"]["manifest_sha256"]})
    return summaries


def mixed_snapshot_checks(client, session, a, b, sample_root):
    # This is an eligible attempt for an A snapshot. Its previous visible preview is B.
    # Thus hash rejection, rather than an obsolete attempt or base mismatch, protects B.
    attempt = client.start(session, 2)
    session_path = f"/v1/sessions/{session['id']}"
    results = []
    for name in ("model.stl", "model.glb"):
        before_session = client.request("GET", session_path)
        before_events = client.request("GET", session_path + "/events?after=0")
        before_previews = client.request("GET", session_path + "/previews")
        client.assertEqual(before_session["current_preview_id"], b["id"])
        snapshot = bundle(sample_root=sample_root)
        snapshot["artifacts"][name] = encode((fixture_dir("v2", sample_root=sample_root) / name).read_bytes())
        payload = {"input_revision": attempt["input_revision"], "snapshot": snapshot}
        response = client.request("POST", f"/v1/attempts/{attempt['id']}/previews", payload, expected=422)
        client.assertEqual(response["error"]["code"], "snapshot_mismatch")
        after_session = client.request("GET", session_path)
        after_events = client.request("GET", session_path + "/events?after=0")
        after_previews = client.request("GET", session_path + "/previews")
        client.assertEqual(after_session, before_session)
        client.assertEqual(after_events, before_events)
        client.assertEqual(after_previews, before_previews)
        results.append({"mixed_asset": name, "index_and_manifest_identity": a["cad_identity"],
                        "substituted_asset_identity": b["cad_identity"], "http_status": 422,
                        "error": response["error"], "state_unchanged": True,
                        "current_preview_before": before_session["current_preview_id"],
                        "current_preview_after": after_session["current_preview_id"],
                        "event_ids_before": [event["id"] for event in before_events],
                        "event_ids_after": [event["id"] for event in after_events],
                        "preview_ids_before": [preview["id"] for preview in before_previews],
                        "preview_ids_after": [preview["id"] for preview in after_previews]})
    return results


def kernel_checks(client, previews, output, phase):
    runtime = output / "downloaded-runtime"
    package = runtime / "cad_samples"
    if not package.exists():
        # Execute the source fetched from the API, rather than the repository's copy.
        shutil.copytree(output / "a-countersink" / "source", package)
    results = []
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(runtime),
           "XDG_CACHE_HOME": str(output / "runtime-cache")}
    for variant, preview in previews:
        directory = output / VARIANTS[variant]
        index = json.loads((directory / "geometry-index.json").read_bytes())
        for kind, element in (("face", "face-0011"), ("edge", "edge-0014")):
            candidate = next(reference for reference in preview["geometry_refs"]
                             if reference["kind"] == kind and reference["entity_id"].endswith("/" + element))
            api_reference = {"preview_id": preview["id"], **candidate}
            resolved = client.request("POST", f"/v1/previews/{preview['id']}/resolve", api_reference)
            expected_entry = next(entry for entry in index["faces" if kind == "face" else "edges"]
                                  if entry["element_id"] == element)
            client.assertEqual(resolved["cad_reference"], expected_entry["reference"])
            client.assertEqual(resolved["locator"], expected_entry)
            reference_path = output / "native-references" / phase / VARIANTS[variant] / f"{kind}.json"
            save_json(reference_path, resolved["cad_reference"])
            command = [sys.executable, "-B", "-m", "cad_samples", "resolve", "--snapshot", str(directory),
                       "--reference", str(reference_path)]
            completed = subprocess.run(command, cwd=runtime, env=env, text=True,
                                       capture_output=True, timeout=60, check=False)
            client.assertEqual(completed.returncode, 0, completed.stderr)
            actual = json.loads(completed.stdout)
            client.assertEqual(actual["status"], "resolved")
            client.assertEqual(actual["reference"], resolved["cad_reference"])
            client.assertEqual(actual["description"], expected_entry["description"])
            expected_type = "CIRCLE" if kind == "edge" else ("CONE" if variant == "v1" else "CYLINDER")
            client.assertEqual(actual["description"]["geometry_type"], expected_type)
            results.append({"api_preview_id": preview["id"], "kind": kind,
                            "api_reference": api_reference, "cad_reference": actual["reference"],
                            "geometry_type": expected_type, "description": actual["description"],
                            "cli": {"command": command, "cwd": str(runtime), "exit_code": completed.returncode}})
    return results


def browser_checks(client, previews, phase):
    from playwright.sync_api import sync_playwright

    three = (BROWSER_PACKAGE / "node_modules" / "three").resolve()
    if not three.is_dir():
        raise RuntimeError("Run npm ci --prefix tests/browser first")
    observed = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=CHROMIUM, headless=True,
                                              args=["--no-sandbox"])
        try:
            page = browser.new_page()

            def harness_route(route):
                path = urlparse(route.request.url).path
                if path == "/__test/":
                    route.fulfill(status=200, content_type="text/html", body=HARNESS)
                    return
                prefix = "/__test/vendor/three/"
                if path.startswith(prefix):
                    source = (three / path.removeprefix(prefix)).resolve()
                    if source.is_relative_to(three) and source.is_file():
                        route.fulfill(status=200, content_type="text/javascript", body=source.read_bytes())
                        return
                route.fulfill(status=404, body="Unknown test harness dependency")

            # Only harness and local test dependency routes are fulfilled. API routes are unmocked.
            page.route(client.url + "/__test/**", harness_route)
            page.on("response", lambda response: observed.append({"url": response.url, "status": response.status})
                    if response.url.startswith(client.url + "/v1/") else None)
            page.goto(client.url + "/__test/", wait_until="domcontentloaded")
            result = page.evaluate(BROWSER_CHECK, {"previews": [preview for _, preview in previews], "phase": phase})
            result["chromium_version"] = browser.version
            result["unmocked_api_responses"] = observed
            for _, preview in previews:
                client.assertIn({"url": client.url + f"/v1/previews/{preview['id']}/model.glb", "status": 200}, observed)
            return result
        finally:
            browser.close()


def validate_glbs(output):
    program = """import fs from 'node:fs/promises'; import validator from 'gltf-validator';
const reports=[];
for (const path of process.argv.slice(1)) {
 const result=await validator.validateBytes(new Uint8Array(await fs.readFile(path)), {uri:path});
 reports.push({path,errors:result.issues.numErrors,warnings:result.issues.numWarnings});
}
console.log(JSON.stringify(reports));
if (reports.some(report=>report.errors)) process.exitCode=1;
"""
    paths = [str(output / version / "model.glb") for version in VARIANTS.values()]
    completed = subprocess.run(["node", "--input-type=module", "-e", program, *paths],
                               cwd=BROWSER_PACKAGE, text=True, capture_output=True, timeout=60, check=False)
    if completed.returncode:
        raise RuntimeError(f"glTF validation failed: {completed.stdout}\n{completed.stderr}")
    return json.loads(completed.stdout)


def submit_sample(client, attempt, variant, sample_root):
    return client.request("POST", f"/v1/attempts/{attempt['id']}/previews", {
        "input_revision": attempt["input_revision"],
        "snapshot": bundle(variant, sample_root=sample_root),
    }, expected=201)


def run(bin_dir, output, sample_root=None):
    import cadquery

    output = output.resolve()
    if output.exists() and any(output.iterdir()):
        raise ValueError("Output directory must be new or empty")
    output.mkdir(parents=True, exist_ok=True)
    http_contract.BIN_DIR = bin_dir.resolve()
    client = http_contract.HttpContract(methodName="runTest")
    try:
        client.setUp()
        archive_session = client.session()
        archived_a = client.fake(client.start(archive_session, 0))
        archived_b = client.fake(client.start(archive_session, 1, archived_a["id"]), variant="v2")
        if sample_root is None:
            session, a, b = archive_session, archived_a, archived_b
            sample_root = SAMPLE_ROOT
            import_source = "fixed_archive_via_fake_agent"
        else:
            session = client.session()
            a = submit_sample(client, client.start(session, 0), "v1", sample_root)
            b = submit_sample(client, client.start(session, 1, a["id"]), "v2", sample_root)
            import_source = "rebuilt_pair_via_http"
        previews = [("v1", a), ("v2", b)]
        save_json(output / "api-previews.json", {variant: preview for variant, preview in previews})
        report = {
            "status": "passed", "scope": "Optional actual CAD CLI and headless browser consumer; no formal Web UI or screenshot",
            "import_source": import_source,
            "python": sys.version.split()[0], "cadquery": cadquery.__version__,
            "api_binary_sha256": hashlib.sha256((bin_dir / "marker-api").read_bytes()).hexdigest(),
            "fake_agent_binary_sha256": hashlib.sha256((bin_dir / "fake-agent").read_bytes()).hexdigest(),
            "mixed_snapshot_rejections": mixed_snapshot_checks(client, session, a, b, sample_root),
            "downloads_before_restart": download_assets(client, previews, output, sample_root),
            "kernel_before_restart": kernel_checks(client, previews, output, "before-restart"),
            "browser_before_restart": browser_checks(client, previews, "before-restart"),
            "gltf_validation": validate_glbs(output),
        }
        annotations = {preview["id"]: client.request("GET", f"/v1/previews/{preview['id']}/annotations")
                       for _, preview in previews}
        client.stop(client.api)
        client.start_api()
        for _, preview in previews:
            client.assertEqual(client.request("GET", f"/v1/previews/{preview['id']}"), preview)
            client.assertEqual(client.request("GET", f"/v1/previews/{preview['id']}/annotations"), annotations[preview["id"]])
        report["downloads_after_restart"] = download_assets(client, previews, output, sample_root)
        report["kernel_after_restart"] = kernel_checks(client, previews, output, "after-restart")
        report["browser_after_restart"] = browser_checks(client, previews, "after-restart")
        report["annotations_preserved_after_restart"] = annotations
        save_json(output / "report.json", report)
        return report
    finally:
        client.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=ROOT / "target" / "debug")
    parser.add_argument("--sample-root", type=Path, help="newly built CAD pair directory")
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    evidence = run(arguments.bin_dir.resolve(), arguments.output, arguments.sample_root)
    print(json.dumps({"status": evidence["status"], "report": str(arguments.output.resolve() / "report.json"),
                      "kernel_resolutions": len(evidence["kernel_before_restart"]) + len(evidence["kernel_after_restart"]),
                      "browser_model_loads": 4}))

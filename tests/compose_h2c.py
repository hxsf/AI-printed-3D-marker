"""Run one real Worker slice on the archive returned by compose_provider.py.

Use only a disposable stack. Read the first message's CAD receipt on stdin.
After stopping Worker and restarting API, --reopen uses the saved queue bytes.
"""
import argparse
import json
from pathlib import Path
import sys
from zipfile import ZipFile

from m4_queue_http import PLAN, QUEUE, QueueHTTP, sha


def first_preview(c, first):
    preview, = c.request("GET", first["root"] + "/previews")
    c.assertEqual(first["root"], "/v1/sessions/" + preview["session_id"])
    c.assertEqual(preview["id"], first["preview"])
    c.assertEqual(preview["attempt_id"], first["attempt"])
    c.assertEqual(preview["source_commit_id"], first["source"])
    c.assertEqual(preview["snapshot"]["manifest_sha256"], first["manifest"])
    c.assertEqual(preview["artifact"]["sha256"], first["hashes"]["model.stl"])
    return preview


def check_slice(c, preview, approval, ready):
    path = c.slice_url(ready)
    c.assertEqual(ready["state"], "ready")
    files = c.check_archive(path, ready, preview, approval)
    files["receipt.json"] = c.raw_artifact(path, "receipt.json")
    c.assertEqual(ready["confirm_with"], {
        "receipt_sha256": sha(files["receipt.json"]),
        "sliced_3mf_sha256": sha(files["sliced.3mf"]),
        "plate_gcode_sha256": [sha(files["plate_1.gcode"])],
    })
    triangles = c.exact_input_mesh(c.download(preview), files["input.3mf"], plates=1)
    obs = ready["result"]["slicer_observations"]
    c.assertEqual(obs["slicer"], {"name": "Bambu Studio", "version": "02.09.02.62"})
    plate, = obs["plates"]
    c.assertEqual(plate["triangle_count"], triangles)
    seconds, grams = (plate[k]["value"] for k in ("estimated_seconds", "total_filament_g"))
    c.assertGreater(seconds, 0)
    c.assertGreater(grams, 0)
    print("H2C single plate", approval, ready["confirm_with"], triangles, "triangles",
          seconds, "s", grams, "g", "support", plate["support_used"])
    return files


def check_pending(c, item, files):
    binding = item["binding"]
    selection = binding["selection"]
    sid = binding["session_id"]
    c.assertEqual(c.request("GET", f"/v1/sessions/{sid}/slices"), {
        "items": [dict(session_id=sid, preview_id=binding["approval"]["preview_id"],
                       slice_id=selection["slice_id"])], "next_after": None,
    })
    c.assertEqual(c.request("GET", c.queue_path(item)), item)
    c.assertEqual(c.request("POST", QUEUE, selection), item)
    c.assertEqual(c.request("GET", QUEUE), {"items": [item], "next_after": None})
    c.checked_downloads(item, files)


def slice_first(c, first, state):
    c.assertEqual(c.request("GET", QUEUE)["items"], [])
    preview = first_preview(c, first)
    approval = c.approve(preview)
    c.assertEqual(approval["preview_id"], first["preview"])
    c.assertEqual(approval["manifest_sha256"], first["manifest"])
    c.assertEqual(approval["model_stl_sha256"], first["hashes"]["model.stl"])
    path = c.submit(approval, {**PLAN, "plates": PLAN["plates"][:1]})
    ready = c.settle(path)
    files = check_slice(c, preview, approval, ready)
    c.reject("POST", QUEUE, c.selection(ready, "unconfirmed"), "queue_slice_unconfirmed")
    c.reject("POST", path + "/confirm", {**ready["confirm_with"], "sliced_3mf_sha256": "0" * 64},
             "slice_mismatch")
    selection = c.current_selection(path, ready)
    c.assertEqual(c.current_selection(path, ready), selection)
    c.reject("POST", QUEUE, {**selection, "receipt_sha256": "0" * 64}, "queue_confirmation_mismatch")
    item = c.request("POST", QUEUE, selection, expected=201)
    c.check_binding(item, preview, approval, ready, selection, plates=1)
    check_pending(c, item, files)
    with ZipFile(state, "x") as saved:
        saved.writestr("queue.json", json.dumps(item))
        for name, data in files.items():
            saved.writestr("archive/" + name, data)
    print("PASS one pending item", item["id"], selection)


def reopen(c, state):
    with ZipFile(state) as saved:
        item = json.loads(saved.read("queue.json"))
        files = {name: saved.read("archive/" + name) for name in item["binding"]["artifacts"]}
    selection = item["binding"]["selection"]
    ready = c.request("GET", "/v1/slices/" + selection["slice_id"])
    c.assertEqual(c.selection(ready, ready["confirmation"]["id"]), selection)
    c.assertEqual(ready["result"], json.loads(files["receipt.json"]))
    check_pending(c, item, files)
    print("PASS after restart without Worker", item["id"], len(files), "byte-identical downloads")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("--reopen", action="store_true")
    args = parser.parse_args()
    client = QueueHTTP("runTest")
    client.url = "http://127.0.0.1:3000"
    if args.reopen:
        reopen(client, args.state)
    else:
        slice_first(client, json.load(sys.stdin), args.state)

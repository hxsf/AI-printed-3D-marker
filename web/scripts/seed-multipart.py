#!/usr/bin/env python3
"""Archive the generated public multipart fixture in its own review session."""

import argparse
from base64 import b64encode
import json
from pathlib import Path
import tempfile
from urllib.request import Request, urlopen


def seed(api, fixture):
    def post(path, body):
        req = Request(api.rstrip("/") + path, data=json.dumps(body).encode(),
                      headers={"Content-Type": "application/json"})
        with urlopen(req, timeout=20) as response:
            return json.load(response)

    sid = post("/v1/sessions", {})["id"]
    base, previews = None, []

    def encode(path):
        return b64encode(path.read_bytes()).decode()

    source = fixture / "source"
    for revision, version in enumerate(("fixture-v1", "fixture-v2")):
        folder = fixture / version
        attempt = post(f"/v1/sessions/{sid}/attempts", {
            "expected_input_revision": revision, "base_preview_id": base,
            "goal": f"载入公开的双工件夹具 · {version}",
        })
        manifest = json.loads((folder / "manifest.json").read_bytes())
        result = post(f"/v1/attempts/{attempt['id']}/previews", {
            "input_revision": attempt["input_revision"], "complete": True,
            "snapshot": {
                "manifest_base64": encode(folder / "manifest.json"),
                "artifacts": {name: encode(folder / name) for name in manifest["artifacts"]},
                "source_files": {file.name: encode(file) for file in source.iterdir()},
            },
        })
        previews.append(result)
        base = result["id"]
    return sid, previews


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", required=True)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--catalog", type=Path, help="Append one public fixture entry and keep existing sessions")
    args = parser.parse_args()
    catalog = None
    if args.catalog:
        catalog = json.loads(args.catalog.read_bytes())
        if any(item["name"] == "公开多工件样件" for item in catalog["sessions"]):
            parser.error("The public multipart session is already listed")
    sid, previews = seed(args.api, args.fixture)
    if catalog is not None:
        catalog["sessions"].append({"id": sid, "name": "公开多工件样件", "fixtureReplay": True})
        with tempfile.NamedTemporaryFile(mode="w", dir=args.catalog.parent, delete=False) as file:
            json.dump(catalog, file, ensure_ascii=False)
        Path(file.name).replace(args.catalog)
    print(json.dumps({"session": sid, "previews": [preview["id"] for preview in previews]}))


if __name__ == "__main__":
    main()

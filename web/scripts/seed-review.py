#!/usr/bin/env python3
"""Load the repository's public A/B CAD snapshots into a running marker-api."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "web" / "public" / "workbench-sessions.json"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default="http://127.0.0.1:3000")
    parser.add_argument("--bin-dir", type=Path, default=ROOT / "target" / "debug")
    args = parser.parse_args()
    api = args.api.rstrip("/")

    def request(path, body=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {} if data is None else {"Content-Type": "application/json"}
        with urlopen(Request(f"{api}{path}", data=data, headers=headers), timeout=20) as response:
            return json.load(response)

    if REGISTRY.exists():
        saved = json.loads(REGISTRY.read_bytes())
        try:
            catalog = request(f"/v1/sessions/{saved['sessions'][0]['id']}/previews")
            if {item["cad_identity"]["version"] for item in catalog if item["cad_identity"]} >= {
                "a-countersink", "b-counterbore",
            }:
                print("Public A/B review is already configured.")
                return
        except HTTPError as error:
            if error.code != 404:
                raise

    session = request("/v1/sessions", {})
    base = None
    for variant, goal in [
        ("v1", "载入带四个沉头安装孔的风扇座样件。"),
        ("v2", "查看一个安装孔改为平底沉孔后的模型。"),
    ]:
        session = request(f"/v1/sessions/{session['id']}")
        attempt = request(f"/v1/sessions/{session['id']}/attempts", {
            "expected_input_revision": session["input_revision"],
            "base_preview_id": base,
            "goal": goal,
        })
        result = subprocess.run(
            [str(args.bin_dir / "fake-agent"), "--api", api, "--attempt", attempt["id"],
             "--variant", variant],
            check=True, capture_output=True, text=True, timeout=30,
        )
        base = json.loads(result.stdout)["body"]["id"]
        request(f"/v1/attempts/{attempt['id']}/finish", {
            "input_revision": attempt["input_revision"], "outcome": "completed",
        })

    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=REGISTRY.parent, delete=False) as output:
        json.dump({
            "project": "风扇座样件",
            "sessions": [{"id": session["id"], "name": "风扇座评审", "fixtureReplay": True}],
        }, output, ensure_ascii=False)
    Path(output.name).replace(REGISTRY)
    print("Configured the public A/B review.")


if __name__ == "__main__":
    main()

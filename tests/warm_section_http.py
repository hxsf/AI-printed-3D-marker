#!/usr/bin/env python3
"""Linux black-box regression for ordinary exact sections. Only the public A archive is used."""
import argparse
from base64 import b64decode
from hashlib import sha256
import json
from pathlib import Path
from shlex import quote
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import http_contract
from cad_snapshot_contract import fixture_dir


def verify(client, python, launches):
    session = client.session()
    attempt = client.start(session, 0)
    preview = client.request("POST", f"/v1/attempts/{attempt['id']}/previews",
                             client.preview_body(attempt), 201)
    pid = preview["id"]
    path = f"/v1/previews/{pid}/cad-review"
    messages = f"/v1/sessions/{session['id']}/messages"
    top = dict(operation="section", section_id='top\n"截面"', revision=9007199254740991,
               origin_mm=[0, 0, 6], normal=[0, 0, 1])
    through = dict(top, revision=2, origin_mm=[0, 18, 0], normal=[0, 1, 0])

    # The existing CLI is the cold oracle. Compare its entire response and
    # exact bytes, not only the count/shape of the curves.
    output = Path(client.temp.name) / "direct"
    raw = subprocess.check_output([
        python, "-E", "-s", "-B", "-m", "cad_samples.review", "section",
        "--snapshot", str(fixture_dir()), "--output", str(output),
        "--section-id=" + top["section_id"], "--revision", str(top["revision"]),
        "--origin", "0", "0", "6", "--normal", "0", "0", "1",
    ], cwd=http_contract.ROOT, timeout=30)
    direct = json.loads(raw)
    brep = (output / "section.brep").read_bytes()
    digest = sha256(brep).hexdigest()
    assert digest == direct["brep"]["sha256"]
    assert not launches.exists()
    before = client.request("POST", path, top)
    assert len(launches.read_text().splitlines()) == 1
    result = before["result"]
    assert before["preview_id"] == pid and result["identity"] == preview["cad_identity"]
    assert result == dict(direct, brep=result["brep"])
    assert result["brep"]["sha256"] == digest
    assert b64decode(result["brep"]["data_base64"], validate=True) == brep
    assert result["brep"]["byte_length"] == len(brep)

    # Reusing a mutable solid for Y=18 can change two vertex tolerances
    # and invalidate an otherwise identical Z=6 attachment.
    assert len(client.request("POST", path, through)["result"]["edges"]) == 16
    assert client.request("POST", path, top) == before
    assert len(launches.read_text().splitlines()) == 1
    edge = next(e for e in direct["edges"] if not e["closed"])
    source = dict(kind="section_contour", section_id=top["section_id"], name="top",
                  revision=top["revision"], brep_sha256=digest, endpoint="start",
                  edge_ordinal=edge["brep_edge_ordinal"], view=dict(x=0, y=0, zoom=1, flipped=False),
                  plane=dict(origin=top["origin_mm"], normal=top["normal"],
                             horizontal_axis=[1, 0, 0], vertical_axis=[0, 1, 0]))
    attachment = dict(id=str(uuid4()), preview_id=pid, source=source)
    msg = dict(submission_id=str(uuid4()), text="Review", attachments=[attachment])
    saved = client.request("POST", messages, msg, 201)
    assert saved["attachments"][0]["source"]["section"] == dict(
        direct, brep={"sha256": digest, "byte_length": len(brep)})
    bad = dict(attachment, source=dict(source, brep_sha256="0" * 64))
    client.reject("POST", messages, dict(msg, submission_id=str(uuid4()), attachments=[bad]),
                  "invalid_reference", 422)
    assert len(launches.read_text().splitlines()) == 1

    client.stop(client.api)
    client.start_api()
    assert client.request("GET", messages) == [saved]
    assert client.request("POST", messages, msg) == saved
    assert len(launches.read_text().splitlines()) == 1
    assert client.request("POST", path, top) == before
    assert len(launches.read_text().splitlines()) == 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=http_contract.BIN_DIR)
    parser.add_argument("--cad-python", default=sys.executable)
    args = parser.parse_args()
    http_contract.BIN_DIR = args.bin_dir.resolve()
    client = http_contract.HttpContract(methodName="runTest")
    with TemporaryDirectory() as directory:
        # Count interpreter launches without changing the CAD module or its pipes.
        launches = Path(directory) / "launches"
        wrapper = Path(directory) / "python"
        wrapper.write_text(f'#!/bin/sh\necho launch >> {quote(str(launches))}\n'
                           f'exec {quote(args.cad_python)} "$@"\n')
        wrapper.chmod(0o700)
        client.api_args = ("--cad-python", str(wrapper))
        client.request_timeout = 40
        try:
            client.setUp()
            verify(client, args.cad_python, launches)
        finally:
            client.doCleanups()
    print("PASS: fresh BREP per warm query, cold section token, frozen attachment, restart")

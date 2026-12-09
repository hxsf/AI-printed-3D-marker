"""Fixed acceptance fixture for writes from an actual managed Agent socket."""

from base64 import b64encode
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import subprocess
import sys
import time
from uuid import uuid4


WORK = Path("/work")
API_SOCKET = "/run/marker-agent.sock"
TEXT = "用候选的归档 BREP 核对沉孔台肩。"
IMAGE = "候选视窗截图"
SECTION = "Y = 18 mm · 受管候选孔轴剖面"


class AgentConnection(HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(40)
        self.sock.connect(API_SOCKET)


def post(attempt_id, preview_id, revision, material, submission_id=None):
    connection = AgentConnection("localhost")
    try:
        connection.request(
            "POST", f"/v1/attempts/{attempt_id}/previews/{preview_id}/supplements",
            body=json.dumps({"input_revision": revision, "submission_id": submission_id or str(uuid4()),
                             "material": material}),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        return response.status, json.load(response)
    finally:
        connection.close()


def wait_for_file(name):
    path = WORK / name
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        if path.is_file():
            return path
        time.sleep(0.05)
    raise TimeoutError(name)


def write_report(name, data):
    target = WORK / name
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(data))
    temp.replace(target)


def main():
    completed = subprocess.run(["/usr/local/bin/cad-agent", *sys.argv[1:]], check=True, text=True,
                               stdout=subprocess.PIPE)
    outcome = json.loads(completed.stdout)
    assert outcome["status"] == 201, outcome
    preview = outcome["body"]
    attempt, candidate, revision = (preview[key] for key in ("attempt_id", "id", "input_revision"))
    control = json.loads(wait_for_file("release-supplements.json").read_text())
    text = {"kind": "text", "text": TEXT}
    data = b64encode((WORK / "supplement-model.png").read_bytes()).decode()
    image = {"kind": "image", "alt": IMAGE, "data_base64": data}
    section = {"kind": "section", "title": SECTION, "origin_mm": [0, 18, 0], "normal": [0, -1, 0]}
    submission_id = str(uuid4())
    created = post(attempt, candidate, revision, text, submission_id)
    retry = post(attempt, candidate, revision, text, submission_id)
    conflict = post(attempt, candidate, revision, {**text, "text": "不同载荷"}, submission_id)
    raster = post(attempt, candidate, revision, image)
    cut = post(attempt, candidate, revision, section)
    foreign_attempt = post(control["attempt_id"], control["preview_id"], revision, text)
    foreign_preview = post(attempt, control["preview_id"], revision, text)
    write_report("supplements.json", {"preview": preview, "text": created, "image": raster, "section": cut,
        "retry": retry, "conflict": conflict,
        "foreign_attempt": foreign_attempt, "foreign_preview": foreign_preview})
    wait_for_file("check-stale-supplements")
    write_report("stale-supplement.json", post(attempt, candidate, revision, text))


if __name__ == "__main__":
    main()

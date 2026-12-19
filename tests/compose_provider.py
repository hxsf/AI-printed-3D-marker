"""Offline Responses fixture on the API's loopback, no external provider."""
from contextlib import contextmanager
import hashlib
import json
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

text = "做边长51.2毫米厚3.6毫米中心孔直径7.4毫米的方垫片"
dims = dict(side_mm=51.2, thickness_mm=3.6, hole_diameter_mm=7.4)


class Responses(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(self.path)
        assert self.path == "/gateway/a/v1/responses"
        assert self.headers["Authorization"] == "Bearer demo-only"
        assert body["store"] is False and body["model"] == "demo"
        assert json.loads(body["input"]) == dict(text=text, clarification=None)
        decision = dict(decision=dict(create=dict(dimensions=dims)))
        part = dict(type="output_text", text=json.dumps(decision))
        message = dict(type="message", role="assistant", status="completed", content=[part])
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(dict(status="completed", output=[
            dict(type="reasoning", summary=[]), message])).encode())


def request(path, body=None, headers=None, raw=False, expected=200):
    data = None if body is None else json.dumps(body).encode()
    req = Request("http://127.0.0.1:3000" + path, data,
                  {"Content-Type": "application/json", **(headers or {})})
    with urlopen(req, timeout=40) as response:
        assert response.status == expected, (path, response.status)
        return response.read() if raw else json.load(response)


def archive(root, aid, get=request):
    preview, = get(root + "/previews")
    assert preview["attempt_id"] == aid and preview["base_preview_id"] is None
    assert preview["parameters"] == dict(dims, units="mm")
    source = get("/v1/previews/" + preview["id"] + "/source-version")["source"]
    assert source["parent_commit_id"] is None and source["source_commit_id"] == preview["source_commit_id"]
    assert len(source["source_commit_id"]) == 40
    hashes = {}
    for item in preview["snapshot"]["artifacts"]:
        data = get(item["download_url"], raw=True)
        digest = hashlib.sha256(data).hexdigest()
        assert digest == item["sha256"] and len(data) == item["byte_length"]
        hashes[item["name"]] = digest
    assert {"source/model.py", "source/dimensions.py", "source/editable_parameters.py",
            "model.brep", "model.glb", "model.stl", "model.step"} <= hashes.keys()
    assert hashes["manifest.json"] == preview["snapshot"]["manifest_sha256"]
    return dict(root=root, attempt=aid, preview=preview["id"], hashes=hashes,
                manifest=hashes["manifest.json"], source=source["source_commit_id"])


@contextmanager
def loopback(directory):
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(directory / "cert", directory / "pem")
    with HTTPServer(("127.0.0.1", 0), Responses) as server:
        server.calls = []
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield f"https://127.0.0.1:{server.server_port}/gateway/a/v1/"
        finally:
            server.shutdown()
        assert server.calls == ["/gateway/a/v1/responses"]


def send():
    with loopback(Path("/run/demo")) as base:
        headers = {"x-workbench-access": Path("/run/demo/access").read_text().strip()}
        config = request("/v1/provider", dict(action="save", base=base, model="demo", key="demo-only"), headers)
        headers["x-provider-version"] = config["version"]
        project = request("/v1/projects", dict(submission_id=str(uuid4()), start=dict(kind="blank")), expected=201)
        root = "/v1/sessions/" + project["default_session_id"]
        context = dict(base_preview_id=None, source_commit_id=None, expected_input_revision=0)
        body = dict(submission_id=str(uuid4()), text=text, attachments=[], source_context=context)
        reply = request(root + "/messages", body, headers, expected=201)
        assert reply["source_dispatch"]["status"] == "accepted"
        aid = reply["source_dispatch"]["attempt_id"]
        assert request(root + "/messages", body, headers) == reply
        assert request(root + "/messages") == [reply]
    for _ in range(180):
        state = request("/v1/attempts/" + aid)["state"]
        if state != "running":
            break
        time.sleep(1)
    assert state == "completed", state
    return archive(root, aid)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print(json.dumps(send()))
    else:
        old = json.loads(sys.argv[1])
        assert archive(old["root"], old["attempt"]) == old
        print("PASS: one raw reasoning + message response, one CAD archive, identical after restart", old)

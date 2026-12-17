"""CI only: run on the API container's loopback, no external provider."""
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

text = "做边长47.5毫米厚3.4毫米中心孔直径6.2毫米的方垫片"
dims = dict(side_mm=47.5, thickness_mm=3.4, hole_diameter_mm=6.2)
calls = []


class Responses(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        calls.append(self.path)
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


def request(path, body=None, headers=None, raw=False):
    data = None if body is None else json.dumps(body).encode()
    req = Request("http://127.0.0.1:3000" + path, data,
                  {"Content-Type": "application/json", **(headers or {})})
    with urlopen(req, timeout=40) as response:
        return response.read() if raw else json.load(response)


def archive(root, aid):
    preview, = request(root + "/previews")
    assert preview["attempt_id"] == aid and preview["base_preview_id"] is None
    assert preview["parameters"] == dict(dims, units="mm")
    hashes = {}
    for item in preview["snapshot"]["artifacts"]:
        data = request(item["download_url"], raw=True)
        digest = hashlib.sha256(data).hexdigest()
        assert digest == item["sha256"] and len(data) == item["byte_length"]
        hashes[item["name"]] = digest
    assert {"model.brep", "model.glb", "model.stl"} <= hashes.keys()
    return dict(root=root, attempt=aid, preview=preview["id"], hashes=hashes,
                manifest=preview["snapshot"]["manifest_sha256"])


def send():
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain("/run/demo/cert", "/run/demo/pem")
    with HTTPServer(("127.0.0.1", 0), Responses) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        headers = {"x-workbench-access": Path("/run/demo/access").read_text().strip()}
        base = f"https://127.0.0.1:{server.server_port}/gateway/a/v1/"
        config = request("/v1/provider", dict(action="save", base=base, model="demo", key="demo-only"), headers)
        headers["x-provider-version"] = config["version"]
        project = request("/v1/projects", dict(submission_id=str(uuid4()), start=dict(kind="blank")))
        root = "/v1/sessions/" + project["default_session_id"]
        context = dict(base_preview_id=None, source_commit_id=None, expected_input_revision=0)
        body = dict(submission_id=str(uuid4()), text=text, attachments=[], source_context=context)
        reply = request(root + "/messages", body, headers)
        aid = reply["source_dispatch"]["attempt_id"]
        server.shutdown()
        assert len(calls) == 1
    for _ in range(180):
        state = request("/v1/attempts/" + aid)["state"]
        if state != "running":
            break
        time.sleep(1)
    assert state == "completed", state
    result = archive(root, aid)
    assert result["manifest"]
    return result


if len(sys.argv) == 1:
    print(json.dumps(send()))
else:
    old = json.loads(sys.argv[1])
    assert archive(old["root"], old["attempt"]) == old
    print("PASS: one raw reasoning + message response, one CAD archive, identical after restart", old)

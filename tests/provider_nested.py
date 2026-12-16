"""One loopback-only integration check. Run after building marker-api and web/dist."""
import json
import os
import ssl
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from http_contract import ROOT, HttpContract, read_line


def check(tmp):
    seen = []

    class Responses(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers.get("Authorization")))
            part = dict(type="output_text", text='{"decision":"no_action"}')
            message = dict(type="message", role="assistant", status="completed", content=[part])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(dict(status="completed", output=[message])).encode())

    cert, pem = tmp / "cert", tmp / "pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", pem, "-out", cert], check=True, stderr=subprocess.PIPE)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, pem)
    access = tmp / "access"
    token = uuid4().hex
    access.write_text(token)
    access.chmod(0o600)
    with HTTPServer(("127.0.0.1", 0), Responses) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"https://127.0.0.1:{server.server_port}/gateway/"
        binary = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")) / "debug/marker-api"
        api = subprocess.Popen([binary, "--single-worker", "--web-dir", ROOT / "web/dist",
                                "--cad-python", sys.executable, "--data-dir", tmp / "data",
                                "--bind", "127.0.0.1:0"], stdout=subprocess.PIPE, text=True,
                               env=dict(os.environ, MARKER_PROVIDER_ACCESS_FILE=str(access),
                                        SSL_CERT_FILE=str(cert)))
        try:
            url = read_line(api).split()[1]
            headers = {"Content-Type": "application/json", "x-workbench-access": token}

            def post(path, **body):
                with urlopen(Request(url + path, json.dumps(body).encode(), headers), timeout=10) as r:
                    return json.load(r)

            def save(path, key):
                return post("/v1/provider", action="save", base=base + path, model="demo", key=key)

            def send(config):
                headers["x-provider-version"] = config["version"]
                project = post("/v1/projects", submission_id=str(uuid4()), start={"kind": "blank"})
                sid = project["default_session_id"]
                reply = post(f"/v1/sessions/{sid}/messages", submission_id=str(uuid4()),
                             text="hello", attachments=[], source_context=dict(
                                 base_preview_id=None, source_commit_id=None, expected_input_revision=0))
                assert reply["source_dispatch"]["status"] == "accepted"

            first = save("a/v1/", "demo-A")
            try:
                save("b/v1", "")
            except HTTPError as error:
                assert error.code == 422 and json.load(error)["error"]["code"] == "bad_input"
            else:
                raise AssertionError("same-origin path change reused old authorization")
            assert post("/v1/provider", action="read") == first
            send(first)
            send(save("b/v1", "demo-B"))
            assert seen == [("/gateway/a/v1/responses", "Bearer demo-A"),
                            ("/gateway/b/v1/responses", "Bearer demo-B")]
            print("PASS isolated nested Responses paths")
        finally:
            HttpContract.stop(api)
            server.shutdown()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check(Path(directory))

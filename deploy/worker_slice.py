"""One trusted local API and Worker. Only a UUID and status cross the socket."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import time
from uuid import UUID

CLI_SHA = "4062fbda07c80e3c4c86c91f01325edb3fec83b8c62bab0c8a33b489ab2c8647"
PRESETS_SHA = "423a8cf0b361c26e6e00ec609fc9fcf6a5d8d2d34dbb1706d58112df37932368"
ADAPTER = Path(__file__).resolve().parents[1] / "slicer/bambu_job.py"


class SliceLane:
    def __init__(self, root, runtime):
        self.root = root.resolve(strict=True)
        self.address = self.root / "bambu.sock"
        self.cli = runtime / "bin/bambu-studio"
        self.profiles = runtime / "resources/profiles/BBL"
        self.env = dict(os.environ, LD_LIBRARY_PATH=os.pathsep.join(filter(None, (str(self.cli.parent), os.getenv("LD_LIBRARY_PATH")))), HOME="/tmp")
        self.verify()
        subprocess.run([sys.executable, "-I", ADAPTER, "--check", self.cli, self.profiles],
                       env=self.env, check=True, timeout=25)
        # The Worker holds the exclusive work volume lock before opening the lane.
        self.address.unlink(missing_ok=True)
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(self.address))
        self.listener.listen(1)
        self.listener.setblocking(False)

    def verify(self):
        with self.cli.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != CLI_SHA:
                raise ValueError("Expected extracted Ubuntu 24 Bambu Studio 02.09.02.62")
        adapter = runpy.run_path(str(ADAPTER))
        sources = {}
        for kind, name in adapter["PRESETS"].items():
            adapter["flatten"](self.profiles, kind, name, sources)
        if hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest() != PRESETS_SHA:
            raise ValueError("H2C / 0.20mm Standard / PETG Basic preset digest mismatch")

    def poll(self, worker):
        try:
            conn, _ = self.listener.accept()
        except BlockingIOError:
            return
        with conn:
            try:
                conn.settimeout(10)
                self.verify()
                conn.sendall(b"H2C1")
                with conn.makefile("rb") as stream:
                    key = stream.read(36).decode("ascii")
                if not key or str(UUID(key)) != key:
                    return
                cwd = self.root / ("slice-work-" + key)
                if cwd.is_symlink() or json.loads((cwd / "job.json").read_bytes())["slice_id"] != key:
                    return
                with (cwd / "slice.log").open("xb") as log:
                    child = subprocess.Popen([sys.executable, "-I", ADAPTER, self.cli, self.profiles],
                                             env=self.env, cwd=cwd, start_new_session=True,
                                             stdin=subprocess.DEVNULL, stdout=log, stderr=log)
                    deadline = time.monotonic() + 165
                    while child.poll() is None:
                        if worker.stopping.wait(.2) or time.monotonic() >= deadline:
                            worker.terminate_group(child)
                            break
                conn.sendall(bytes([child.returncode == 0]))
            except (OSError, ValueError, KeyError) as exc:
                print(f"Bambu Worker request failed: {exc}", file=sys.stderr, flush=True)

    def close(self):
        self.listener.close()
        self.address.unlink(missing_ok=True)

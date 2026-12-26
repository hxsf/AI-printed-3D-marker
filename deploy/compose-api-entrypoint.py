#!/usr/bin/env python3
"""Shared API. The optional project broker has a private control volume."""
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

DATA = Path('/data')
MARKER = DATA / '.marker-single-worker'
IDENTITY = 'marker-single-worker/v1\n'
READY = Path('/tmp/marker-stack-ready')


def validate_revision(value):
    if not re.fullmatch(r'[0-9a-f]{40}', value):
        raise RuntimeError('IMAGE_TAG must be the complete lowercase 40-character commit SHA; latest and short tags are not accepted.')


def prepare_volume():
    DATA.mkdir(exist_ok=True)
    if MARKER.exists():
        if MARKER.read_text() != IDENTITY:
            raise RuntimeError('Unrecognized single-worker volume marker; use a new dedicated volume.')
    elif any(DATA.iterdir()):
        raise RuntimeError('Single-worker mode refuses an existing nonempty data directory; use a new dedicated volume, not review/full data.')
    else:
        MARKER.write_text(IDENTITY)


def main():
    validate_revision(os.environ.get('MARKER_IMAGE_TAG', ''))
    broker = os.environ.get("MARKER_BROKER_SOCKET")
    if broker and os.environ.get("MARKER_API_REVISION") != os.environ["MARKER_IMAGE_TAG"]:
        raise RuntimeError("API image revision does not match IMAGE_TAG.")
    prepare_volume()
    READY.unlink(missing_ok=True)
    command = [
        '/app/bin/marker-api', '--single-worker', '--web-dir', '/app/web/dist',
        '--cad-python', sys.executable, '--data-dir', str(DATA), '--bind', '0.0.0.0:3000',
    ]
    if broker:
        # The user reads this local token explicitly. Never put it in logs,
        # image metadata, the project database or the shared control directory.
        access = Path(os.environ["MARKER_PROVIDER_ACCESS_FILE"])
        if access != Path("/run/marker-auth/access") or not Path(broker).is_socket():
            raise RuntimeError("Missing dedicated access directory or project manager socket.")
        try:
            fd = os.open(access, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if access.is_symlink() or not access.is_file():
                raise RuntimeError("Invalid workbench access file")
        else:
            with os.fdopen(fd, "w", encoding="ascii") as out:
                out.write(secrets.token_hex(32) + "\n")
        command += ["--project-manager-socket", broker]
    child = subprocess.Popen(command, cwd='/app')

    def stop(_signum=None, _frame=None):
        READY.unlink(missing_ok=True)
        if child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        opener = build_opener(ProxyHandler({}))
        for _ in range(300 if broker else 120):
            if child.poll() is not None:
                return child.returncode or 1
            try:
                with opener.open('http://127.0.0.1:3000/health', timeout=1) as response:
                    if response.status == 200:
                        break
            except (URLError, TimeoutError):
                time.sleep(.25)
        else:
            raise RuntimeError('Single-worker API did not become healthy within the startup window.')
        READY.write_text('ready\n')
        print("Project modeling API ready." if broker else "STEP import and review API ready.", flush=True)
        return child.wait()
    finally:
        stop()
        try:
            child.wait(timeout=65 if broker else 20)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


if __name__ == '__main__':
    raise SystemExit(main())

#!/usr/bin/env python3
"""Initialize only a dedicated single-worker API volume, then serve the API."""
import os
from pathlib import Path
import re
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
    prepare_volume()
    READY.unlink(missing_ok=True)
    command = [
        '/app/bin/marker-api', '--single-worker', '--web-dir', '/app/web/dist',
        '--cad-python', sys.executable, '--data-dir', str(DATA), '--bind', '0.0.0.0:3000',
    ]
    child = subprocess.Popen(command, cwd='/app')

    def stop(_signum=None, _frame=None):
        READY.unlink(missing_ok=True)
        if child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        opener = build_opener(ProxyHandler({}))
        for _ in range(120):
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
        print("Single-worker API ready for review and read-only STEP imports.", flush=True)
        return child.wait()
    finally:
        stop()
        try:
            child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


if __name__ == '__main__':
    raise SystemExit(main())

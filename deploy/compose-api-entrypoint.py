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
        if (DATA / 'state.sqlite3').exists() and not (DATA / 'workbench-sessions.json').exists():
            raise RuntimeError('Initial sample import did not finish. Keep this volume for inspection and use a new dedicated volume; no automatic reseed.')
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
    decision = os.environ.get('MARKER_WORKER_INITIAL_PROJECT_DECISION', '').strip()
    if decision:
        command.extend(['--worker-initial-project-decision', decision])
    studio = os.environ.get('MARKER_BAMBU_STUDIO', '').strip()
    profiles = os.environ.get('MARKER_BAMBU_PROFILES', '').strip()
    if studio or profiles:
        if not (studio and profiles):
            raise RuntimeError('Set both MARKER_BAMBU_STUDIO and MARKER_BAMBU_PROFILES.')
        command.extend(['--bambu-studio', studio, '--bambu-profiles', profiles])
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
        subprocess.run([
            sys.executable, '/app/web/scripts/seed-review.py',
            '--api', 'http://127.0.0.1:3000', '--bin-dir', '/app/bin',
            '--registry', str(DATA / 'workbench-sessions.json'), '--create-project',
        ], check=True, timeout=90)
        READY.write_text('public-samples-ready\n')
        print("Single-worker ready: public B edits, read-only STEP sessions, "
              f"offline first project {'enabled' if decision else 'disabled'}.", flush=True)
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

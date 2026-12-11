#!/usr/bin/env python3
"""Start the explicit archive-review service and import the public A/B fixtures."""
import signal
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

DATA = Path('/data')
MARKER = DATA / '.marker-review-only'
IDENTITY = 'marker-review-only/v1\n'


def main():
    DATA.mkdir(exist_ok=True)
    if MARKER.exists():
        if MARKER.read_text() != IDENTITY:
            raise RuntimeError('Unrecognized review volume marker; use a new dedicated volume.')
    elif any(DATA.iterdir()):
        raise RuntimeError('Review-only refuses an existing nonempty data directory. Use a new dedicated volume.')
    else:
        MARKER.write_text(IDENTITY)
    child = subprocess.Popen([
        '/app/bin/marker-api', '--review-only', '--web-dir', '/app/web/dist',
        '--cad-python', sys.executable, '--data-dir', str(DATA), '--bind', '0.0.0.0:3000',
    ], cwd='/app')

    def stop(_signum=None, _frame=None):
        if child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        for _ in range(120):
            if child.poll() is not None:
                return child.returncode or 1
            try:
                with urlopen('http://127.0.0.1:3000/health', timeout=1) as response:
                    if response.status == 200:
                        break
            except (URLError, TimeoutError):
                time.sleep(0.25)
        else:
            raise RuntimeError('Review API did not become healthy within the startup window.')
        subprocess.run([
            sys.executable, '/app/web/scripts/seed-review.py',
            '--api', 'http://127.0.0.1:3000', '--bin-dir', '/app/bin',
            '--registry', str(DATA / 'workbench-sessions.json'),
        ], check=True, timeout=90)
        print('Review-only ready: public A/B archives, annotations and CAD queries; no modeling Agent or slicer.', flush=True)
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

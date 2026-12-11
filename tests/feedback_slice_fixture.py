#!/usr/bin/env python3
"""Generate only public blind-hole blocks with the existing real CAD producer.

This fixture is not a managed Agent run or a user model. It uses the old flat
profile from the public 16 x 16 mm blind-hole test, with no paint or private
geometry. B only changes the block height, not the hole or support settings.
Every snapshot byte comes from cad_samples.source_runner.
"""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys


SOURCE = '''import cadquery as cq

PARAMETERS = {"block_width": 16.0, "block_height": BLOCK_HEIGHT, "hole_opening_radius": 2.22,
              "flat_tip_radius": FLAT_RADIUS}

def make_model(_version):
    profile = [(2.22, 0), (2.0, .22), (2.0, 3.35), (1.75, 3.60), TAIL]
    hole = cq.Workplane("XZ").polyline([(0, 0), *profile]).close().revolve(360, (0, 0), (0, 1)).val()
    return cq.Workplane("XY").box(16, 16, BLOCK_HEIGHT, centered=(True, True, False)).val().cut(hole)
'''


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--reuse-a', action='store_true', help='Reuse the saved successful A after a B-only export rejection')
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    out = args.output.resolve()
    assert args.reuse_a or not out.exists(), 'Choose an unused fixture directory'
    out.mkdir(parents=True, mode=0o700, exist_ok=args.reuse_a)
    for name in ('home', 'tmp', 'cache'):
        (out / name).mkdir(mode=0o700, exist_ok=args.reuse_a)
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(out / 'home'),
           'TMPDIR': str(out / 'tmp'), 'XDG_CACHE_HOME': str(out / 'cache'),
           'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1',
           'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'}
    code = '''import json, sys
from pathlib import Path
from tempfile import TemporaryDirectory
sys.path.insert(0, sys.argv[1])
from cad_samples.source_runner.__main__ import build
with TemporaryDirectory() as directory:
    result = build(Path(directory), json.loads(Path(sys.argv[2]).read_text()))
Path(sys.argv[3]).write_text(json.dumps(result, sort_keys=True))
'''
    base = None
    report = {'scope': 'New public synthetic CAD fixtures, no managed Agent or user data', 'variants': []}
    for name, height in [('a', '6.8'), ('b', '7.2')]:
        directory = out / name
        source = SOURCE.replace('TAIL', '(1.75, 4.30), (.55, 5.50), (0, 5.50)').replace('FLAT_RADIUS', '.55').replace('BLOCK_HEIGHT', height)
        job = {'files': {'__init__.py': '', 'model.py': source},
               'root_identity': {'model_uid': 'public-feedback-blind-hole',
                                 'part_id': 'blind-hole-block', 'version': 'v1'}}
        if base is not None:
            job['base_identity'] = base
        if name == 'a' and args.reuse_a:
            assert json.loads((directory / 'job.json').read_text()) == job
        else:
            directory.mkdir()
            (directory / 'job.json').write_text(json.dumps(job, indent=2))
            with (directory / 'cad.log').open('w') as log:
                subprocess.run([sys.executable, '-I', '-c', code, str(repo), str(directory / 'job.json'),
                                str(directory / 'snapshot.json')], check=True, env=env,
                               stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, timeout=90)
        snapshot = json.loads((directory / 'snapshot.json').read_text())
        manifest_raw = base64.b64decode(snapshot['manifest_base64'], validate=True)
        manifest = json.loads(manifest_raw)
        (directory / 'manifest.json').write_bytes(manifest_raw)
        for filename, encoded in snapshot['artifacts'].items():
            raw = base64.b64decode(encoded, validate=True)
            assert sha(raw) == manifest['artifacts'][filename]['sha256']
            p = directory / filename
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
        for filename, encoded in snapshot['source_files'].items():
            p = directory / 'source' / filename
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(base64.b64decode(encoded, validate=True))
        report['variants'].append({'variant': name, 'identity': manifest['identity'],
                                  'manifest_sha256': sha(manifest_raw),
                                  'snapshot_sha256': sha((directory / 'snapshot.json').read_bytes()),
                                  'volume_mm3': manifest['volume_mm3'], 'bbox_mm': manifest['bbox_mm'],
                                  'kernel': manifest['kernel'], 'parameters': manifest['parameters']})
        base = manifest['identity']
    (out / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()

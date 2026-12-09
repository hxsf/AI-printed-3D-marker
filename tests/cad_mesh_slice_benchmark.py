#!/usr/bin/env python3
"""Compare the public #92 tray using unchanged Bambu slicing and archive paths."""

import argparse
import base64
from contextlib import chdir
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from zipfile import ZipFile
import xml.etree.ElementTree as ET


CLI_OBSERVER = r'''import hashlib
import json
from pathlib import Path
import sys
import os

args = sys.argv[1:]
if '--slice' in args and args[-1] == 'input.3mf':
    names = ['model.stl', 'input.3mf', 'machine.json', 'process.json', 'filament.json', 'preset-sources.json']
    row = {'job': json.loads(Path('job.json').read_text())['slice_id'],
           'inputs': {name: hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in names},
           'arguments': args}
    with open(os.environ['HX92_CLI_TRACE'], 'a') as output:
        output.write(json.dumps(row) + '\n')
studio = os.environ['HX92_REAL_STUDIO']
os.execv(studio, [studio, *args])
'''

PLAN = {"plates": [{"center_mm": [165.0, 160.0], "orientation": "upright"}], "enable_support": False}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(path, obj):
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + '\n')


def prepare(root, directory):
    from cad_mesh_tolerance_benchmark import freeze, build_candidate, info

    inputs = directory / 'inputs'
    inputs.mkdir(parents=True)
    frozen = freeze(inputs)
    prior = json.loads((root / 'docs/evidence/cad-managed-mesh-tolerance.json').read_text())
    target = prior['runs']['angle_028']['files']
    generated = {'frozen_brep': info(frozen[1]['model.brep']), 'meshes': {}, 'kernel': frozen[3]['kernel']}
    assert generated['frozen_brep'] == target['model.brep']
    for name, angle in [('baseline', .12), ('angle_028', .28)]:
        row, bundle = build_candidate(inputs, frozen, name, .05, angle)
        stl = base64.b64decode(bundle['artifacts']['model.stl'])
        (inputs / f'{name}.stl').write_bytes(stl)
        manifest = base64.b64decode(bundle['manifest_base64'])
        generated['meshes'][name] = {'stl': info(stl), 'triangles': row['triangles'],
                                     'manifest_sha256': sha(manifest), 'angular_rad': angle}
        if name == 'angle_028':
            assert info(stl) == target['model.stl'], (info(stl), target['model.stl'])
            write(inputs / 'candidate-bundle.json', bundle)
        print('Prepared', name, row['triangles'], sha(stl), flush=True)
    write(inputs / 'inputs.json', generated)


def mesh_in_3mf(data, stl, expected_transform):
    from slicer.bambu_job import stl_mesh, CORE

    vertices, triangles, _ = stl_mesh(stl)
    with ZipFile(io.BytesIO(data)) as f:
        model = ET.fromstring(f.read('3D/3dmodel.model'))
    ns = {'m': CORE}
    item, = model.findall('./m:build/m:item', ns)
    transform = list(map(float, item.get('transform').split()))
    mesh, = model.findall('./m:resources/m:object/m:mesh', ns)
    actual_points = [tuple(float(node.get(axis)) for axis in 'xyz') for node in mesh.findall('./m:vertices/m:vertex', ns)]
    actual_indices = [int(node.get(axis)) for node in mesh.findall('./m:triangles/m:triangle', ns) for axis in ('v1', 'v2', 'v3')]
    assert actual_points == list(vertices) and actual_indices == triangles, 'CLI input project differs from STL'
    assert transform == expected_transform


def direct(root, out, stl, job, studio, profiles, env):
    out.mkdir()
    (out / 'model.stl').write_bytes(stl)
    write(out / 'job.json', job)
    with (out / 'slice.log').open('w') as log:
        p = subprocess.run([sys.executable, str(root / 'slicer/bambu_job.py'), str(studio), str(profiles)],
                           cwd=out, env=env, stdout=log, stderr=subprocess.STDOUT)
    if p.returncode:
        raise RuntimeError(f'Direct adapter failed ({p.returncode}). See {out / "slice.log"}')
    print('Direct slice completed', out.name, flush=True)


def archive_and_slice(client, bundle, out, stl):
    out.mkdir()
    session = client.session()
    attempt = client.start(session, 0)
    preview = client.request('POST', f"/v1/attempts/{attempt['id']}/previews", {
        'input_revision': attempt['input_revision'], 'snapshot': bundle, 'complete': True,
    }, expected=201)
    assert preview['snapshot']['manifest_sha256'] == sha(base64.b64decode(bundle['manifest_base64']))
    model_path = f"/v1/previews/{preview['id']}"
    assert client.request('GET', model_path + '/model.stl', raw=True) == stl
    approval = client.request('POST', model_path + '/approve',
                              {'manifest_sha256': preview['snapshot']['manifest_sha256']})
    assert approval['model_stl_sha256'] == sha(stl)
    accepted = client.request('POST', f"/v1/model-approvals/{approval['id']}/slices", PLAN, expected=202)
    path = f"/v1/slices/{accepted['job']['slice_id']}"
    deadline = time.monotonic() + 170
    while time.monotonic() < deadline:
        receipt = client.request('GET', path)
        if receipt['state'] != 'running':
            break
        time.sleep(.25)
    if receipt['state'] != 'ready':
        if log := receipt.get('failure', {}).get('log_url'):
            (out / 'slice.log').write_bytes(client.request('GET', log, raw=True))
        raise RuntimeError(f'API slice did not complete: {receipt}. See {out / "slice.log"}')
    result = receipt['result']
    for name, expected in result['artifacts'].items():
        data = client.request('GET', f'{path}/artifacts/{name}', raw=True)
        assert {'byte_length': len(data), 'sha256': sha(data)} == expected, name
        (out / name).write_bytes(data)
    raw_receipt = client.request('GET', f'{path}/artifacts/receipt.json', raw=True)
    assert sha(raw_receipt) == receipt['receipt']['sha256'] and json.loads(raw_receipt) == result
    assert result['job']['approval'] == approval and result['job']['plan'] == PLAN
    assert json.loads((out / 'job.json').read_text()) == result['job']
    assert not receipt['confirmation']
    assert client.request('GET', '/v1/print-queue')['items'] == []
    assert client.request('GET', '/v1/releases')['items'] == []
    write(out / 'receipt.json', receipt)
    write(out / 'observations.json', result['slicer_observations'])
    write(out / 'preview.json', {'preview_id': preview['id'], 'source_commit_id': preview['source_commit_id'],
                                 'approval': approval})
    print('Archive and API slice completed', preview['id'], flush=True)
    return result['job']


def run_api(root, opts, studio, profile, stl):
    import http_contract
    from managed_agent_http import ManagedContract

    http_contract.BIN_DIR = root / 'target/release'
    client = ManagedContract(methodName='runTest')
    client.api_args = ('--bambu-studio', str(studio), '--bambu-profiles', str(opts.profiles),
                       '--cad-python', sys.executable)
    out = opts.output / profile
    bundle = json.loads((opts.output / 'inputs/candidate-bundle.json').read_text())
    try:
        client.setUp()
        return archive_and_slice(client, bundle, out, stl)
    finally:
        if getattr(client, 'api_log', None) and client.api_log.exists():
            (opts.output / f'{profile}-server.log').write_bytes(client.api_log.read_bytes())
        client.doCleanups()


def slicer_environment(opts):
    os.environ.pop('OPENAI_API_KEY', None)
    os.environ.update(HX92_REAL_STUDIO=str(opts.studio),
                      HX92_CLI_TRACE=str(opts.output / 'cli-invocations.jsonl'))
    return dict(os.environ)


def run_slices(root, opts):
    directory = opts.output
    inputs = directory / 'inputs'
    meshes = json.loads((inputs / 'inputs.json').read_text())['meshes']
    default_stl = (inputs / 'baseline.stl').read_bytes()
    candidate_stl = (inputs / 'angle_028.stl').read_bytes()
    trace = directory / 'cli-invocations.jsonl'
    trace.touch(exist_ok=False)
    studio = directory / 'observe-bambu-cli'
    studio.write_text(f'#!{sys.executable}\n' + CLI_OBSERVER)
    studio.chmod(0o700)
    env = slicer_environment(opts)
    api_out = directory / 'candidate-api'
    job = run_api(root, opts, studio, api_out.name, candidate_stl)

    # Use the same job marker and object identifiers so any path differences are measurable.
    candidate_out = directory / 'candidate-direct'
    direct(root, candidate_out, candidate_stl, job, studio, opts.profiles, env)
    default_job = {**job, 'approval': {'id': 'direct-reference-only', 'preview_id': 'not-archived',
                                       'manifest_sha256': meshes['baseline']['manifest_sha256'],
                                       'model_stl_sha256': sha(default_stl)}}
    default_out = directory / 'baseline-direct'
    direct(root, default_out, default_stl, default_job, studio, opts.profiles, env)

    audits = [json.loads(line) for line in trace.read_text().splitlines()]
    assert len(audits) == 3
    transform_expected = [1, 0, 0, 0, 1, 0, 0, 0, 1, 165.0, 160.0, 0.0]
    evidence = {'plan': PLAN, 'cli_launcher_sha256': sha(opts.studio.read_bytes()), 'runs': {}}
    for folder, stl, audit in zip((api_out, candidate_out, default_out), (candidate_stl, candidate_stl, default_stl), audits, strict=True):
        assert audit['inputs']['model.stl'] == sha(stl)
        per_plate = json.loads((folder / 'plate_1-input.json').read_text())
        assert all(audit['inputs'][name] == digest == sha((folder / name).read_bytes())
                   for name, digest in per_plate['input_sha256'].items())
        mesh_in_3mf((folder / 'input.3mf').read_bytes(), stl, transform_expected)
        observations = json.loads((folder / 'observations.json').read_text())
        evidence['runs'][folder.name] = {**observations, 'stl_sha256_at_cli': sha(stl),
                                         'mesh_equals_cli_input_project': True,
                                         'gcode_sha256': sha((folder / 'plate_1.gcode').read_bytes())}
    for name in ('machine.json', 'process.json', 'filament.json', 'preset-sources.json'):
        assert len({audit['inputs'][name] for audit in audits}) == 1, name
    with ZipFile(api_out / 'input.3mf') as api_project, ZipFile(candidate_out / 'input.3mf') as direct_project:
        assert api_project.namelist() == direct_project.namelist()
        assert all(api_project.read(name) == direct_project.read(name) for name in api_project.namelist())
    evidence['same_preset_files'] = True
    evidence['candidate_cli_project_members_exactly_equal'] = True
    evidence['candidate_cli_project_zip_exactly_equal'] = audits[0]['inputs']['input.3mf'] == audits[1]['inputs']['input.3mf']
    evidence['candidate_gcode_exactly_equal'] = (api_out / 'plate_1.gcode').read_bytes() == (candidate_out / 'plate_1.gcode').read_bytes()
    write(directory / 'slice-evidence.json', evidence)


def replay_captured(out, original, stl, audit, studio, env):
    from slicer import bambu_job

    out.mkdir()
    for name in ('job.json', 'input.3mf', 'machine.json', 'process.json', 'filament.json', 'preset-sources.json'):
        shutil.copyfile(original / name, out / name)
    (out / 'model.stl').write_bytes(stl)
    job = json.loads((original / 'job.json').read_text())
    plan = json.loads((original / 'plate_1-input.json').read_text())['placement']
    replay_env = {key: value for key, value in env.items() if key not in ('DISPLAY', 'WAYLAND_DISPLAY')}
    replay_env['LC_ALL'] = 'C'
    for key, name in [('XDG_CONFIG_HOME', 'xdg-config'), ('XDG_CACHE_HOME', 'xdg-cache'), ('XDG_RUNTIME_DIR', 'xdg-runtime')]:
        (out / name).mkdir(mode=0o700)
        replay_env[key] = str(out / name)
    (out / 'bambu-data').mkdir(mode=0o700)
    arguments = list(audit['arguments'])
    arguments[arguments.index('--datadir') + 1] = str(out / 'bambu-data')
    arguments[arguments.index('--outputdir') + 1] = str(out)
    with (out / 'slice.log').open('w') as log:
        subprocess.run([str(studio), *arguments], cwd=out, env=replay_env, timeout=150,
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    replayed = json.loads(Path(env['HX92_CLI_TRACE']).read_text().splitlines()[-1])
    assert replayed['inputs'] == audit['inputs']
    with chdir(out):
        observations = bambu_job.capture(job, [plan], f"; marker_slice_job={job['slice_id']}", bambu_job.stl_mesh(stl))
        write(Path('observations.json'), observations)


def repeat_slices(root, opts):
    directory = opts.output
    original = directory / 'candidate-api'
    original_job = json.loads((original / 'job.json').read_text())
    baseline_job = json.loads((directory / 'baseline-direct/job.json').read_text())
    inputs = directory / 'inputs'
    baseline_stl = (inputs / 'baseline.stl').read_bytes()
    candidate_stl = (inputs / 'angle_028.stl').read_bytes()
    env = slicer_environment(opts)
    studio = directory / 'observe-bambu-cli'
    trace = Path(env['HX92_CLI_TRACE'])
    first_audit = json.loads(trace.read_text().splitlines()[0])
    assert first_audit['job'] == original_job['slice_id']
    assert sha(candidate_stl) == first_audit['inputs']['model.stl']
    for iteration in (2, 3):
        direct(root, directory / f'baseline-direct-{iteration}', baseline_stl, baseline_job, studio, opts.profiles, env)
        direct(root, directory / f'candidate-direct-{iteration}', candidate_stl, original_job, studio, opts.profiles, env)
    for iteration in (1, 2):
        replay_captured(directory / f'candidate-captured-{iteration}', original, candidate_stl, first_audit, studio, env)
    job = run_api(root, opts, studio, 'candidate-api-2', candidate_stl)
    audit = json.loads(trace.read_text().splitlines()[-1])
    out = directory / 'candidate-api-2'
    assert audit['job'] == job['slice_id'] and audit['inputs']['model.stl'] == sha(candidate_stl)
    assert audit['inputs']['input.3mf'] == sha((out / 'input.3mf').read_bytes())
    mesh_in_3mf((out / 'input.3mf').read_bytes(), candidate_stl, [1, 0, 0, 0, 1, 0, 0, 0, 1, 165, 160, 0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--studio', type=Path, required=True)
    parser.add_argument('--profiles', type=Path, required=True)
    parser.add_argument('phase', choices=['prepare', 'slice', 'repeat'])
    options = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    options.output = options.output.resolve()
    options.studio = options.studio.absolute()
    options.profiles = options.profiles.resolve()
    options.output.mkdir(parents=True, exist_ok=True)
    sys.path[:0] = [str(root), str(root / 'tests')]
    if options.phase == 'prepare':
        prepare(root, options.output)
    elif options.phase == 'slice':
        run_slices(root, options)
    else:
        repeat_slices(root, options)


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Import a public STEP through an empty Compose stack, then reopen with Worker stopped."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import time
from urllib.request import Request, build_opener, ProxyHandler
from uuid import uuid4

from cad_snapshot_contract import fixture_dir


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--api', default='http://127.0.0.1:3000')
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--phase', choices=['task', 'reopen'], required=True)
    args = parser.parse_args()
    opener = build_opener(ProxyHandler({}))

    def request(path, body=None, raw=False):
        step = isinstance(body, bytes)
        data = body if step or body is None else json.dumps(body).encode()
        headers = {} if data is None else {'Content-Type': 'model/step' if step else 'application/json'}
        req = Request(args.api.rstrip('/') + path, data=data, headers=headers, method='PUT' if step else None)
        with opener.open(req, timeout=60) as response:
            payload = response.read()
            return payload if raw else json.loads(payload)

    def archive(receipt):
        assert receipt['state'] == 'ready' and receipt['read_only']
        root = '/v1/sessions/' + receipt['session_id']
        session = request(root)
        preview, = request(root + '/previews')
        assert preview['id'] == receipt['preview_id'] == session['current_preview_id']
        assert preview['attempt_id'] == receipt['attempt_id'] and preview['base_preview_id'] is None
        assert preview['binding_status'] == 'bound' and not preview.get('source_commit_id')
        hashes = {}
        for entry in preview['snapshot']['artifacts']:
            data = request(entry['download_url'], raw=True)
            digest = sha256(data).hexdigest()
            assert digest == entry['sha256'] and len(data) == entry['byte_length'] > 0
            hashes[entry['name']] = digest
        assert {'model.glb', 'model.stl', 'geometry-index.json'} <= hashes.keys()
        assert hashes['origin.step'] == receipt['sha256']
        assert hashes['model.brep'] == preview['cad_identity']['geometry_sha256']
        assert hashes['manifest.json'] == preview['snapshot']['manifest_sha256']
        return dict(receipt=receipt, session=session, events=request(root + '/events'),
                    preview=preview, hashes=hashes)

    assert request('/health')['status'] == 'ok'
    assert b'<html' in request('/', raw=True).lower()
    if args.phase == 'task':
        assert not request('/workbench-sessions.json')['sessions']
        project = request('/v1/projects', dict(submission_id=str(uuid4()), start={'kind': 'blank'}))
        assert not request('/v1/sessions/' + project['default_session_id'] + '/previews')
        path = f"/v1/projects/{project['project_id']}/step-sessions/{uuid4()}"
        step = (fixture_dir() / 'model.step').read_bytes()
        queued = request(path, step)
        assert queued['sha256'] == sha256(step).hexdigest() and queued['byte_length'] == len(step)
        deadline = time.monotonic() + 180
        while True:
            receipt = request(path)
            assert receipt['attempt_id'] == queued['attempt_id']
            if receipt['state'] in ('ready', 'failed', 'cancelled'):
                break
            assert time.monotonic() < deadline, 'Worker did not finish STEP import within 180 s'
            time.sleep(.5)
        state = archive(receipt)
        args.state.parent.mkdir(parents=True, exist_ok=True)
        args.state.write_text(json.dumps(state) + '\n')
    else:
        state = json.loads(args.state.read_text())
        previous = state['receipt']
        path = f"/v1/projects/{previous['project_id']}/step-sessions/{previous['submission_id']}"
        receipt = request(path)
        assert archive(receipt) == state
    print(json.dumps(dict(phase=args.phase, step=receipt['sha256'], preview=receipt['preview_id'],
                          assets=len(state['hashes']))))


if __name__ == '__main__':
    main()

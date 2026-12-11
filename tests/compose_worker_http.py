#!/usr/bin/env python3
"""Check one public parameter job through a running production Compose API.

Use a dedicated empty Compose volume. Run `task`, restart API/stop Worker, then
run `reopen` with the same --state file. This script never launches another Agent
or uploads a fabricated candidate. The service Worker must do the CAD work.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import time
from urllib.request import Request, build_opener, ProxyHandler


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--api', default='http://127.0.0.1:3000')
    p.add_argument('--state', type=Path, required=True)
    p.add_argument('--phase', choices=['task', 'reopen'], required=True)
    args = p.parse_args()
    opener = build_opener(ProxyHandler({}))

    def request(path, body=None, raw=False):
        data = None if body is None else json.dumps(body).encode()
        req = Request(args.api.rstrip('/') + path, data=data,
                      headers={} if data is None else {'Content-Type': 'application/json'})
        with opener.open(req, timeout=60) as response:
            payload = response.read()
            return payload if raw else json.loads(payload)

    def assets(preview):
        result = {}
        for entry in preview['snapshot']['artifacts']:
            data = request(entry['download_url'], raw=True)
            digest = hashlib.sha256(data).hexdigest()
            assert digest == entry['sha256'] and len(data) == entry['byte_length']
            result[entry['name']] = digest
        assert 'model.glb' in result and 'model.brep' in result and 'model.stl' in result
        return result

    def section(preview, expected):
        result = request(f"/v1/previews/{preview['id']}/cad-review", {
            'operation': 'section', 'section_id': 'compose-wall', 'revision': 1,
            'origin_mm': [0, 18, 0], 'normal': [0, -1, 0],
        })
        assert result['preview_id'] == preview['id']
        assert result['cad_identity'] == preview['cad_identity']
        wall, = (e for e in result['result']['edges'] if e['geometry_type'] == 'LINE'
                 and all(math.isclose(pt[0], 21.5, abs_tol=1e-7)
                         and math.isclose(pt[1], 18, abs_tol=1e-7)
                         for pt in (e['start_mm'], e['end_mm'])))
        assert math.isclose(wall['length_mm'], expected, abs_tol=1e-7)
        return {'depth_mm': wall['length_mm'],
                'section_brep_sha256': result['result']['brep']['sha256']}

    assert request('/health')['status'] == 'ok'
    assert b'<html' in request('/', raw=True).lower()
    if args.phase == 'task':
        catalog = request('/workbench-sessions.json')
        sid = catalog['sessions'][0]['id']
        session_path = f'/v1/sessions/{sid}'
        previews = request(session_path + '/previews')
        assert len(previews) == 2, 'Use fresh dedicated public-fixture volumes'
        base, = (v for v in previews if v['cad_identity']['version'] == 'b-counterbore')
        original = assets(base)
        assert section(base, 1.8)['depth_mm'] > 0
        declaration = request(f"/v1/previews/{base['id']}/editable-parameters")
        assert declaration['manual_rebuild_available'] is True
        assert declaration['profile'] == 'fan-seat-b-counterbore/v1'
        session = request(session_path)
        attempt = request(session_path + '/parameter-edits', {
            'expected_input_revision': session['input_revision'],
            'base_preview_id': base['id'],
            'parameter': {'parameter_id': 'recess_depth_mm', 'value': 2.4},
        })
        deadline = time.monotonic() + 180
        while True:
            current = request(f"/v1/attempts/{attempt['id']}")
            if current['state'] != 'running':
                break
            assert time.monotonic() < deadline, 'Worker did not finish within 180 s'
            time.sleep(.5)
        assert current['state'] == 'completed', current['state']
        previews = request(session_path + '/previews')
        derived = [v for v in previews if v['attempt_id'] == attempt['id']]
        assert len(previews) == 3 and len(derived) == 1
        child = derived[0]
        assert child['base_preview_id'] == base['id']
        assert child['parameters']['edited_recess_depth_mm'] == 2.4
        frozen = assets(child)
        measured = section(child, 2.4)
        assert assets(request(f"/v1/previews/{base['id']}")) == original
        state = {'session_id': sid, 'base_id': base['id'], 'attempt_id': attempt['id'],
                 'candidate_id': child['id'], 'base_assets': original,
                 'candidate_assets': frozen, 'section': measured,
                 'candidate': child, 'session': request(session_path),
                 'events': request(session_path + '/events')}
        args.state.parent.mkdir(parents=True, exist_ok=True)
        args.state.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n')
        print(json.dumps({'phase': 'task', 'passed': True, 'attempt_id': attempt['id'],
                          'candidate_id': child['id'], 'real_section': measured,
                          'candidate_count': len(derived), 'old_assets_unchanged': True}))
    else:
        state = json.loads(args.state.read_text())
        path = f"/v1/sessions/{state['session_id']}"
        assert request(path) == state['session']
        assert request(path + '/events') == state['events']
        assert len(request(path + '/previews')) == 3
        child = request(f"/v1/previews/{state['candidate_id']}")
        assert child == state['candidate']
        assert assets(child) == state['candidate_assets']
        assert assets(request(f"/v1/previews/{state['base_id']}")) == state['base_assets']
        assert request(f"/v1/attempts/{state['attempt_id']}")['state'] == 'completed'
        print(json.dumps({'phase': 'reopen', 'passed': True, 'history_unchanged': True,
                          'assets_unchanged': True, 'candidate_count': 1}))


if __name__ == '__main__':
    main()

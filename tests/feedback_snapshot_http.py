#!/usr/bin/env python3
"""Exercise frozen feedback exports through the real, local Rust HTTP API.

The successful CAD/message chain is copied from the explicitly identified,
stopped public synthetic client-event-reconnect run. This test never starts an
Agent, CAD worker, browser, slicer, or model. Its second case is an explicitly
synthetic fake-Agent HTTP progress/failed outcome, not a real CAD failure.

Run only with the newly built feedback API, an unused /tmp data directory, and
an unused evidence directory. All subprocess environments are allowlisted.
"""
import argparse
import base64
from contextlib import closing
import gzip
from hashlib import sha256
import io
import json
from pathlib import Path, PurePosixPath
import random
import selectors
import shutil
import sqlite3
import struct
import subprocess
import tarfile
import time
import traceback
from urllib.error import HTTPError
from urllib.request import Request, ProxyHandler, build_opener
from uuid import uuid4
import zlib

from cad_snapshot_contract import bundle


ROOT = Path(__file__).resolve().parents[1]
SEED_REPORT_SHA = '7b33c1ab9e2736d4e979d3a58dc641f6919f2de159aa378fb673bf6f3a1571b5'
MAX_PACK = 8 * 1024 * 1024
SECRET = 'sk-feedbackSyntheticOnly0123456789abcdef0123456789'
BEARER = 'feedbackSyntheticBearerOnly0123456789abcdef'
PASSWORD = 'feedbackSyntheticPasswordOnly0123456789'
CROSSLINE = 'feedbackSyntheticCrosslineOnly0123456789'
RAW_ONLY = 'SYNTHETIC_RAW_CHECKPOINT_MUST_NOT_BE_EXPORTED_674129'
FILE_ONLY = 'SYNTHETIC_WORKSPACE_FILE_MUST_NOT_BE_EXPORTED_674129'
PRIVATE_PATH = '/tmp/synthetic-feedback-private/credential-file'
SENSITIVE = (SECRET, BEARER, PASSWORD, CROSSLINE, RAW_ONLY, FILE_ONLY, PRIVATE_PATH)
SENSITIVE_TEXT = ('公开合成脱敏检查。api_key=' + SECRET + ' Authorization: Bearer ' + BEARER
                  + ' password=' + PASSWORD + ' path=' + PRIVATE_PATH)


def digest(raw):
    return sha256(raw).hexdigest()


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def tree_hashes(root):
    result = {}
    for path in sorted(root.rglob('*')):
        assert not path.is_symlink(), ('Unexpected link in this public synthetic data', path)
        if path.is_file():
            raw = path.read_bytes()
            result[path.relative_to(root).as_posix()] = {'sha256': digest(raw), 'byte_length': len(raw)}
        else:
            assert path.is_dir(), ('Unexpected socket or special file in stopped fixture', path)
    return result


def schema_version(root, *, stopped=False):
    # This is only the explicitly authorized synthetic source/copy, never a user store.
    # The original stopped seed has no nonempty WAL; immutable avoids creating
    # WAL/SHM sidecars even during a read-only SQLite open on that original.
    suffix = '?mode=ro'
    if stopped:
        wal = root / 'state.sqlite3-wal'
        assert not wal.exists() or wal.stat().st_size == 0
        suffix += '&immutable=1'
    with closing(sqlite3.connect((root / 'state.sqlite3').as_uri() + suffix, uri=True)) as db:
        return db.execute('PRAGMA user_version').fetchone()[0]


def feedback_count(root):
    with sqlite3.connect((root / 'state.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
        return db.execute('SELECT COUNT(*) FROM feedback_snapshots').fetchone()[0]


def png(width=2, height=2, seed=0, metadata=True):
    """Public deterministic pixels; no screenshots or user-provided images."""
    def chunk(kind, raw):
        return struct.pack('>I', len(raw)) + kind + raw + struct.pack('>I', zlib.crc32(kind + raw))
    pixels = random.Random(seed).randbytes(width * height * 3)
    rows = b''.join(b'\0' + pixels[y * width * 3:(y + 1) * width * 3] for y in range(height))
    result = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
    if metadata:
        result += chunk(b'tEXt', ('Comment\0' + SECRET).encode())
    return result + chunk(b'IDAT', zlib.compress(rows, level=0)) + chunk(b'IEND', b'')


def values_for_key(value, key):
    if isinstance(value, dict):
        return ([value[key]] if key in value else []) + [item for child in value.values()
                for item in values_for_key(child, key)]
    if isinstance(value, list):
        return [item for child in value for item in values_for_key(child, key)]
    return []


class HTTP:
    def __init__(self, args):
        self.args, self.process, self.url = args, None, None
        self.requests, self.starts, self.exits = [], [], []
        for name in ('home', 'tmp'):
            (args.output / name).mkdir(mode=0o700)
        self.env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(args.output / 'home'),
                    'TMPDIR': str(args.output / 'tmp'), 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8',
                    'PYTHONDONTWRITEBYTECODE': '1', 'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'}
        self.opener = build_opener(ProxyHandler({}))

    def start(self, label):
        assert self.process is None
        self.log = (self.args.output / (label + '-api.log')).open('w')
        command = [str(self.args.api_binary), '--data-dir', str(self.args.data), '--bind', '127.0.0.1:0']
        self.process = subprocess.Popen(command, cwd=self.args.repo, env=self.env,
                                        stdout=subprocess.PIPE, stderr=self.log, text=True)
        self.starts.append({'label': label, 'pid': self.process.pid, 'command': command,
                            'env_keys': sorted(self.env), 'model_or_Agent_configuration': False})
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            assert selector.select(20), 'API did not report readiness'
            line = self.process.stdout.readline().strip()
        assert line.startswith('LISTENING http://127.0.0.1:'), line
        self.url = line.removeprefix('LISTENING ')

    def stop(self):
        if self.process is None:
            return
        process = self.process
        if process.poll() is None:
            process.terminate()
        forced = False
        try:
            code = process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            forced = True
            process.kill()
            code = process.wait(timeout=10)
        self.process = None
        self.exits.append({'pid': process.pid, 'exit_code': code, 'forced_after_shutdown_timeout': forced})
        process.stdout.close()
        self.log.close()
        assert code == 0, ('API did not shut down cleanly', code)

    def request(self, method, path, body=None, expected=200, raw=False):
        assert path.startswith('/v1/') and '://' not in path
        data = None if body is None else encoded(body)
        request = Request(self.url + path, data=data, method=method,
                          headers={'Content-Type': 'application/json'} if data is not None else {})
        try:
            response = self.opener.open(request, timeout=30)
        except HTTPError as error:
            response = error
        with response:
            content, status = response.read(), response.status
            headers = {key.lower(): value for key, value in response.headers.items()
                       if key.lower() in {'content-type', 'content-disposition', 'cache-control', 'etag',
                                          'x-content-type-options', 'content-length'}}
        record = {'method': method, 'path': path, 'status': status,
                  'request_byte_length': len(data or b''), 'response_byte_length': len(content),
                  'response_sha256': digest(content), 'headers': headers}
        if data is not None:
            record['request_sha256'] = digest(data)
        if not raw and len(content) < 65536:
            record['body'] = json.loads(content)
        self.requests.append(record)
        segments = path.split('/')
        if len(segments) > 4 and segments[4] in ('feedback', 'feedback-actions'):
            assert headers.get('cache-control') == 'no-store', record
            assert headers.get('x-content-type-options') == 'nosniff', record
        allowed = (expected,) if isinstance(expected, int) else expected
        assert status in allowed, (method, path, status, content[:1200])
        return (content, headers) if raw else json.loads(content)

    def get(self, path):
        return self.request('GET', path)

    def post(self, path, body, expected=201):
        return self.request('POST', path, body, expected)

    def messages(self, sid):
        result, after = [], 0
        while True:
            page = self.get(f'/v1/sessions/{sid}/messages?after={after}')
            if not page:
                return result
            assert all(row['session_id'] == sid and row['id'] > after for row in page)
            result.extend(page)
            after = page[-1]['id']

    def state(self, sid):
        root = '/v1/sessions/' + sid
        return {'session': self.get(root), 'events': self.get(root + '/events'),
                'previews': self.get(root + '/previews'), 'messages': self.messages(sid)}


def ordinary_message(http, sid, text, attachments=None):
    return http.post(f'/v1/sessions/{sid}/messages', {'submission_id': str(uuid4()),
                     'text': text, 'attachments': attachments or []})


def start_attempt(http, sid, base, goal):
    return http.post(f'/v1/sessions/{sid}/attempts', {
        'expected_input_revision': http.get('/v1/sessions/' + sid)['input_revision'],
        'base_preview_id': base, 'goal': goal})


def publish(http, attempt, fixture, variant='v2'):
    return http.post('/v1/attempts/' + attempt['id'] + '/previews', {
        'input_revision': attempt['input_revision'], 'snapshot': bundle(variant, sample_root=fixture)})


def finish(http, attempt, outcome):
    return http.post('/v1/attempts/' + attempt['id'] + '/finish', {
        'input_revision': attempt['input_revision'], 'outcome': outcome}, expected=200)


def progress(http, attempt, text):
    return http.post('/v1/attempts/' + attempt['id'] + '/events', {
        'input_revision': attempt['input_revision'], 'preview_id': None, 'message': text})


def supplement(http, attempt, preview, raw, label):
    receipt = http.post(f"/v1/attempts/{attempt['id']}/previews/{preview['id']}/supplements", {
        'input_revision': attempt['input_revision'], 'submission_id': str(uuid4()),
        'material': {'kind': 'image', 'alt': label, 'data_base64': base64.b64encode(raw).decode()}})
    payload = receipt['payload']['material']
    return receipt, payload


def archive_hashes(http, previews):
    result = {}
    for preview in previews:
        assets = {}
        for item in preview['snapshot']['artifacts']:
            raw, _ = http.request('GET', item['download_url'], raw=True)
            assert digest(raw) == item['sha256'] and len(raw) == item['byte_length']
            assets[item['name']] = {'sha256': digest(raw), 'byte_length': len(raw)}
        result[preview['id']] = assets
    return result


def feedback_body(event_id, preview_id, *, message_id=None, evidence=None, expected=None, actual=None):
    result = {'submission_id': str(uuid4()), 'event_id': event_id, 'preview_id': preview_id,
              'expected': expected or '希望保留更大的开口。 ' + SENSITIVE_TEXT,
              'actual': actual or '当前真实归档开口半径为 10 mm，用户认为不合意。 ' + SENSITIVE_TEXT,
              'description': '公开合成跨行赋值脱敏。 OPENAI_API_KEY\n=' + CROSSLINE,
              'evidence': evidence or []}
    if message_id is not None:
        result['message_id'] = message_id
    return result


def action(http, sid, content):
    body = {'submission_id': str(uuid4()), 'action': content}
    receipt = http.post(f'/v1/sessions/{sid}/feedback-actions', body)
    assert receipt['session_id'] == sid and receipt['action'] == content
    assert receipt['origin'] == 'explicit_http_record'
    return body, receipt


def unpack(http, sid, receipt, output, forbidden=SENSITIVE):
    assert receipt['session_id'] == sid
    archive = receipt['archive']
    assert archive['media_type'] == 'application/gzip'
    assert archive['download_url'] == f"/v1/sessions/{sid}/feedback/{receipt['id']}/bundle"
    raw, headers = http.request('GET', archive['download_url'], raw=True)
    assert digest(raw) == archive['sha256'] and len(raw) == archive['byte_length']
    assert headers['content-type'].split(';')[0] == 'application/gzip'
    assert headers['cache-control'] == 'no-store'
    assert headers['etag'].strip('"') == archive['sha256']
    assert headers['content-disposition'].startswith('attachment;') and '.tar.gz' in headers['content-disposition']
    uncompressed = gzip.decompress(raw)
    assert len(uncompressed) <= MAX_PACK
    members = {}
    with tarfile.open(fileobj=io.BytesIO(uncompressed), mode='r:') as tar:
        for item in tar.getmembers():
            path = PurePosixPath(item.name)
            assert item.isfile() and not path.is_absolute() and '..' not in path.parts
            assert item.name not in members and len(item.name) <= 200
            assert item.size <= MAX_PACK
            members[item.name] = tar.extractfile(item).read()
    assert sum(map(len, members.values())) <= MAX_PACK
    required = {'manifest.json', 'feedback.json', 'version.json', 'actions.json',
                'messages.json', 'events.json', 'process.json'}
    assert required.issubset(members)
    assert all(name in required or name.startswith('evidence/') for name in members)
    manifest = json.loads(members['manifest.json'])
    assert manifest == receipt['manifest']
    declared = {item['name']: item for item in manifest['files']}
    assert set(declared) == set(members) - {'manifest.json'}
    for name, item in declared.items():
        assert item['sha256'] == digest(members[name]) and item['byte_length'] == len(members[name])
        assert item['media_type']
    for name, content in members.items():
        for token in forbidden:
            assert token.encode() not in content, ('Synthetic secret/raw-only material leaked', name, token)
        if name.endswith('.json'):
            value = json.loads(content)
            for key in ('workspace_path', 'checkpoint', 'source_python', 'raw_tool', 'environment', 'env'):
                assert not values_for_key(value, key), ('Excluded raw field exported', name, key)
    documents = {name: json.loads(raw) for name, raw in members.items() if name.endswith('.json')}
    assert 'not_selected' in encoded(documents['process.json']).decode()
    for filename, key, limit in (('messages.json', 'messages', 100), ('events.json', 'events', 200)):
        document = documents[filename]
        assert document['session_id'] == sid
        ids = [item['id'] for item in document[key]]
        assert ids == sorted(set(ids)) and len(ids) <= limit
        assert len(members[filename]) <= 256 * 1024
    assert documents['actions.json']['session_id'] == sid
    assert all(item['session_id'] == sid for item in documents['actions.json']['records'])
    output.mkdir(parents=True, exist_ok=False)
    (output / 'bundle.tar.gz').write_bytes(raw)
    for name, content in members.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return {'receipt': receipt, 'headers': headers, 'archive_sha256': digest(raw),
            'uncompressed_file_bytes': sum(map(len, members.values())),
            'files': {name: {'sha256': digest(content), 'byte_length': len(content)} for name, content in members.items()},
            'documents': documents}, members


def capacity_case(http, args):
    """Reach the actual archive byte ceiling using saved normalized public images."""
    sid = http.post('/v1/sessions', {})['id']
    attempt = start_attempt(http, sid, None, 'Synthetic export capacity; replay public A without CAD')
    preview = publish(http, attempt, args.fixture, 'v1')
    references, images = [], []
    for index in range(4):
        _, material = supplement(http, attempt, preview, png(960, 720, seed=800 + index),
                                 f'公开确定性随机像素容量图 {index + 1}')
        descriptor = material['asset']
        assert 2_000_000 < descriptor['byte_length'] <= 2 * 1024 * 1024
        references.append({'kind': 'supplement', 'preview_id': preview['id'],
                           'supplement_id': material['id']})
        images.append(descriptor)
    for index in range(40):
        ordinary_message(http, sid, ('公开容量行 ' + str(index) + ' ') + '界' * 10_000)
    # A long credential-bearing row proves filtering occurs before UTF-8 truncation.
    long_note = ordinary_message(http, sid, '公开可截断前缀 ' + 'x' * 20_000 + ' api_key=' + SECRET)
    ended = finish(http, attempt, 'completed')
    assert ended['state'] == 'completed'
    event = http.get(f'/v1/sessions/{sid}/events')[-1]
    bounded_request = feedback_body(event['id'], preview['id'], expected='界' * 2730 + 'ab',
                                   actual='x' * 8192)
    assert len(bounded_request['expected'].encode()) == len(bounded_request['actual'].encode()) == 8192
    bounded = http.post(f'/v1/sessions/{sid}/feedback', bounded_request)
    bounded_pack, members = unpack(http, sid, bounded, args.output / 'capacity-bounded-feedback')
    summary = bounded['manifest']['content']['history']['messages']
    assert summary['omitted'] > 0 and summary['byte_length'] <= 256 * 1024
    assert summary['exported'] < 41
    assert len(members['messages.json']) > 200_000
    exported = bounded_pack['documents']['messages.json']['messages']
    assert next(row for row in exported if row['id'] == long_note['id'])['text'] == '[REDACTED]'
    uncompressed_lower_bound = sum(item['byte_length'] for item in images) + len(members['messages.json'])
    assert uncompressed_lower_bound > MAX_PACK
    request = {**bounded_request, 'submission_id': str(uuid4()), 'evidence': references}
    before, count = http.state(sid), feedback_count(args.data)
    rejected = http.post(f'/v1/sessions/{sid}/feedback', request, expected=(400, 422))
    assert '8 MiB' in rejected['error']['message']
    assert http.state(sid) == before and feedback_count(args.data) == count
    return {'session_id': sid, 'normalized_images': images,
            'uncompressed_selected_content_lower_bound': uncompressed_lower_bound,
            'limit': MAX_PACK, 'response': rejected, 'rejected_without_snapshot_or_session_mutation': True,
            'exact_8192_byte_fields_accepted': True, 'history': summary,
            'long_message_redacted_before_truncation': True,
            'bounded_feedback': bounded_pack['receipt']}


def check_ring(http, sid, other_sid, selected, comparison_before, other_preview, other_comparison,
               message, event_id, annotation_id):
    result = {}
    forms = [dict(kind='preview_opened', preview_id=selected),
             dict(kind='compared', before_preview_id=comparison_before, after_preview_id=selected),
             dict(kind='annotation_selected', annotation_id=annotation_id),
             dict(kind='message_sent', message_id=message),
             dict(kind='event_inspected', event_id=event_id)]
    for form in forms:
        body, receipt = action(http, sid, form)
        assert http.post(f'/v1/sessions/{sid}/feedback-actions', body, expected=200) == receipt
        result[form['kind']] = receipt
    conflict = {**body, 'action': {'kind': 'message_sent', 'message_id': message}}
    http.post(f'/v1/sessions/{sid}/feedback-actions', conflict, expected=409)
    before = http.get(f'/v1/sessions/{sid}/feedback-actions')
    bad = {'submission_id': str(uuid4()), 'action': {'kind': 'preview_opened', 'preview_id': other_preview}}
    http.post(f'/v1/sessions/{sid}/feedback-actions', bad, expected=422)
    http.post(f'/v1/sessions/{sid}/feedback-actions', {'submission_id': str(uuid4()),
              'action': {'kind': 'free_text', 'text': SECRET}}, expected=(400, 422))
    assert http.get(f'/v1/sessions/{sid}/feedback-actions') == before
    retained = []
    for index in range(205):
        owner, preview = (sid, selected) if index % 2 == 0 else (other_sid, other_preview)
        _, receipt = action(http, owner, {'kind': 'preview_opened', 'preview_id': preview})
        retained.append(receipt)
    a = http.get(f'/v1/sessions/{sid}/feedback-actions')
    b = http.get(f'/v1/sessions/{other_sid}/feedback-actions')
    for owner, page in ((sid, a), (other_sid, b)):
        assert page['limits'] == {'scope': 'api_data_store', 'max_records': 200, 'max_bytes': 65536}
        assert all(row['session_id'] == owner for row in page['records'])
        sequences = [row['sequence'] for row in page['records']]
        assert sequences == sorted(set(sequences))
        assert page['retained_bytes'] <= 65536 and page['retained_count'] <= 200
    combined = sorted(a['records'] + b['records'], key=lambda row: row['sequence'])
    assert len(combined) == 200 and combined == retained[-len(combined):]
    assert a['evicted_count'] + b['evicted_count'] > 0
    assert a['evicted_bytes'] + b['evicted_bytes'] > 0
    # Two UUID preview references make valid comparison records large enough to
    # hit the shared byte bound before the independent 200-record bound.
    large = []
    for index in range(205):
        owner, preview, before = ((sid, selected, comparison_before) if index % 2 == 0
                                  else (other_sid, other_preview, other_comparison))
        _, receipt = action(http, owner, {'kind': 'compared', 'before_preview_id': before,
                                         'after_preview_id': preview})
        large.append(receipt)
    byte_a = http.get(f'/v1/sessions/{sid}/feedback-actions')
    byte_b = http.get(f'/v1/sessions/{other_sid}/feedback-actions')
    byte_records = sorted(byte_a['records'] + byte_b['records'], key=lambda row: row['sequence'])
    assert 0 < len(byte_records) < 200 and byte_records == large[-len(byte_records):]
    retained_bytes = byte_a['retained_bytes'] + byte_b['retained_bytes']
    assert retained_bytes <= 65536
    assert retained_bytes + len(encoded(large[-len(byte_records) - 1])) > 65536
    return {'forms': result, 'count_A': a, 'count_B': b, 'global_retained_records': len(combined),
            'byte_A': byte_a, 'byte_B': byte_b, 'global_retained_bytes': retained_bytes,
            'count_capacity_exercised': True, 'byte_cap_enforced_on_observed_records': True,
            'byte_overflow_eviction_independently_exercised': True}


def verify(http, args, seed):
    live = seed['live_control']
    sid, other_sid = live['session_id'], live['other_session_id']
    aid, message = live['attempt_id'], live['message_receipt']
    candidate, base = live['candidate'], live['base_preview']
    prior = http.state(sid)
    assert http.get('/v1/attempts/' + aid)['state'] == 'completed'
    assert next(row for row in prior['messages'] if row['id'] == message['id']) == message
    assert http.get('/v1/previews/' + candidate['id']) == candidate
    assert prior['session']['current_preview_id'] == candidate['id']
    other = http.state(other_sid)
    old_previews = prior['previews'] + other['previews']
    old_assets = archive_hashes(http, old_previews)
    assert old_assets[candidate['id']] == {
        name: {'sha256': row['sha256'], 'byte_length': row['bytes']}
        for name, row in live['candidate_assets'].items()}
    event = next(row for row in prior['events'] if row['id'] == 19)
    assert event['attempt_id'] == aid and event['kind'] == 'attempt_finished'
    selected_attachment = message['attachments'][0]
    assert selected_attachment['preview_id'] == base['id'] != candidate['id']
    annotation_id = selected_attachment['source']['annotation']['id']
    other_preview = other['previews'][0]
    other_annotation = http.post(f"/v1/previews/{other_preview['id']}/annotations", {
        'reference': {'preview_id': other_preview['id'], 'kind': 'face',
                      'entity_id': next(row['entity_id'] for row in other_preview['geometry_refs']
                                        if row['kind'] == 'face')}, 'text': '另一个公开会话的标注'})
    other_message = ordinary_message(http, other_sid, '仅用于跨会话拒绝的公开消息', [{
        'id': other_annotation['id'], 'preview_id': other_preview['id'],
        'source': {'kind': 'annotation', 'annotation_id': other_annotation['id']}}])
    other_attempt = start_attempt(http, other_sid, other_preview['id'], 'Public foreign supplement fixture; no CAD')
    other_result = publish(http, other_attempt, args.fixture)
    other_image, other_material = supplement(http, other_attempt, other_result, png(seed=22), '另一个会话的真实已存补充图')
    finish(http, other_attempt, 'completed')
    ordinary_message(http, sid, '追加公开评审记录，绝不启动模型。 ' + SENSITIVE_TEXT)
    ring = check_ring(http, sid, other_sid, candidate['id'], base['id'],
                      other_preview['id'], other['previews'][1]['id'],
                      message['id'], event['id'], annotation_id)
    success_request = feedback_body(event['id'], candidate['id'], message_id=message['id'], evidence=[{
        'kind': 'message_attachment', 'message_id': message['id'], 'attachment_id': selected_attachment['id']}],
        expected='用户希望保留更大的开口。', actual='真实归档开口半径为 10 mm，构建成功但用户认为不合意。')
    endpoint = f'/v1/sessions/{sid}/feedback'
    success = http.post(endpoint, success_request)
    assert http.post(endpoint, success_request, expected=200) == success
    http.post(endpoint, {**success_request, 'actual': '不同内容不得复用 submission_id'}, expected=409)
    success_pack, success_members = unpack(http, sid, success, args.output / 'success-feedback')
    assert success['manifest']['selection']['origin_message_id'] == message['id']
    assert success['manifest']['selection']['attempt_id'] == aid
    assert success['manifest']['selection']['attempt_state'] == 'completed'
    assert success['manifest']['selection']['preview_role'] == 'result'
    assert success_pack['documents']['feedback.json']['expected'] == success_request['expected']
    assert success_pack['documents']['feedback.json']['actual'] == success_request['actual']
    assert success_pack['documents']['feedback.json']['description'] == '[REDACTED]'
    assert candidate['id'] in encoded(success_pack['documents']['version.json']).decode()
    assert candidate['source_commit_id'] in encoded(success_pack['documents']['version.json']).decode()
    assert success_pack['documents']['version.json']['parameters']['fan_opening_radius'] == 10
    frozen_attachment = success_pack['documents']['evidence/0001.json']
    assert frozen_attachment['message_id'] == message['id']
    assert frozen_attachment['id'] == selected_attachment['id']
    assert frozen_attachment['preview_id'] == base['id']
    assert frozen_attachment['binding']['source_commit_id'] == base['source_commit_id']
    assert frozen_attachment['binding']['manifest_sha256'] == base['snapshot']['manifest_sha256']
    assert frozen_attachment['source']['annotation']['reference'] == selected_attachment['source']['annotation']['reference']
    all_success_json = b'\n'.join(content for name, content in success_members.items() if name.endswith('.json'))
    assert base['id'].encode() in all_success_json and annotation_id.encode() in all_success_json
    assert other_sid.encode() not in all_success_json and other_preview['id'].encode() not in all_success_json
    assert http.get(f"/v1/sessions/{sid}/feedback/{success['id']}") == success

    # The fake-Agent fixture uses the existing HTTP protocol, never an invented CAD result.
    first = prior['previews'][0]
    technical = start_attempt(http, sid, first['id'], 'synthetic technical failure fixture')
    raw_checkpoint = {'synthetic_only': RAW_ONLY, 'api_key': SECRET, 'path': PRIVATE_PATH}
    http.post(f"/v1/attempts/{technical['id']}/checkpoint", {
        'input_revision': technical['input_revision'], 'checkpoint': raw_checkpoint}, expected=200)
    workspace = Path(technical['workspace_path']).resolve()
    assert workspace.is_relative_to(args.data)
    (workspace / 'synthetic-unselected-private.txt').write_text(FILE_ONLY)
    technical_preview = publish(http, technical, args.fixture)
    image_event, image_payload = supplement(http, technical, technical_preview, png(), '公开合成补充图')
    technical_progress = progress(http, technical, '明确的合成执行失败；不声称 CAD 故障。 ' + SENSITIVE_TEXT)
    technical_done = finish(http, technical, 'failed')
    assert technical_done['state'] == 'failed'
    technical_event = [row for row in http.get(f'/v1/sessions/{sid}/events')
                       if row['attempt_id'] == technical['id'] and row['kind'] == 'attempt_finished'][-1]
    # Supplement ID is the submission UUID stored in the event material descriptor.
    image_id = image_payload['id']
    technical_request = feedback_body(technical_event['id'], first['id'], evidence=[{
        'kind': 'supplement', 'preview_id': technical_preview['id'], 'supplement_id': image_id}],
        expected='合成技术失败：预期任务结束。 ' + SENSITIVE_TEXT,
        actual='fake-Agent HTTP 明确报 failed；本轮未运行 CAD。 ' + SENSITIVE_TEXT)
    technical_receipt = http.post(endpoint, technical_request)
    assert http.post(endpoint, technical_request, expected=200) == technical_receipt
    technical_pack, technical_members = unpack(http, sid, technical_receipt, args.output / 'technical-feedback')
    assert technical_receipt['manifest']['selection']['origin_message_id'] is None
    assert technical_receipt['manifest']['selection']['attempt_state'] == 'failed'
    assert technical_receipt['manifest']['selection']['preview_role'] == 'base'
    assert technical_pack['documents']['feedback.json']['expected'] == '[REDACTED]'
    assert technical_pack['documents']['feedback.json']['actual'] == '[REDACTED]'
    assert first['id'] in encoded(technical_pack['documents']['version.json']).decode()
    assert any(name.endswith('.png') for name in technical_members)
    normalized, _ = http.request('GET', image_payload['asset']['url'], raw=True)
    assert digest(normalized) == image_payload['asset']['sha256']
    assert technical_members['evidence/0001.png'] == normalized
    assert SECRET.encode() not in normalized and b'tEXt' not in normalized
    assert technical_preview['id'] in encoded(technical_pack['documents']).decode()
    assert 'failed' in encoded(technical_pack['documents']['events.json']).decode()

    negatives = []
    def reject(label, body, status=(400, 422), code=None):
        state = http.state(sid)
        count = feedback_count(args.data)
        rejected = http.post(endpoint, {**body, 'submission_id': str(uuid4())}, expected=status)
        if code:
            assert rejected['error']['code'] == code
        assert http.state(sid) == state
        assert feedback_count(args.data) == count
        negatives.append({'label': label, 'response': rejected})
    reject('foreign_event', {**success_request, 'event_id': other['events'][0]['id']}, 422)
    reject('foreign_preview', {**success_request, 'preview_id': other_preview['id']}, 422)
    reject('foreign_message', {**success_request, 'message_id': other_message['id']}, 422)
    reject('same_session_unrelated_preview', {**success_request, 'preview_id': first['id']}, 422)
    reject('foreign_message_attachment', {**success_request, 'evidence': [{
        'kind': 'message_attachment', 'message_id': other_message['id'],
        'attachment_id': other_annotation['id']}]}, 422)
    reject('foreign_existing_supplement', {**success_request, 'evidence': [{
        'kind': 'supplement', 'preview_id': other_result['id'], 'supplement_id': other_material['id']}]}, 422)
    reject('same_session_unrelated_message', {**technical_request, 'message_id': message['id']}, 422)
    reject('duplicate_evidence', {**success_request, 'evidence': success_request['evidence'] * 2})
    reject('too_many_evidence', {**success_request, 'evidence': success_request['evidence'] * 5})
    reject('expected_empty', {**success_request, 'expected': ''})
    reject('expected_8193_bytes', {**success_request, 'expected': 'x' * 8193})
    reject('expected_8193_utf8_bytes', {**success_request, 'expected': '界' * 2731})
    reject('actual_8193_bytes', {**success_request, 'actual': 'x' * 8193})
    reject('description_8193_bytes', {**success_request, 'description': 'x' * 8193})
    reject('unknown_caller_path', {**success_request, 'path': PRIVATE_PATH})
    reject('unknown_caller_evidence_url', {**success_request, 'evidence': [{
        **success_request['evidence'][0], 'url': 'https://invalid.example.test/private'}]})
    reject('request_over_64KiB', {**success_request, 'description': 'x' * 65536}, (413,))
    http.request('GET', f"/v1/sessions/{other_sid}/feedback/{success['id']}", expected=404)
    http.request('GET', f"/v1/sessions/{other_sid}/feedback/{success['id']}/bundle", expected=404)
    capacity = capacity_case(http, args)

    # Move current using an existing public producer's bytes, never rebuilding CAD.
    later_note = ordinary_message(http, sid, '反馈之后的独立公开记录，不能进入已冻结反馈。')
    later_attempt = start_attempt(http, sid, None, 'Import original public A after frozen feedback; no CAD')
    later_preview = publish(http, later_attempt, args.fixture, 'v1')
    finish(http, later_attempt, 'completed')
    assert http.get('/v1/sessions/' + sid)['current_preview_id'] == later_preview['id']
    frozen_again = []
    for receipt, previous in ((success, success_pack), (technical_receipt, technical_pack)):
        assert http.get(f"/v1/sessions/{sid}/feedback/{receipt['id']}") == receipt
        raw, _ = http.request('GET', receipt['archive']['download_url'], raw=True)
        assert digest(raw) == previous['archive_sha256']
        frozen_again.append({'id': receipt['id'], 'sha256': digest(raw)})
    assert http.post(endpoint, success_request, expected=200) == success
    assert http.post(endpoint, technical_request, expected=200) == technical_receipt
    assert archive_hashes(http, old_previews) == old_assets
    assert next(row for row in http.messages(sid) if row['id'] == message['id']) == message
    assert http.get('/v1/attempts/' + technical['id'])['checkpoint'] == raw_checkpoint
    assert SENSITIVE_TEXT in next(row for row in http.get(f'/v1/sessions/{sid}/events')
                                  if row['id'] == technical_progress['id'])['payload']['message']
    return {'original_success': {'source_report': str(args.seed_report), 'report_sha256': SEED_REPORT_SHA,
            'session_id': sid, 'message_id': message['id'], 'attempt_id': aid,
            'preview_id': candidate['id'], 'source_commit_id': candidate['source_commit_id'],
            'CAD_recomputed_this_run': False}, 'action_ring': ring,
            'success': success_pack, 'technical': technical_pack,
            'technical_fixture': {'label': 'synthetic fake-Agent HTTP failed outcome; no real CAD execution',
                'attempt': technical_done, 'selected_old_base': first['id'],
                'imported_public_result': technical_preview['id'], 'supplement_event': image_event},
            'negative_cases': negatives, 'capacity': capacity,
            'foreign_existing_evidence': {'message': other_message['id'], 'preview': other_preview['id'],
                                         'supplement_event': other_image},
            'later': {'message': later_note, 'preview': later_preview['id']},
            'frozen_after_later_version': frozen_again, 'old_archive_assets_unchanged': old_assets,
            'original_message_unchanged': True, 'redaction_did_not_mutate_checkpoint_or_progress': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--api-binary', type=Path, required=True)
    parser.add_argument('--source-data', type=Path, required=True, help='Stopped public synthetic client-event-reconnect store')
    parser.add_argument('--seed-report', type=Path, required=True, help='Pinned public seed report matching this test')
    parser.add_argument('--fixture', type=Path)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    for name in ('repo', 'api_binary', 'source_data', 'seed_report', 'data', 'output'):
        setattr(args, name, getattr(args, name).resolve())
    args.fixture = (args.fixture or args.repo / 'artifacts/cad-sample').resolve()
    assert args.data.parent == Path('/tmp') and not args.data.exists()
    assert not args.output.exists()
    seed_raw = args.seed_report.read_bytes()
    assert digest(seed_raw) == SEED_REPORT_SHA
    seed = json.loads(seed_raw)
    assert seed['status'] == 'passed' and seed['cleanup']['api_exit_code'] == 0
    assert not Path('/proc/' + str(seed['api_pid'])).exists(), 'Original API PID still exists; do not copy a live store'
    assert schema_version(args.source_data, stopped=True) == 8
    source_before = tree_hashes(args.source_data)
    args.output.mkdir(parents=True, mode=0o700)
    shutil.copytree(args.source_data, args.data)
    assert tree_hashes(args.data) == source_before
    write(args.output / 'source-tree-before.json', source_before)
    report = {'schema': 'feedback-snapshot-http/v1', 'status': 'running',
              'script_sha256': digest(Path(__file__).read_bytes()), 'api_sha256': digest(args.api_binary.read_bytes()),
              'source_data': str(args.source_data), 'copied_data': str(args.data), 'source_schema_before': 8,
              'scope': 'New feedback HTTP on copied public genuine CAD evidence; synthetic fake-Agent failure',
              'new_CAD_runs': 0, 'new_Agent_containers': 0, 'external_model_calls': 0,
              'excluded': ['browser capture/UI', 'actual CAD failure injection', 'new CAD', 'real credentials', 'slicing']}
    http = HTTP(args)
    failure = None
    try:
        http.start('feedback')
        assert schema_version(args.data) == 9
        report['copied_schema_after'] = 9
        report['verification'] = verify(http, args, seed)
        http.stop()
        http.start('feedback-restart')
        for label in ('success', 'technical'):
            frozen = report['verification'][label]
            receipt = frozen['receipt']
            sid = receipt['session_id']
            assert http.get(f"/v1/sessions/{sid}/feedback/{receipt['id']}") == receipt
            raw, _ = http.request('GET', receipt['archive']['download_url'], raw=True)
            assert digest(raw) == frozen['archive_sha256']
        report['restart_readback_unchanged'] = True
        report['status'] = 'passed'
    except BaseException:
        failure = traceback.format_exc()
        report.update(status='failed', traceback=failure)
    finally:
        errors = []
        try:
            http.stop()
        except BaseException:
            errors.append(traceback.format_exc())
        try:
            assert schema_version(args.source_data, stopped=True) == 8
            assert tree_hashes(args.source_data) == source_before
            report['original_synthetic_store_bytes_unchanged'] = True
        except BaseException:
            errors.append(traceback.format_exc())
        report['cleanup'] = {'starts': http.starts, 'exits': http.exits, 'errors': errors,
                             'API_processes_absent': all(not Path('/proc/' + str(x['pid'])).exists() for x in http.starts),
                             'no_Docker_command_or_CAD_process_invoked': True}
        if errors or not report['cleanup']['API_processes_absent']:
            report['status'] = 'failed'
        write(args.output / 'http.json', http.requests)
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json')}), flush=True)
    if failure:
        print(failure)
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())

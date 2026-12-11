#!/usr/bin/env python3
"""Frozen-at-click feedback captures through the real Rust HTTP API.

Copy only the explicitly supplied stopped, public synthetic snapshot fixture. Reuse its genuine
CAD/message provenance and legacy feedback archives; do not run CAD again.
The archive-free failure is explicitly fake-Agent HTTP, with no fabricated
message-to-attempt association. All API process environments are allowlisted.
"""
import argparse
import gzip
import io
import json
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import tarfile
import traceback
from uuid import uuid4

from feedback_snapshot_http import (
    HTTP, SENSITIVE, action, digest, encoded, finish, ordinary_message, png,
    progress, publish, start_attempt, supplement, tree_hashes, write,
)


ROOT = Path(__file__).resolve().parents[1]
SEED_SHA = '9f4e34bcd52be739cd57695e61c55de88bbd80b00e4952e736552ce086f3b204'
LATE_MESSAGE = 'CAPTURE_AFTER_MESSAGE_258370：捕获之后补充，不能进入旧快照。'
LATE_PROGRESS = 'CAPTURE_AFTER_EVENT_258370：捕获之后的独立导入进度。'


class CaptureHTTP(HTTP):
    def request(self, method, path, body=None, expected=200, raw=False):
        result = super().request(method, path, body, expected, raw)
        parts = path.split('/')
        if len(parts) > 4 and parts[4] == 'feedback-captures':
            assert self.requests[-1]['headers'].get('cache-control') == 'no-store'
            assert self.requests[-1]['headers'].get('x-content-type-options') == 'nosniff'
        return result


def schema(root, *, stopped=False):
    suffix = '?mode=ro'
    if stopped:
        wal = root / 'state.sqlite3-wal'
        assert not wal.exists() or wal.stat().st_size == 0
        suffix += '&immutable=1'
    with sqlite3.connect((root / 'state.sqlite3').as_uri() + suffix, uri=True) as db:
        return db.execute('PRAGMA user_version').fetchone()[0]


def saved_counts(root):
    with sqlite3.connect((root / 'state.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
        return {table: db.execute('SELECT COUNT(*) FROM ' + table).fetchone()[0]
                for table in ('feedback_snapshots', 'feedback_captures')}


def capture_path(sid, capture_id=None):
    return f'/v1/sessions/{sid}/feedback-captures' + (('/' + capture_id) if capture_id else '')


def capture_body(event, attempt, preview=None, message=None):
    body = {'submission_id': str(uuid4()), 'event_id': event, 'attempt_id': attempt, 'preview_id': preview}
    if message is not None:
        body['message_id'] = message
    return body


def export_body(evidence=None, *, submission=None):
    return {'submission_id': submission or str(uuid4()), 'expected': '希望保留捕获当时的操作和版本。',
            'actual': '稍后填写时已经有新消息、新操作和新版模型。',
            'description': '明确的公开合成迟填测试；不收集浏览器操作或环境。',
            'evidence': evidence or []}


def capture(http, sid, body):
    before = http.state(sid)
    actions = http.get(f'/v1/sessions/{sid}/feedback-actions')
    receipt = http.post(capture_path(sid), body)
    assert http.post(capture_path(sid), body, expected=200) == receipt
    assert http.get(capture_path(sid, receipt['id'])) == receipt
    assert receipt['session_id'] == sid and len(receipt['manifest_sha256']) == 64
    manifest = receipt['manifest']
    selection = manifest['selection']
    assert selection['event_id'] == body['event_id'] and selection['attempt_id'] == body['attempt_id']
    assert selection['preview_id'] == body['preview_id']
    assert manifest['cutoff']['events_through'] == max((row['id'] for row in before['events']), default=0)
    assert manifest['cutoff']['messages_through'] == max((row['id'] for row in before['messages']), default=0)
    assert http.state(sid) == before
    descriptors = {entry['name']: entry for entry in manifest['files']}
    assert {'actions.json', 'version.json', 'process.json', 'messages.json', 'events.json'} == set(descriptors)
    assert sum(entry['byte_length'] for entry in descriptors.values()) + len(encoded(manifest)) <= 1024 * 1024
    return {'request': body, 'receipt': receipt, 'before': before, 'actions': actions}


def read_package(http, sid, receipt, output):
    archive = receipt['archive']
    raw, headers = http.request('GET', archive['download_url'], raw=True)
    assert archive['media_type'] == headers['content-type'].split(';')[0] == 'application/gzip'
    assert len(raw) == archive['byte_length'] and digest(raw) == archive['sha256']
    assert headers['cache-control'] == 'no-store' and headers['x-content-type-options'] == 'nosniff'
    assert headers['etag'].strip('"') == archive['sha256']
    assert headers['content-disposition'] == 'attachment; filename="feedback.tar.gz"'
    uncompressed = gzip.decompress(raw)
    assert len(uncompressed) <= 8 * 1024 * 1024
    contents = {}
    with tarfile.open(fileobj=io.BytesIO(uncompressed), mode='r:') as archive_file:
        for member in archive_file.getmembers():
            path = PurePosixPath(member.name)
            assert member.isfile() and not path.is_absolute() and '..' not in path.parts
            assert member.name not in contents
            assert member.name in {'manifest.json', 'feedback.json', 'version.json', 'actions.json',
                                   'process.json', 'messages.json', 'events.json'} or member.name.startswith('evidence/')
            contents[member.name] = archive_file.extractfile(member).read()
    manifest = json.loads(contents['manifest.json'])
    assert manifest == receipt['manifest']
    declared = {item['name']: item for item in manifest['files']}
    assert set(declared) == set(contents) - {'manifest.json'}
    for name, record in declared.items():
        assert record['sha256'] == digest(contents[name]) and record['byte_length'] == len(contents[name])
    for content in contents.values():
        assert all(token.encode() not in content for token in SENSITIVE)
    documents = {name: json.loads(content) for name, content in contents.items() if name.endswith('.json')}
    output.mkdir(parents=True, exist_ok=False)
    (output / 'bundle.tar.gz').write_bytes(raw)
    for name, content in contents.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return {'receipt': receipt, 'headers': headers, 'sha256': digest(raw),
            'documents': documents, 'files': declared}, contents


def check_frozen(captured, package, contents):
    before = captured['before']
    receipt = captured['receipt']
    manifest = receipt['manifest']
    exported = package['receipt']['manifest']
    binding = exported['capture']
    assert binding['id'] == receipt['id'] and binding['manifest_sha256'] == receipt['manifest_sha256']
    assert exported['selection'] == manifest['selection']
    assert exported['cutoff'] == manifest['cutoff']
    for item in manifest['files']:
        assert item['name'] in contents
        assert item['sha256'] == digest(contents[item['name']])
        assert item['byte_length'] == len(contents[item['name']])
    assert package['documents']['actions.json'] == captured['actions']
    messages = package['documents']['messages.json']
    events = package['documents']['events.json']
    assert messages['session_id'] == events['session_id'] == receipt['session_id']
    for key, document, filename in (('messages', messages, 'messages.json'), ('events', events, 'events.json')):
        projected = document[key]
        ids = [row['id'] for row in projected]
        originals = {row['id']: row for row in before[key]}
        summary = manifest['content']['history'][key]
        assert ids == sorted(set(ids)) and set(ids).issubset(originals)
        assert summary['total'] == len(originals)
        assert summary['exported'] == len(ids) and summary['omitted'] == len(originals) - len(ids)
        assert len(ids) <= summary['row_limit']
        assert len(contents[filename]) == summary['byte_length'] <= summary['byte_limit']
        assert summary['first_exported'] == (ids[0] if ids else None)
        assert summary['last_exported'] == (ids[-1] if ids else None)
    assert manifest['selection']['event_id'] in [row['id'] for row in events['events']]
    origin = manifest['selection']['origin_message_id']
    if origin is not None:
        assert origin in [row['id'] for row in messages['messages']]
    original_events = {row['id']: row for row in before['events']}
    for projected in events['events']:
        original = original_events[projected['id']]
        for key in ('id', 'attempt_id', 'preview_id', 'kind'):
            assert original[key] == projected[key]
    assert all(row['id'] <= manifest['cutoff']['messages_through'] for row in messages['messages'])
    assert all(row['id'] <= manifest['cutoff']['events_through'] for row in events['events'])
    # A marker is late only relative to this capture. A later capture may
    # legitimately contain it among its own already-existing history.
    captured_history = encoded({'messages': before['messages'], 'events': before['events']})
    for marker in (LATE_MESSAGE, LATE_PROGRESS):
        if marker.encode() not in captured_history:
            assert all(marker.encode() not in content for content in contents.values())


def legacy_readback(http, seed):
    result = []
    for label in ('success', 'technical'):
        old = seed['verification'][label]
        receipt = old['receipt']
        current = http.get(f"/v1/sessions/{receipt['session_id']}/feedback/{receipt['id']}")
        assert current == receipt
        raw, _ = http.request('GET', current['archive']['download_url'], raw=True)
        assert digest(raw) == old['archive_sha256']
        result.append({'id': receipt['id'], 'sha256': digest(raw), 'byte_length': len(raw)})
    return result


def annotation(http, preview, label):
    face = next(row['entity_id'] for row in preview['geometry_refs'] if row['kind'] == 'face')
    return http.post(f"/v1/previews/{preview['id']}/annotations", {
        'reference': {'preview_id': preview['id'], 'kind': 'face', 'entity_id': face}, 'text': label})


def attached_message(http, sid, preview, saved_annotation, text):
    return ordinary_message(http, sid, text, [{'id': saved_annotation['id'], 'preview_id': preview['id'],
        'source': {'kind': 'annotation', 'annotation_id': saved_annotation['id']}}])


def verify(http, args, seed):
    previous = seed['verification']
    success = previous['success']['receipt']['manifest']['selection']
    sid, aid, mid, pid = (previous['original_success']['session_id'], success['attempt_id'],
                          success['origin_message_id'], success['preview_id'])
    foreign_evidence = previous['foreign_existing_evidence']
    foreign_preview = http.get('/v1/previews/' + foreign_evidence['preview'])
    other_sid = foreign_preview['session_id']
    original = next(row for row in http.messages(sid) if row['id'] == mid)
    assert original['source_dispatch']['attempt_id'] == aid
    assert http.get('/v1/attempts/' + aid)['state'] == 'completed'
    assert http.get('/v1/sessions/' + sid)['current_preview_id'] != pid
    old_attachment = original['attachments'][0]
    old_base = http.get('/v1/previews/' + old_attachment['preview_id'])
    old_supplement_event = previous['technical_fixture']['supplement_event']
    old_material = old_supplement_event['payload']['material']
    old_evidence = [{'kind': 'message_attachment', 'message_id': mid,
                     'attachment_id': old_attachment['id']},
                    {'kind': 'supplement', 'preview_id': old_supplement_event['preview_id'],
                     'supplement_id': old_material['id']}]
    legacy_before = legacy_readback(http, seed)
    action(http, sid, {'kind': 'preview_opened', 'preview_id': pid})
    action(http, sid, {'kind': 'message_sent', 'message_id': mid})
    bound = capture(http, sid, capture_body(success['event_id'], aid, pid, mid))
    assert bound['receipt']['manifest']['selection']['origin_message_id'] == mid
    assert bound['receipt']['manifest']['selection']['preview_role'] == 'result'
    assert bound['receipt']['manifest']['selection']['attempt_state'] == 'completed'

    negatives = []
    def rejected(label, path, body=None, status=422, code=None):
        counts = saved_counts(args.data)
        before = http.state(sid)
        response = http.request('GET' if body is None else 'POST', path, body, expected=status)
        if code:
            assert response['error']['code'] == code
        assert saved_counts(args.data) == counts
        assert http.state(sid) == before
        negatives.append({'label': label, 'response': response})
    wrong = {**bound['request'], 'preview_id': old_base['id']}
    rejected('capture_submission_conflict', capture_path(sid), wrong, 409, 'feedback_capture_conflict')
    wrong = {**bound['request'], 'submission_id': str(uuid4()),
             'attempt_id': previous['technical_fixture']['attempt']['id']}
    rejected('same_session_event_attempt_mismatch', capture_path(sid), wrong, 422, 'invalid_reference')
    wrong = {**bound['request'], 'submission_id': str(uuid4()), 'preview_id': foreign_preview['id']}
    rejected('foreign_preview_capture', capture_path(sid), wrong, 422, 'invalid_reference')
    rejected('foreign_capture_read', capture_path(other_sid, bound['receipt']['id']), status=404)
    rejected('capture_request_over_2KiB', capture_path(sid), {
        **bound['request'], 'submission_id': str(uuid4()), 'unexpected': 'x' * 2048}, 413)

    # Real, typed reports from B evict A's entire prior ring without touching A's capture.
    for _ in range(205):
        action(http, other_sid, {'kind': 'message_sent', 'message_id': foreign_evidence['message']})
    live_a = http.get(f'/v1/sessions/{sid}/feedback-actions')
    live_b = http.get(f'/v1/sessions/{other_sid}/feedback-actions')
    assert live_a['records'] == [] and len(live_b['records']) == 200
    assert live_a['evicted_count'] >= len(bound['actions']['records'])
    assert http.get(capture_path(sid, bound['receipt']['id'])) == bound['receipt']

    # Late evidence deliberately includes a new message attached to the OLD base.
    # Its same-session/version membership is valid; only capture time excludes it.
    late_annotation = annotation(http, old_base, '捕获之后才保存的公开标注')
    late_message = attached_message(http, sid, old_base, late_annotation, LATE_MESSAGE)
    later = start_attempt(http, sid, None, 'Replay original public A after capture; no CAD')
    later_preview = publish(http, later, args.fixture, 'v1')
    # The preview exists at this second click; only the later supplement is new.
    published_event = next(row for row in http.get(f'/v1/sessions/{sid}/events')
                           if row['attempt_id'] == later['id'] and row['kind'] == 'preview')
    before_supplement = capture(http, sid, capture_body(published_event['id'], later['id'], later_preview['id']))
    assert before_supplement['receipt']['manifest']['selection']['attempt_state'] == 'running'
    late_image, late_material = supplement(http, later, later_preview, png(seed=91), '捕获后的公开规范化 PNG')
    late_progress = progress(http, later, LATE_PROGRESS)
    finish(http, later, 'completed')
    action(http, sid, {'kind': 'preview_opened', 'preview_id': later_preview['id']})
    assert http.get('/v1/sessions/' + sid)['current_preview_id'] == later_preview['id'] != pid
    assert late_message['id'] > bound['receipt']['manifest']['cutoff']['messages_through']
    assert late_image['id'] > bound['receipt']['manifest']['cutoff']['events_through']
    export_path = capture_path(sid, bound['receipt']['id']) + '/export'
    rejected('late_attachment_on_old_preview', export_path, export_body([{
        'kind': 'message_attachment', 'message_id': late_message['id'], 'attachment_id': late_annotation['id']}]),
        422, 'invalid_reference')
    rejected('late_existing_supplement', export_path, export_body([{
        'kind': 'supplement', 'preview_id': later_preview['id'], 'supplement_id': late_material['id']}]),
        422, 'invalid_reference')
    rejected('late_supplement_on_preview_already_present_at_capture',
             capture_path(sid, before_supplement['receipt']['id']) + '/export', export_body([{
                 'kind': 'supplement', 'preview_id': later_preview['id'], 'supplement_id': late_material['id']}]),
             422, 'invalid_reference')
    assert late_image['id'] > before_supplement['receipt']['manifest']['cutoff']['events_through']
    assert http.get(capture_path(sid, before_supplement['receipt']['id'])) == before_supplement['receipt']
    foreign_message = next(row for row in http.messages(other_sid) if row['id'] == foreign_evidence['message'])
    rejected('foreign_existing_attachment', export_path, export_body([{
        'kind': 'message_attachment', 'message_id': foreign_message['id'],
        'attachment_id': foreign_message['attachments'][0]['id']}]), 422, 'invalid_reference')
    rejected('foreign_capture_export', capture_path(other_sid, bound['receipt']['id']) + '/export', export_body(), 404)
    submitted = export_body(old_evidence)
    receipt = http.post(export_path, submitted)
    assert http.post(export_path, submitted, expected=200) == receipt
    frozen, contents = read_package(http, sid, receipt, args.output / 'bound-export')
    check_frozen(bound, frozen, contents)
    assert frozen['documents']['version.json']['preview_id'] == pid
    evidence = frozen['documents']['evidence/0001.json']
    assert evidence['message_id'] == mid and evidence['preview_id'] == old_base['id']
    assert evidence['binding']['source_commit_id'] == old_base['source_commit_id']
    assert frozen['documents']['evidence/0002.json']['supplement_id'] == old_material['id']
    assert digest(contents['evidence/0002.png']) == old_material['asset']['sha256']
    rejected('export_submission_conflict', export_path, {**submitted, 'actual': '不同迟填内容'}, 409, 'feedback_conflict')
    # Legacy and capture exports share the same session/submission namespace.
    rejected('legacy_submission_namespace_conflict', f'/v1/sessions/{sid}/feedback', {
        **submitted, 'event_id': success['event_id'], 'preview_id': pid, 'message_id': mid}, 409, 'feedback_conflict')
    second_bound = capture(http, sid, {**bound['request'], 'submission_id': str(uuid4())})
    rejected('different_capture_submission_conflict', capture_path(sid, second_bound['receipt']['id']) + '/export',
             submitted, 409, 'feedback_conflict')

    # No supervisor: ordinary message is real saved history, not an invented origin.
    empty_sid = http.post('/v1/sessions', {})['id']
    loose = ordinary_message(http, empty_sid, '请制作一个公开样件；以下失败由测试 HTTP Agent 合成。')
    failed = start_attempt(http, empty_sid, None, 'synthetic first failure before any archive')
    progress(http, failed, '合成技术失败；未启动 Agent、模型或 CAD。')
    finish(http, failed, 'failed')
    failure_event = http.get(f'/v1/sessions/{empty_sid}/events')[-1]
    assert http.get(f'/v1/sessions/{empty_sid}/previews') == []
    unbound_request = capture_body(failure_event['id'], failed['id'])
    rejected('unrelated_plain_message_not_origin', capture_path(empty_sid), {
        **unbound_request, 'submission_id': str(uuid4()), 'message_id': loose['id']}, 422, 'invalid_reference')
    empty = capture(http, empty_sid, unbound_request)
    empty_selection = empty['receipt']['manifest']['selection']
    assert empty_selection['preview_id'] is None and empty_selection['preview_role'] is None
    assert empty_selection['preview_status'] == 'not_archived'
    assert empty_selection['origin_message_id'] is None and empty_selection['origin_message_status'] == 'not_available'
    assert empty_selection['attempt_state'] == 'failed'
    subsequent = start_attempt(http, empty_sid, None, 'Replay public A only after the null-version capture; no CAD')
    first_preview = publish(http, subsequent, args.fixture, 'v1')
    finish(http, subsequent, 'completed')
    ordinary_message(http, empty_sid, LATE_MESSAGE)
    assert http.get(f'/v1/sessions/{empty_sid}')['current_preview_id'] == first_preview['id']
    assert http.get(capture_path(empty_sid, empty['receipt']['id'])) == empty['receipt']
    empty_payload = export_body()
    empty_payload['expected'] = '首次失败发生时应保留无模型状态。'
    empty_payload['actual'] = '测试通过 HTTP 明确记录 failed，当时没有任何归档。'
    empty_receipt = http.post(capture_path(empty_sid, empty['receipt']['id']) + '/export', empty_payload)
    empty_export, empty_contents = read_package(http, empty_sid, empty_receipt, args.output / 'archive-free-export')
    check_frozen(empty, empty_export, empty_contents)
    assert empty_export['documents']['version.json'] is None
    assert empty_export['receipt']['manifest']['selection'] == empty_selection
    assert first_preview['id'].encode() not in b'\n'.join(empty_contents.values())
    assert empty_export['documents']['messages.json']['messages'][0]['id'] == loose['id']
    assert empty_export['documents']['messages.json']['messages'][0]['text'] == loose['text']
    assert legacy_readback(http, seed) == legacy_before
    for item in (bound, empty):
        assert http.get(capture_path(item['receipt']['session_id'], item['receipt']['id'])) == item['receipt']
    return {'bound_capture': bound, 'bound_export': frozen,
            'existing_preview_before_late_supplement': before_supplement,
            'archive_free_capture': empty, 'archive_free_export': empty_export,
            'archive_free_fixture': {'ordinary_message_is_only_independent_history': True,
                'no_fabricated_origin': True, 'attempt': failed,
                'later_public_preview': first_preview['id'], 'new_CAD_runs': 0},
            'late': {'message': late_message, 'supplement_event': late_image,
                     'progress_event': late_progress, 'preview_id': later_preview['id']},
            'ring_eviction': {'A_after_eviction': live_a, 'B_after_eviction': live_b,
                              'all_pre_capture_A_actions_evicted_live': True, 'captured_actions_retained': True},
            'legacy_readback': legacy_before, 'negative_cases': negatives,
            'source_of_genuine_CAD': previous['original_success'],
            'new_CAD_or_Agent_runs': 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--api-binary', type=Path, required=True)
    parser.add_argument('--source-data', type=Path, required=True, help='Stopped public synthetic feedback-snapshot store')
    parser.add_argument('--seed-report', type=Path, required=True, help='Pinned public seed report matching this test')
    parser.add_argument('--fixture', type=Path)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--expected-schema', type=int, default=10)
    args = parser.parse_args()
    for name in ('repo', 'api_binary', 'source_data', 'seed_report', 'data', 'output'):
        setattr(args, name, getattr(args, name).resolve())
    args.fixture = (args.fixture or args.repo / 'artifacts/cad-sample').resolve()
    assert args.data.parent == Path('/tmp') and not args.data.exists() and not args.output.exists()
    seed_raw = args.seed_report.read_bytes()
    assert digest(seed_raw) == SEED_SHA
    seed = json.loads(seed_raw)
    assert seed['status'] == 'passed' and seed['cleanup']['API_processes_absent']
    assert all(not Path('/proc/' + str(row['pid'])).exists() for row in seed['cleanup']['starts'])
    assert schema(args.source_data, stopped=True) == 9
    before = tree_hashes(args.source_data)
    args.output.mkdir(parents=True, mode=0o700)
    shutil.copytree(args.source_data, args.data)
    assert tree_hashes(args.data) == before
    write(args.output / 'source-tree-before.json', before)
    report = {'schema': 'feedback-capture-http/v1', 'status': 'running',
              'script_sha256': digest(Path(__file__).read_bytes()), 'api_sha256': digest(args.api_binary.read_bytes()),
              'source_data': str(args.source_data), 'copied_data': str(args.data), 'source_schema': 9,
              'seed_report_sha256': SEED_SHA, 'new_CAD_runs': 0, 'new_Agent_runs': 0,
              'scope': 'Frozen capture then delayed real HTTP export; copied public previous CAD, manual archive-free fake-Agent failure',
              'excluded': ['browser gesture collection', 'real initial-project Agent dispatch', 'CAD execution',
                           'models', 'credentials', 'slicing', 'old feedback capacity matrix']}
    http = CaptureHTTP(args)
    failure = None
    try:
        http.start('capture')
        assert schema(args.data) == args.expected_schema
        report['copied_schema'] = args.expected_schema
        report['verification'] = verify(http, args, seed)
        http.stop()
        http.start('capture-restart')
        for cap_key, export_key in (('bound_capture', 'bound_export'), ('archive_free_capture', 'archive_free_export')):
            item = report['verification'][cap_key]['receipt']
            assert http.get(capture_path(item['session_id'], item['id'])) == item
            exported = report['verification'][export_key]
            receipt = exported['receipt']
            assert http.get(f"/v1/sessions/{item['session_id']}/feedback/{receipt['id']}") == receipt
            raw, _ = http.request('GET', receipt['archive']['download_url'], raw=True)
            assert digest(raw) == exported['sha256']
        assert legacy_readback(http, seed) == report['verification']['legacy_readback']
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
            assert schema(args.source_data, stopped=True) == 9
            assert tree_hashes(args.source_data) == before
            report['original_synthetic_store_bytes_unchanged'] = True
        except BaseException:
            errors.append(traceback.format_exc())
        report['cleanup'] = {'starts': http.starts, 'exits': http.exits, 'errors': errors,
            'API_processes_absent': all(not Path('/proc/' + str(row['pid'])).exists() for row in http.starts),
            'no_Docker_CAD_browser_model_or_slicer_invocation': True}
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

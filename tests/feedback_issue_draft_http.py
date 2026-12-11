#!/usr/bin/env python3
"""Read-only Issue Markdown projection from owned, frozen synthetic feedback.

The completed case imports an existing public producer snapshot over HTTP; it
does not run CAD or an Agent. The failed case is explicit synthetic HTTP. Plain
private canaries are first proved present in the frozen package, then excluded
from drafts. Credential-shaped synthetic canaries exercise upstream filtering
only. No network service, credentials, model, browser or slicer is used.
"""
import argparse
import base64
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import traceback
from uuid import uuid4

from feedback_capture_http import (
    CaptureHTTP, annotation, attached_message, capture, capture_body,
    capture_path, check_frozen,
)
from feedback_materials_http import read_package, uploaded_image
from feedback_snapshot_http import (
    SECRET, action, digest, encoded, finish, ordinary_message, png, progress,
    start_attempt, write,
)


ROOT = Path(__file__).resolve().parents[1]
FIXTURE_SHA = '9a849c68040b42a14e5bee94747c3da12aa728290f3903f5f58a5e3a342793f2'
PRIVATE = {
    'dialogue': 'SYNTHETIC_PRIVATE_DIALOGUE_927146',
    'annotation': 'SYNTHETIC_PRIVATE_ANNOTATION_927146',
    'image_alt': 'SYNTHETIC_PRIVATE_IMAGE_ALT_927146',
    'progress': 'SYNTHETIC_PRIVATE_PROGRESS_927146',
}
USER = {key: 'USER_SELECTED_' + key.upper() + '_927146'
        for key in ('expected', 'actual', 'description', 'body')}
LATE = 'SYNTHETIC_POST_EXPORT_DIALOGUE_927146'
MARKUP = '<img src="https://example.invalid/synthetic-image.png">'


def saved_state(data):
    """Only this fresh synthetic store; close every read connection explicitly."""
    with closing(sqlite3.connect((data / 'state.sqlite3').as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        names = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'feedback_%' ORDER BY name")]
        result = {'schema': db.execute('PRAGMA user_version').fetchone()[0], 'tables': {}}
        for name in names:
            assert re.fullmatch(r'feedback_[a-z_]+', name)
            rows = list(db.execute('SELECT * FROM "' + name + '"'))
            projected = [[{'blob_sha256': digest(value), 'byte_length': len(value)}
                          if isinstance(value, bytes) else value for value in row] for row in rows]
            hashes = sorted(digest(encoded(row)) for row in projected)
            result['tables'][name] = {'rows': len(rows), 'row_hashes': hashes,
                                      'sha256': digest(encoded(hashes))}
        sequence = list(db.execute(
            "SELECT name,seq FROM sqlite_sequence WHERE name LIKE 'feedback_%' ORDER BY name"))
        result['feedback_sequences'] = sequence
        db.rollback()
    return result


def draft_path(sid, receipt):
    return f"/v1/sessions/{sid}/feedback/{receipt['id']}/issue-draft"


def source_metadata(contents):
    """Actual frozen values, not generic schema names or invented private paths."""
    categories = {key: set() for key in ('digests', 'member_names', 'attachment_urls',
                                        'model_identities', 'source_paths')}
    categories['member_names'].update(contents)

    def walk(value, path):
        if isinstance(value, dict):
            for key, child in value.items():
                walk(child, path + [key])
        elif isinstance(value, list):
            for child in value:
                walk(child, path)
        elif isinstance(value, str):
            categories['digests'].update(re.findall(r'(?<![0-9a-fA-F])(?:[0-9a-fA-F]{64}|[0-9a-fA-F]{40})(?![0-9a-fA-F])', value))
            key = path[-1] if path else ''
            if key in ('url', 'download_url', 'asset_url', 'image_url') and value:
                categories['attachment_urls'].add(value)
            if (key in ('model_uid', 'part_id', 'entity_id') or
                    (key == 'preview_id' and 'cad_identity' in path)) and value:
                categories['model_identities'].add(value)
            if key in ('path', 'source_path', 'file_path', 'source_file', 'source_filename') and value:
                categories['source_paths'].add(value)
            if key in ('image_file', 'file_name', 'filename') and value:
                categories['member_names'].add(value)

    for name, content in contents.items():
        if name.endswith('.json'):
            walk(json.loads(content), [])
    assert categories['digests'] and categories['member_names'] and categories['model_identities']
    return {key: sorted(values) for key, values in categories.items()}


def code_lines(markdown):
    """Track CommonMark fences; selected text must never escape to prose."""
    fence, width, result = None, 0, []
    for line in markdown.splitlines():
        marker = re.fullmatch(r' {0,3}(`{3,}|~{3,})(.*)', line)
        if fence is None:
            if marker:
                run, tail = marker.groups()
                assert run[0] != '`' or '`' not in tail
                fence, width = run[0], len(run)
                result.append((line, False))
            else:
                result.append((line, False))
        elif marker and marker.group(1)[0] == fence and len(marker.group(1)) >= width and not marker.group(2).strip():
            result.append((line, False))
            fence, width = None, 0
        else:
            result.append((line, True))
    assert fence is None, 'Issue Markdown has an unterminated fence'
    return result


def draft(http, sid, receipt, selection, output, label, forbidden, *, download=False, selected_texts=None):
    request = {'include_text': selection} if selection else {}
    if download:
        request['download'] = True
    before = saved_state(http.args.data)
    raw, headers = http.request('POST', draft_path(sid, receipt), request, raw=True)
    assert headers['content-type'].replace(' ', '').lower() == 'text/markdown;charset=utf-8'
    assert headers['cache-control'] == 'no-store' and headers['x-content-type-options'] == 'nosniff'
    assert headers['content-disposition'] == ('attachment' if download else 'inline') + '; filename="issue-draft.md"'
    assert saved_state(http.args.data) == before, 'Read-only draft wrote feedback state'
    text = raw.decode('utf-8')
    for value in forbidden:
        assert value not in text, ('Private content leaked into draft', label, value)
    lines = code_lines(text)
    for key, marker in USER.items():
        if key in selection:
            assert marker in text, ('Selected user text missing', label, key)
            if selected_texts is not None:
                assert selected_texts[key] in text, ('Selected frozen user text changed', label, key)
            assert all(in_code for line, in_code in lines if marker in line)
        else:
            assert marker not in text, ('Unselected user text leaked', label, key)
    if 'description' in selection:
        assert MARKUP in text
        assert all(in_code for line, in_code in lines if MARKUP in line)
    output.mkdir(parents=True, exist_ok=True)
    (output / (label + '.md')).write_bytes(raw)
    return {'label': label, 'request': request, 'sha256': digest(raw), 'byte_length': len(raw),
            'headers': headers, 'private_canaries_absent': True, 'selected_text_inert_fenced': True}, raw


def completed(http, args):
    sid = http.post('/v1/sessions', {})['id']
    attempt = start_attempt(http, sid, None, 'Public HTTP-import completed fixture; no Agent or new CAD')
    preview = http.post('/v1/attempts/' + attempt['id'] + '/previews', {
        'input_revision': attempt['input_revision'], 'snapshot': json.loads(args.fixture.read_text())})
    progress(http, attempt, PRIVATE['progress'] + '：这是公开合成进度文本。')
    finish(http, attempt, 'completed')
    event = http.get('/v1/sessions/' + sid + '/events')[-1]
    saved_annotation = annotation(http, preview, PRIVATE['annotation'] + '：只属于源反馈包的合成标注。')
    message = attached_message(http, sid, preview, saved_annotation, PRIVATE['dialogue'] + '：合成私密对话，不进入公开草稿。')
    credential_message = ordinary_message(http, sid, 'Synthetic upstream filtering check: api_key=' + SECRET)
    action(http, sid, {'kind': 'annotation_selected', 'annotation_id': saved_annotation['id']})
    captured = capture(http, sid, capture_body(event['id'], attempt['id'], preview['id']))
    assert captured['receipt']['manifest']['selection']['origin_message_id'] is None
    assert captured['receipt']['manifest']['selection']['attempt_state'] == 'completed'
    image, normalized = uploaded_image(http, sid, captured, png(7, 6, seed=941), PRIVATE['image_alt'], (7, 6), 'png')
    request = {
        'submission_id': str(uuid4()),
        'expected': USER['expected'] + '：用户希望采用另一种外形。',
        'actual': USER['actual'] + '：归档导入成功，但结果不合用户心意；这不是运行失败。',
        'description': USER['description'] + '\n```\n' + MARKUP + '\n[synthetic link](https://example.invalid/only-text)\n````',
        'body': {'format': 'rich_text', 'blocks': [{'type': 'paragraph', 'text': USER['body'] + '：只选择这段用户补充文字。'}]},
        'evidence': [{'kind': 'message_attachment', 'message_id': message['id'], 'attachment_id': message['attachments'][0]['id']}],
        'image_ids': [image['receipt']['id']],
    }
    receipt = http.post(capture_path(sid, captured['receipt']['id']) + '/export', request)
    package, contents = read_package(http, receipt, args.output / 'completed-package')
    check_frozen(captured, package, contents)
    assert PRIVATE['dialogue'].encode() in contents['messages.json']
    assert PRIVATE['progress'].encode() in contents['events.json']
    evidence_json = b'\n'.join(raw for name, raw in contents.items() if name.startswith('evidence/') and name.endswith('.json'))
    assert PRIVATE['annotation'].encode() in evidence_json and PRIVATE['image_alt'].encode() in evidence_json
    assert normalized in [raw for name, raw in contents.items() if name.endswith('.png')]
    assert all(marker.encode() in b'\n'.join(contents.values()) for marker in USER.values())
    assert SECRET.encode() not in b'\n'.join(contents.values()), 'Upstream package redaction failed'
    identifiers = sorted(set(re.findall(r'\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b',
                                       b'\n'.join(content for name, content in contents.items() if name.endswith('.json')).decode())))
    metadata = source_metadata(contents)
    # These real URLs are receipt values; the frozen package intentionally has
    # no uploaded-image download URL or source path. Report empty categories
    # honestly instead of inventing such values in a package.
    receipt_urls = [image['receipt']['download_url'], receipt['archive']['download_url']]
    forbidden = sorted(set([*PRIVATE.values(), *identifiers, SECRET, LATE,
                            saved_annotation['id'], image['receipt']['id'],
                            *[value for values in metadata.values() for value in values],
                            *receipt_urls, base64.b64encode(normalized).decode()]))
    return {'sid': sid, 'attempt': attempt, 'event': event, 'preview': preview, 'captured': captured,
            'annotation': saved_annotation, 'message': message, 'credential_message': credential_message,
            'image': image, 'request': request, 'receipt': receipt, 'package': package,
            'forbidden': forbidden, 'source_content_proved_present': list(PRIVATE) + list(USER),
            'source_package_metadata_excluded': metadata, 'actual_receipt_urls_excluded': receipt_urls,
            'origin_is_null_not_fabricated': True}


def noarchive(http, args):
    sid = http.post('/v1/sessions', {})['id']
    ordinary_message(http, sid, '独立公开合成失败会话；没有归档，也没有模型调用。')
    attempt = start_attempt(http, sid, None, 'Explicit synthetic failed HTTP attempt; no Agent/CAD failure claimed')
    progress(http, attempt, '公开合成技术失败输入。')
    finish(http, attempt, 'failed')
    event = http.get('/v1/sessions/' + sid + '/events')[-1]
    captured = capture(http, sid, capture_body(event['id'], attempt['id']))
    request = {'submission_id': str(uuid4()), 'expected': '公开合成操作应完成。', 'actual': '合成 HTTP 状态被标为失败。'}
    receipt = http.post(capture_path(sid, captured['receipt']['id']) + '/export', request)
    package, contents = read_package(http, receipt, args.output / 'failed-package')
    check_frozen(captured, package, contents)
    assert json.loads(contents['version.json']) is None
    return {'sid': sid, 'attempt': attempt, 'captured': captured, 'request': request,
            'receipt': receipt, 'package': package}


def verify(http, args):
    main = completed(http, args)
    failed = noarchive(http, args)
    sid, receipt = main['sid'], main['receipt']
    legacy_request = {'submission_id': str(uuid4()), 'event_id': main['event']['id'],
                      'preview_id': main['preview']['id'], 'expected': USER['expected'] + '：旧格式用户期望。',
                      'actual': USER['actual'] + '：旧格式成功但不合意。'}
    legacy_receipt = http.post(f'/v1/sessions/{sid}/feedback', legacy_request)
    legacy_package, _ = read_package(http, legacy_receipt, args.output / 'legacy-package')
    baseline_db = saved_state(args.data)
    session_states = {key: http.state(key) for key in (sid, failed['sid'])}
    selected_texts = {key: main['request'][key] for key in ('expected', 'actual', 'description')}
    selected_texts['body'] = main['request']['body']['blocks'][0]['text']
    positives = []
    for selected, label in [([], 'default'), *[([key], 'only-' + key) for key in USER], (list(USER), 'all')]:
        result, raw = draft(http, sid, receipt, selected, args.output / 'drafts', label, main['forbidden'], selected_texts=selected_texts)
        positives.append(result)
        if label == 'default':
            default_raw = raw
        if label == 'all':
            all_raw = raw
    downloaded, raw = draft(http, sid, receipt, list(USER), args.output / 'drafts', 'all-download', main['forbidden'], download=True, selected_texts=selected_texts)
    assert raw == all_raw
    positives.append(downloaded)
    positives.append(draft(http, sid, legacy_receipt, [], args.output / 'drafts', 'legacy-default', main['forbidden'])[0])
    positives.append(draft(http, sid, legacy_receipt, ['expected'], args.output / 'drafts', 'legacy-expected', main['forbidden'], selected_texts=legacy_request)[0])
    positives.append(draft(http, failed['sid'], failed['receipt'], [], args.output / 'drafts', 'failed-noarchive', main['forbidden'])[0])

    negatives = []

    def reject(label, path, body, status, code=None):
        before = saved_state(args.data)
        raw, headers = http.request('POST', path, body, expected=status, raw=True)
        response = json.loads(raw)
        if code is not None:
            assert response['error']['code'] == code, response
        assert saved_state(args.data) == before
        negatives.append({'label': label, 'status': status, 'response': response, 'headers': headers})

    path = draft_path(sid, receipt)
    reject('cross-session', draft_path(failed['sid'], receipt), {}, 404, 'not_found')
    reject('missing-feedback', draft_path(sid, {'id': str(uuid4())}), {}, 404, 'not_found')
    reject('unknown-field', path, {'include_all': True}, 422, 'bad_input')
    reject('unknown-text-kind', path, {'include_text': ['messages']}, 422, 'bad_input')
    reject('duplicate-selection', path, {'include_text': ['expected', 'expected']}, 422, 'bad_input')
    reject('too-many-selection', path, {'include_text': ['expected'] * 5}, 422, 'bad_input')
    reject('missing-body', draft_path(failed['sid'], failed['receipt']), {'include_text': ['body']}, 422, 'bad_input')
    reject('null-description', draft_path(failed['sid'], failed['receipt']), {'include_text': ['description']}, 422, 'bad_input')
    reject('body-limit', path, {'include_text': [], 'padding': 'x' * 1100}, 413, 'bad_input')
    assert saved_state(args.data) == baseline_db
    assert {key: http.state(key) for key in session_states} == session_states

    # A late message proves projection reads the frozen archive, not live history.
    later = ordinary_message(http, sid, LATE)
    late_db = saved_state(args.data)
    repeated, raw = draft(http, sid, receipt, [], args.output / 'drafts', 'default-after-late-history', main['forbidden'])
    assert raw == default_raw and saved_state(args.data) == late_db == baseline_db
    positives.append(repeated)
    unchanged = []
    for label, item in (('completed', main), ('failed', failed), ('legacy', {'receipt': legacy_receipt, 'package': legacy_package})):
        old = item['receipt']
        assert http.get(f"/v1/sessions/{old['session_id']}/feedback/{old['id']}") == old
        raw, _ = http.request('GET', old['archive']['download_url'], raw=True)
        assert digest(raw) == item['package']['sha256'] == old['archive']['sha256']
        unchanged.append({'label': label, 'feedback_id': old['id'], 'sha256': digest(raw), 'byte_length': len(raw)})
    for item in (main, failed):
        assert http.get(capture_path(item['sid'], item['captured']['receipt']['id'])) == item['captured']['receipt']
    return {'completed_but_unwanted': main, 'failed_noarchive': failed,
            'legacy_request': legacy_request, 'legacy_receipt': legacy_receipt,
            'positive_drafts': positives, 'negative_requests': negatives,
            'feedback_state_before_after': baseline_db, 'read_only_feedback_state_unchanged': True,
            'original_bundles_unchanged': unchanged, 'late_message': later,
            'late_history_does_not_change_draft': True,
            'scope': {'CAD_builds': 0, 'Agent_starts': 0, 'model_calls': 0, 'slices': 0,
                      'completed_case': 'HTTP import of existing public producer bytes; manually completed',
                      'failed_case': 'Synthetic manual HTTP failure; no real CAD failure claimed',
                      'credential_canary': 'Already filtered upstream; plain private canaries prove draft exclusion'}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--api-binary', type=Path, required=True)
    parser.add_argument('--fixture', type=Path, required=True, help='Pinned public synthetic snapshot JSON')
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    args.repo, args.api_binary = args.repo.resolve(), args.api_binary.resolve()
    args.fixture = args.fixture.resolve()
    args.data, args.output = args.data.resolve(), args.output.resolve()
    assert args.data.is_relative_to('/tmp') and not args.data.exists(), 'Use a fresh /tmp synthetic data directory'
    assert not args.output.exists(), 'Preserve any prior evidence; choose a fresh output directory'
    assert digest(args.fixture.read_bytes()) == FIXTURE_SHA
    args.output.mkdir(parents=True)
    http = CaptureHTTP(args)
    report = {'status': 'running', 'data_dir': str(args.data), 'api_binary': str(args.api_binary),
              'api_sha256': digest(args.api_binary.read_bytes()), 'script_sha256': digest(Path(__file__).read_bytes()),
              'fixture': {'path': str(args.fixture), 'sha256': FIXTURE_SHA, 'provenance': 'Existing public producer export, no new CAD'},
              'env_keys': sorted(http.env), 'external_network_used': False}
    exit_code = 1
    try:
        http.start('issue-draft')
        report['verification'] = verify(http, args)
        report['status'] = 'passed'
        exit_code = 0
    except Exception:
        report['status'] = 'failed'
        report['exception'] = traceback.format_exc()
    finally:
        try:
            http.stop()
        except Exception:
            report['status'], exit_code = 'failed', 1
            report['cleanup_exception'] = traceback.format_exc()
        report['api_starts'], report['api_exits'], report['http_requests'] = http.starts, http.exits, http.requests
        report['api_processes_absent'] = all(not Path('/proc/' + str(row['pid'])).exists() for row in http.starts)
        if not report['api_processes_absent']:
            report['status'], exit_code = 'failed', 1
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json'),
                      'report_sha256': digest((args.output / 'report.json').read_bytes())}))
    raise SystemExit(exit_code)


if __name__ == '__main__':
    main()

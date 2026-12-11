#!/usr/bin/env python3
"""Late explicit user prose/images on frozen feedback, using only synthetic HTTP.

No CAD, Agent, browser, slicer, model, credential, external URL or existing user
database is involved. A fresh local API receives an explicitly synthetic failed
attempt, freezes captures, and accepts public generated PNG/JPEG uploads. The
API is restarted before late exports; frozen core bytes and old-format receipts
must stay unchanged. All child-process environments are allowlisted.
"""
import argparse
import base64
import gzip
import io
import json
from pathlib import Path, PurePosixPath
import random
import sqlite3
import struct
import traceback
from uuid import uuid4

from PIL import Image

from feedback_capture_http import CaptureHTTP, capture, capture_body, capture_path, check_frozen, export_body
from feedback_snapshot_http import SECRET, SENSITIVE, action, digest, encoded, finish, ordinary_message, png, progress, start_attempt, write

ROOT = Path(__file__).resolve().parents[1]
OLD_API_SHA = '49ade78eade645c16dd937bc575de8ffafd23c4ed12c979b795aa6673b0b4386'
LATE_HISTORY = 'MATERIALS_LATE_HISTORY_ONLY_381609：捕获之后的普通消息，不应进入旧历史。'
JPEG_SENTINEL = 'PUBLIC_SYNTHETIC_JPEG_METADATA_381609'
PNG_SENTINEL = 'PUBLIC_SYNTHETIC_PNG_TRAILER_381609'


def db_counts(data):
    with sqlite3.connect((data / 'state.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
        names = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'feedback_%' ORDER BY name")]
        return {name: db.execute('SELECT count(*) FROM ' + name).fetchone()[0] for name in names}


def schema(data):
    with sqlite3.connect((data / 'state.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
        return db.execute('PRAGMA user_version').fetchone()[0]


def jpeg(width=5, height=4, *, noisy=False, metadata=True):
    if noisy:
        pixels = random.Random(317).randbytes(width * height * 3)
        image = Image.frombytes('RGB', (width, height), pixels)
    else:
        image = Image.new('RGB', (width, height), (32, 96, 160))
    exif = Image.Exif()
    if metadata:
        exif[0x010E] = JPEG_SENTINEL
        exif[0x013B] = SECRET
    output = io.BytesIO()
    image.save(output, format='JPEG', quality=92, exif=exif)
    return output.getvalue() + (JPEG_SENTINEL.encode() if metadata else b'')


def png_chunks(raw):
    assert raw.startswith(b'\x89PNG\r\n\x1a\n')
    result, offset = [], 8
    while offset < len(raw):
        length = struct.unpack_from('>I', raw, offset)[0]
        kind = raw[offset + 4:offset + 8]
        assert offset + 12 + length <= len(raw)
        result.append(kind.decode())
        offset += 12 + length
        if kind == b'IEND':
            break
    assert offset == len(raw), 'Normalized PNG has trailing bytes'
    assert not set(result).intersection({'tEXt', 'zTXt', 'iTXt', 'eXIf'})
    return result


def image_path(sid, cid, iid=None):
    path = capture_path(sid, cid) + '/images'
    return path + ('/' + iid + '/asset' if iid else '')


def upload_body(raw, alt, submission=None):
    return {'submission_id': submission or str(uuid4()), 'alt': alt,
            'data_base64': base64.b64encode(raw).decode()}


def asset_descriptor(receipt):
    return {'url': receipt['download_url'], 'media_type': receipt['media_type'],
            'sha256': receipt['sha256'], 'byte_length': receipt['byte_length']}


def uploaded_image(http, sid, captured, raw, alt, dimensions, label):
    cid = captured['receipt']['id']
    before = http.state(sid)
    request = upload_body(raw, alt)
    receipt = http.post(image_path(sid, cid), request)
    assert http.post(image_path(sid, cid), request, expected=200) == receipt
    assert receipt['capture_id'] == cid and receipt['session_id'] == sid
    assert receipt['image_id'] == receipt['id'] and receipt['kind'] == 'user_uploaded_image'
    assert receipt['width'] == dimensions[0] and receipt['height'] == dimensions[1]
    asset = asset_descriptor(receipt)
    assert asset['url'] == image_path(sid, cid, receipt['id'])
    normalized, headers = http.request('GET', asset['url'], raw=True)
    assert headers['content-type'].split(';')[0] == asset['media_type'] == 'image/png'
    assert headers['etag'].strip('"') == asset['sha256'] == digest(normalized)
    assert len(normalized) == asset['byte_length'] <= 2 * 1024 * 1024
    assert headers['cache-control'] == 'no-store' and headers['x-content-type-options'] == 'nosniff'
    assert all(value not in normalized for value in (SECRET.encode(), JPEG_SENTINEL.encode(), PNG_SENTINEL.encode()))
    chunks = png_chunks(normalized)
    with Image.open(io.BytesIO(normalized)) as image:
        image.load()
        assert image.size == dimensions and image.format == 'PNG'
    if label == 'png':
        with Image.open(io.BytesIO(raw)) as original, Image.open(io.BytesIO(normalized)) as result:
            assert original.convert('RGB').tobytes() == result.convert('RGB').tobytes()
    assert http.state(sid) == before
    assert http.get(capture_path(sid, cid)) == captured['receipt']
    (http.args.output / (label + '-input.' + ('jpg' if label == 'jpeg' else 'png'))).write_bytes(raw)
    (http.args.output / (label + '-normalized.png')).write_bytes(normalized)
    return {'label': label, 'request': {k: v for k, v in request.items() if k != 'data_base64'},
            'request_sha256': digest(encoded(request)), 'source_sha256': digest(raw), 'source_bytes': len(raw),
            'receipt': receipt, 'normalized_sha256': digest(normalized), 'normalized_bytes': len(normalized),
            'normalized_png_chunks': chunks}, normalized


def read_package(http, receipt, output):
    archive = receipt['archive']
    raw, headers = http.request('GET', archive['download_url'], raw=True)
    assert digest(raw) == archive['sha256'] and len(raw) == archive['byte_length']
    assert headers['content-type'].split(';')[0] == 'application/gzip'
    assert headers['cache-control'] == 'no-store' and headers['x-content-type-options'] == 'nosniff'
    assert headers['etag'].strip('"') == archive['sha256']
    assert headers['content-disposition'] == 'attachment; filename="feedback.tar.gz"'
    uncompressed = gzip.decompress(raw)
    assert len(uncompressed) <= 8 * 1024 * 1024
    import tarfile
    contents = {}
    with tarfile.open(fileobj=io.BytesIO(uncompressed), mode='r:') as package:
        for member in package.getmembers():
            path = PurePosixPath(member.name)
            assert member.isfile() and not path.is_absolute() and '..' not in path.parts
            assert member.name not in contents
            assert member.name in {'manifest.json', 'feedback.json', 'version.json', 'actions.json',
                                   'events.json', 'messages.json', 'process.json', 'user-body.json'} or member.name.startswith('evidence/')
            contents[member.name] = package.extractfile(member).read()
    manifest = json.loads(contents['manifest.json'])
    assert manifest == receipt['manifest']
    declared = {item['name']: item for item in manifest['files']}
    assert set(declared) == set(contents) - {'manifest.json'}
    for name, metadata in declared.items():
        assert metadata['sha256'] == digest(contents[name]) and metadata['byte_length'] == len(contents[name])
    assert all(token.encode() not in content for token in SENSITIVE for content in contents.values())
    output.mkdir(parents=True, exist_ok=False)
    (output / 'bundle.tar.gz').write_bytes(raw)
    for name, content in contents.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    documents = {name: json.loads(value) for name, value in contents.items() if name.endswith('.json')}
    return {'receipt': receipt, 'headers': headers, 'sha256': digest(raw), 'files': declared,
            'documents': documents}, contents


def synthetic_capture(http, label):
    sid = http.post('/v1/sessions', {})['id']
    message = ordinary_message(http, sid, '公开合成反馈测试：' + label + '，下面的 failed 是测试 HTTP 输入。')
    attempt = start_attempt(http, sid, None, 'synthetic technical failure for feedback materials; no Agent or CAD')
    progress(http, attempt, '合成进度事件，用于冻结反馈归属。')
    finish(http, attempt, 'failed')
    event = http.get('/v1/sessions/' + sid + '/events')[-1]
    action(http, sid, {'kind': 'event_inspected', 'event_id': event['id']})
    captured = capture(http, sid, capture_body(event['id'], attempt['id']))
    assert captured['receipt']['manifest']['selection']['origin_message_id'] is None
    assert captured['receipt']['manifest']['selection']['preview_status'] == 'not_archived'
    return sid, captured, {'attempt': attempt, 'event': event, 'ordinary_message': message,
                           'ordinary_message_not_fabricated_as_origin': True}


def initialize_old(http, args):
    sid, captured, operation = synthetic_capture(http, '主会话')
    same_capture = capture(http, sid, {**captured['request'], 'submission_id': str(uuid4())})
    foreign_sid, foreign_capture, foreign_operation = synthetic_capture(http, '另一个会话')
    old_request = export_body()
    export_path = capture_path(sid, captured['receipt']['id']) + '/export'
    old_receipt = http.post(export_path, old_request)
    old_package, old_contents = read_package(http, old_receipt, args.output / 'old-format-export')
    check_frozen(captured, old_package, old_contents)
    assert 'user-body.json' not in old_contents and not any(name.startswith('evidence/') for name in old_contents)
    assert 'user_materials' not in old_receipt['manifest']
    return {'session_id': sid, 'captured': captured, 'synthetic_operation': operation,
            'same_capture': same_capture, 'foreign_sid': foreign_sid,
            'foreign_capture': foreign_capture, 'foreign_operation': foreign_operation,
            'old_request': old_request, 'old_receipt': old_receipt, 'old_package': old_package}


def prepare(http, args, initial):
    sid, captured = initial['session_id'], initial['captured']
    same_capture, foreign_capture = initial['same_capture'], initial['foreign_capture']
    foreign_sid = initial['foreign_sid']
    old_request, old_receipt, old_package = initial['old_request'], initial['old_receipt'], initial['old_package']
    export_path = capture_path(sid, captured['receipt']['id']) + '/export'
    assert http.get(capture_path(sid, captured['receipt']['id'])) == captured['receipt']
    assert http.post(export_path, old_request, expected=200) == old_receipt
    old_raw, _ = http.request('GET', old_receipt['archive']['download_url'], raw=True)
    assert digest(old_raw) == old_package['sha256']
    before = http.state(sid)
    selected_png, png_bytes = uploaded_image(http, sid, captured, png(7, 6, seed=51) + PNG_SENTINEL.encode(),
                                             '公开合成 PNG：在捕获以后明确上传。', (7, 6), 'png')
    selected_jpeg, jpeg_bytes = uploaded_image(http, sid, captured, jpeg(),
                                               '公开合成 JPEG：独立选择时使用。', (5, 4), 'jpeg')
    assert selected_png['normalized_sha256'] != selected_jpeg['normalized_sha256']
    assert http.state(sid) == before
    later = ordinary_message(http, sid, LATE_HISTORY)
    assert later['id'] > captured['receipt']['manifest']['cutoff']['messages_through']
    negatives = []

    def reject(label, method, path, body=None, status=422, code=None):
        counts_before = db_counts(args.data)
        state_before = http.state(sid)
        response = http.request(method, path, body, expected=status)
        if code is not None:
            assert response['error']['code'] == code
        assert db_counts(args.data) == counts_before and http.state(sid) == state_before
        assert http.get(capture_path(sid, captured['receipt']['id'])) == captured['receipt']
        negatives.append({'label': label, 'status': status, 'response': response})

    upload_path = image_path(sid, captured['receipt']['id'])
    reject('upload_submission_conflict', 'POST', upload_path,
           upload_body(png(2, 2, metadata=False), 'different bytes', selected_png['request']['submission_id']),
           409)
    reject('foreign_session_upload', 'POST', image_path(foreign_sid, captured['receipt']['id']),
           upload_body(png(metadata=False), 'wrong session'), 404)
    reject('foreign_session_asset', 'GET', image_path(foreign_sid, captured['receipt']['id'], selected_png['receipt']['id']), status=404)
    reject('same_session_other_capture_asset', 'GET', image_path(sid, same_capture['receipt']['id'], selected_png['receipt']['id']), status=404)
    reject('unknown_asset', 'GET', image_path(sid, captured['receipt']['id'], str(uuid4())), status=404)
    for label, body in (
        ('invalid_base64', {'submission_id': str(uuid4()), 'alt': 'bad base64', 'data_base64': '%%%'}),
        ('non_raster_svg', upload_body(b'<svg xmlns="http://www.w3.org/2000/svg"/>', 'not PNG/JPEG')),
        ('dimension_2049', upload_body(png(2049, 1, metadata=False), 'too wide')),
        ('source_over_2MiB', upload_body(png(metadata=False) + b'x' * (2 * 1024 * 1024), 'too many input bytes')),
        ('normalized_over_2MiB', upload_body(jpeg(1024, 1024, noisy=True, metadata=False), 'compressed source exceeds normalized limit')),
        ('blank_alt', upload_body(png(metadata=False), ' ')),
        ('alt_over_256', upload_body(png(metadata=False), 'x' * 257)),
        ('URL_is_not_image_bytes', {'submission_id': str(uuid4()), 'alt': 'URL is not fetched', 'data_base64': 'https://invalid.test/not-fetched.png'}),
    ):
        reject(label, 'POST', upload_path, body)
    for field in ('url', 'path'):
        reject('no_' + field + '_upload_source', 'POST', upload_path,
               {'submission_id': str(uuid4()), 'alt': 'no implicit file/network read', field: 'https://invalid.test/no-fetch' if field == 'url' else '/tmp/nonexistent-public-probe'},
               status=422)
    unselected = []
    for number in (3, 4):
        receipt = http.post(upload_path, upload_body(png(3, 3, seed=number, metadata=False), f'明确未选图片{number}'))
        assert receipt['id'] not in (selected_png['receipt']['id'], selected_jpeg['receipt']['id'])
        unselected.append(receipt)
    reject('fifth_image_rejected', 'POST', upload_path, upload_body(png(metadata=False), 'fifth'))

    # A separate capture isolates total normalized-byte capacity from count=4.
    byte_capture = capture(http, sid, {**captured['request'], 'submission_id': str(uuid4())})
    byte_receipts = []
    large = png(800, 800, seed=991, metadata=False)
    assert len(large) < 2 * 1024 * 1024
    for index in range(3):
        receipt = http.post(image_path(sid, byte_capture['receipt']['id']), upload_body(large, f'容量公开像素{index}'))
        byte_receipts.append(receipt)
    lengths = [asset_descriptor(row)['byte_length'] for row in byte_receipts]
    assert sum(lengths) <= 6 * 1024 * 1024 < sum(lengths) + lengths[0]
    reject('draft_total_over_6MiB_before_count4', 'POST', image_path(sid, byte_capture['receipt']['id']), upload_body(large, 'fourth exceeds bytes'))

    basic = export_body()
    for label, path, selected in (
        ('same_session_crosscapture_image', capture_path(sid, same_capture['receipt']['id']) + '/export', [selected_png['receipt']['id']]),
        ('crosssession_image', capture_path(foreign_sid, foreign_capture['receipt']['id']) + '/export', [selected_png['receipt']['id']]),
        ('unknown_image', export_path, [str(uuid4())]),
        ('duplicate_image', export_path, [selected_png['receipt']['id']] * 2),
        ('over4_selected', export_path, [str(uuid4()) for _ in range(5)]),
        ('URL_is_not_image_id', export_path, ['https://invalid.test/no-fetch.png']),
        ('path_is_not_image_id', export_path, ['/tmp/nonexistent-public-probe']),
    ):
        reject(label, 'POST', path, {**basic, 'submission_id': str(uuid4()), 'image_ids': selected})
    for label, body, status in (
        ('raw_HTML', {'format': 'markdown', 'text': '<img src="https://invalid.test/no-fetch">'}, 422),
        ('markdown_image_embed', {'format': 'markdown', 'text': '![x](https://invalid.test/no-fetch.png)'}, 422),
        ('local_resource_scheme', {'format': 'markdown', 'text': '[x](file:///tmp/nonexistent-public-probe)'}, 422),
        ('unknown_html_format', {'format': 'html', 'text': 'unrendered'}, 422),
        ('unknown_rich_image_block', {'format': 'rich_text', 'blocks': [{'type': 'image', 'text': 'no implicit image'}]}, 422),
        ('body_serialized_over_16KiB', {'format': 'markdown', 'text': 'x' * 16384}, 422),
        ('block_text_over_4096', {'format': 'rich_text', 'blocks': [{'type': 'paragraph', 'text': 'x' * 4097}]}, 422),
        ('blocks_over64', {'format': 'rich_text', 'blocks': [{'type': 'bullet', 'text': 'x'} for _ in range(65)]}, 422),
    ):
        reject(label, 'POST', export_path, {**basic, 'submission_id': str(uuid4()), 'body': body}, status)
    assert http.post(export_path, old_request, expected=200) == old_receipt
    assert http.get(capture_path(sid, captured['receipt']['id'])) == captured['receipt']
    return {'session_id': sid, 'captured': captured, 'synthetic_operation': initial['synthetic_operation'],
            'foreign_operation': initial['foreign_operation'], 'same_session_other_capture': same_capture['receipt'],
            'foreign_capture': foreign_capture['receipt'], 'old_request': old_request, 'old_export': old_package,
            'images': [selected_png, selected_jpeg], 'unselected_images': unselected,
            'normalized_bytes': {'png': png_bytes, 'jpeg': jpeg_bytes}, 'late_message': later,
            'byte_capacity': {'capture_id': byte_capture['receipt']['id'], 'stored_lengths': lengths,
                              'stored_total': sum(lengths), 'rejected_next_total': sum(lengths) + lengths[0]},
            'negative_cases': negatives}


def export_after_restart(http, args, prepared):
    sid, captured = prepared['session_id'], prepared['captured']
    assert http.get(capture_path(sid, captured['receipt']['id'])) == captured['receipt']
    export_path = capture_path(sid, captured['receipt']['id']) + '/export'
    old = prepared['old_export']
    assert http.post(export_path, prepared['old_request'], expected=200) == old['receipt']
    raw, _ = http.request('GET', old['receipt']['archive']['download_url'], raw=True)
    assert digest(raw) == old['sha256']
    for image in prepared['images']:
        receipt = image['receipt']
        raw, _ = http.request('GET', asset_descriptor(receipt)['url'], raw=True)
        assert raw == prepared['normalized_bytes'][image['label']]
    bodies = [
        {'format': 'markdown', 'text': '## 预期\n只观察选中的公开图片。\n\n**实际**：这段文字在捕获之后明确补充。'},
        {'format': 'rich_text', 'blocks': [
            {'type': 'heading', 'text': '预期与实际'},
            {'type': 'paragraph', 'text': '仅选择 JPEG 对应的规范化图片。'},
            {'type': 'quote', 'text': '捕获历史应保持冻结。'},
            {'type': 'bullet', 'text': '本次只是公开合成 API 反馈。'},
            {'type': 'code', 'text': 'api_key=' + SECRET}]},
    ]
    results = []
    all_images = [image['receipt'] for image in prepared['images']] + prepared['unselected_images']
    for image, body in zip(prepared['images'], bodies):
        request = {**export_body(), 'body': body, 'image_ids': [image['receipt']['id']]}
        receipt = http.post(export_path, request)
        assert http.post(export_path, request, expected=200) == receipt
        package, contents = read_package(http, receipt, args.output / (image['label'] + '-selected-export'))
        check_frozen(captured, package, contents)
        assert json.loads(contents['version.json']) is None
        assert LATE_HISTORY.encode() not in contents['messages.json']
        assert set(name for name in contents if name.startswith('evidence/')) == {'evidence/0001.json', 'evidence/0001.png'}
        assert contents['evidence/0001.png'] == prepared['normalized_bytes'][image['label']]
        material = package['documents']['evidence/0001.json']
        assert material['capture_id'] == captured['receipt']['id'] and material['image_id'] == image['receipt']['id']
        assert material['kind'] == 'user_uploaded_image' and material['origin'] == 'explicit_user_upload_after_capture'
        assert material['no_ocr'] is True and material['image_file'] == 'evidence/0001.png'
        for other in all_images:
            if other['id'] != image['receipt']['id']:
                assert other['id'].encode() not in b'\n'.join(contents.values())
                assert asset_descriptor(other)['sha256'].encode() not in b'\n'.join(contents.values())
        body_document = package['documents']['user-body.json']
        assert body_document['schema'] == 'feedback-user-body/v1'
        expected_body = json.loads(json.dumps(body))
        if image['label'] == 'jpeg':
            expected_body['blocks'][-1]['text'] = '[REDACTED]'
            assert body_document['filtering']['redactions'] == 1
        assert body_document['body'] == expected_body
        user_materials = receipt['manifest']['user_materials']
        assert user_materials['body']['name'] == 'user-body.json'
        assert user_materials['body']['sha256'] == digest(contents['user-body.json'])
        assert user_materials['images']['selected_image_count'] == 1
        assert user_materials['images']['images'] == [material]
        before = db_counts(args.data)
        changed = http.post(export_path, {**request, 'image_ids': [prepared['images'][1 if image['label'] == 'png' else 0]['receipt']['id']]}, expected=409)
        assert changed['error']['code'] == 'feedback_conflict' and db_counts(args.data) == before
        assert http.get(capture_path(sid, captured['receipt']['id'])) == captured['receipt']
        results.append(package)
    assert http.post(export_path, prepared['old_request'], expected=200) == old['receipt']
    raw, _ = http.request('GET', old['receipt']['archive']['download_url'], raw=True)
    assert digest(raw) == old['sha256']
    return {'exports': results, 'old_format_export_unchanged': True,
            'restart_before_late_export': True, 'all_capture_core_bytes_unchanged': True,
            'only_explicitly_selected_image_in_each_export': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, default=ROOT)
    parser.add_argument('--api-binary', type=Path, required=True)
    parser.add_argument('--old-api', type=Path, required=True, help='Pinned legacy feedback-slice binary')
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    for name in ('repo', 'api_binary', 'old_api', 'data', 'output'):
        setattr(args, name, getattr(args, name).resolve())
    assert args.repo == ROOT and args.data.parent == Path('/tmp')
    assert args.data.name.startswith('fm-') and not args.data.exists() and not args.output.exists()
    assert digest(args.old_api.read_bytes()) == OLD_API_SHA
    args.output.mkdir(parents=True, mode=0o700)
    report = {'schema': 'feedback-materials-http/v1', 'status': 'running',
              'script_sha256': digest(Path(__file__).read_bytes()), 'api_sha256': digest(args.api_binary.read_bytes()),
              'new_CAD_runs': 0, 'new_Agent_runs': 0, 'new_slice_runs': 0,
              'scope': 'Fresh synthetic failed HTTP attempt; explicit late PNG/JPEG and inert prose; no managed Agent or browser',
              'old_api_sha256': OLD_API_SHA,
              'old_compatibility_scope': 'Real schema10 capture/export created by frozen base91 binary, migrated to schema11 then retried byte-identically'}
    http = CaptureHTTP(args)
    try:
        candidate_binary = args.api_binary
        args.api_binary = args.old_api
        http.start('old-schema10')
        assert schema(args.data) == 10
        initial = initialize_old(http, args)
        report['old_binary_initialization'] = initial
        http.stop()
        args.api_binary = candidate_binary
        http.start('materials-schema11')
        assert schema(args.data) == 11
        prepared = prepare(http, args, initial)
        # Binary image bytes stay in separate evidence files, not report JSON.
        report['prepared'] = {key: value for key, value in prepared.items() if key != 'normalized_bytes'}
        write(args.output / 'stage-report.json', report)
        http.stop()
        http.start('materials-restart')
        report['verification'] = export_after_restart(http, args, prepared)
        report['status'] = 'passed'
    except BaseException:
        report.update(status='failed', traceback=traceback.format_exc())
    finally:
        errors = []
        try:
            http.stop()
        except BaseException:
            errors.append(traceback.format_exc())
        report['cleanup'] = {'starts': http.starts, 'exits': http.exits, 'errors': errors,
                             'API_processes_absent': all(not Path('/proc/' + str(row['pid'])).exists() for row in http.starts),
                             'no_Docker_CAD_browser_model_slicer_or_external_network': True}
        if errors or not report['cleanup']['API_processes_absent']:
            report['status'] = 'failed'
        write(args.output / 'http.json', http.requests)
        write(args.output / 'report.json', report)
    print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json')}))
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())

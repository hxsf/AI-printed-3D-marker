#!/usr/bin/env python3
"""Read one saved legacy Diff through Chromium; never create or edit a model.

Copy the explicitly supplied, stopped three-version synthetic session. The real
API and existing Compare UI query the frozen removed-region BREP at the current
XZ/Y=0 default, followed by both complete model sections at exactly that cut.
This is distinct from the separately recorded HTTP Z=2 region-section check.
The sole negative case hides one BREP inventory entry in a browser response;
it never rewrites an archive, database, report, or successful CAD response.
"""
import argparse
import base64
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import time
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from first_project_parameters_browser import open_history
from message_source_dialogue_browser import api, download_archive, state
from multipart_diff_consumer_browser import ConsumerWorkbench, cad
from single_host_deployment import record_web_crypto

ROOT = Path(__file__).resolve().parents[1]
SID = 'bb6831b3-9ab9-4bd8-8489-2021bd5cb3dd'
BASE = '1317bc13-f122-4b0e-bea4-edd78e6772b1'
OLD = '63668c2c-c1e8-415f-8b7c-de3f5ffbbed8'
NEW = '29acf4d7-06f3-48e1-bc81-f109b84fafb4'
REPORT = 'diff/diff.json'
REGION = 'diff/removed/model.brep'
CAD_PYTHON = Path(sys.executable)


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def files(directory):
    result = {}
    for path in sorted(directory.rglob('*')):
        assert not path.is_symlink(), ('Unexpected symlink in stopped synthetic data', path)
        if path.is_file():
            result[str(path.relative_to(directory))] = {
                'bytes': path.stat().st_size, 'sha256': sha256(path.read_bytes()).hexdigest()}
        else:
            assert path.is_dir(), ('Unexpected special file in stopped synthetic data', path)
    return result


def copy_data(args, report):
    source, target = args.source_data, args.output / 'data'
    assert source.is_dir() and not target.exists()
    assert not source.is_relative_to(args.output) and not args.output.is_relative_to(source)
    before = files(source)
    for suffix in ('-wal', '-journal'):
        path = source / ('state.sqlite3' + suffix)
        assert not path.exists() or path.stat().st_size == 0, ('Source must be stopped/checkpointed', path)
    with sqlite3.connect(f'file:{source / "state.sqlite3"}?mode=ro&immutable=1', uri=True) as db:
        assert db.execute('SELECT id,state FROM sessions').fetchall() == [(SID, 'idle')]
        assert db.execute("SELECT count(*) FROM attempts WHERE state='running'").fetchone()[0] == 0
        assert db.execute('SELECT id FROM previews ORDER BY id').fetchall() == sorted([(BASE,), (OLD,), (NEW,)])
        commits = dict(db.execute('SELECT preview_id,commit_id FROM preview_source_commits'))
        assert set(commits) == {BASE, OLD, NEW} and len(set(commits.values())) == 3
    shutil.copytree(source, target)
    assert files(target) == before
    report.update(source_data=str(source), owned_data=str(target),
                  source_files_before=before, copied_byte_exact=True, source_commits=commits)
    return target


def panel_for(page):
    panel = page.get_by_role('region', name='变更审查', exact=True)
    if not panel.count():
        rail = page.locator('.tool-rail').get_by_role('button', name='变更审查', exact=True)
        if rail.count():
            rail.click()
        else:
            cad.choose(page, '添加控件', '变更审查')
    expect(panel).to_be_visible()
    return panel


def observe(page, report, label):
    def requested(request):
        path = urlsplit(request.url).path
        if path.startswith('/v1/'):
            row = {'case': label, 'phase': 'request', 'time': time.monotonic(),
                   'method': request.method, 'path': path}
            if request.method == 'POST':
                row['body'] = request.post_data_json
            report['network'].append(row)

    def received(response):
        path = urlsplit(response.url).path
        if not path.startswith('/v1/'):
            return
        row = {'case': label, 'phase': 'response', 'time': time.monotonic(),
               'method': response.request.method, 'path': path, 'status': response.status}
        if path.endswith('/cad-review'):
            row['request'] = response.request.post_data_json
            try:
                row['body'] = response.json()
            except Exception as error:
                row['body_read_error'] = str(error)
        report['network'].append(row)
    page.on('request', requested)
    page.on('response', received)
    page.on('pageerror', lambda error: report['page_errors'].append({'case': label, 'error': str(error)}))


def context_for(browser, url, report):
    context = browser.new_context(base_url=url, viewport={'width': 1700, 'height': 1000})
    record_web_crypto(context)

    def readonly_local(route):
        request = route.request
        parsed = urlsplit(request.url)
        if parsed.scheme in ('http', 'https') and parsed.netloc != urlsplit(url).netloc:
            report['blocked_requests'].append({'url': request.url, 'reason': 'external'})
            route.abort()
        elif request.method not in ('GET', 'HEAD') and not (
                request.method == 'POST' and parsed.path.endswith('/cad-review') and
                request.post_data_json.get('operation') in ('section', 'comparison_section')):
            report['blocked_requests'].append({'url': request.url, 'reason': 'non-read-only'})
            route.abort()
        else:
            route.continue_()
    context.route('**/*', readonly_local)
    return context


def save_section(output, name, row):
    result = row['body']['result']
    raw = base64.b64decode(result['brep']['data_base64'], validate=True)
    assert len(raw) == result['brep']['byte_length'] and sha256(raw).hexdigest() == result['brep']['sha256']
    (output / (name + '.brep')).write_bytes(raw)
    write(output / (name + '.json'), row)
    return result


def vertical_walls(result):
    edges = result['edges']
    assert edges and all(edge['geometry_type'] == 'LINE' for edge in edges)
    endpoints = [point for edge in edges for point in (edge['start_mm'], edge['end_mm'])]
    assert all(abs(point[1]) < 1e-7 for point in endpoints)
    assert math.isclose(min(point[2] for point in endpoints), 0, abs_tol=1e-7)
    assert math.isclose(max(point[2] for point in endpoints), 4, abs_tol=1e-7)
    return sorted({round(edge['start_mm'][0], 8) for edge in edges
        if math.isclose(edge['start_mm'][0], edge['end_mm'][0], abs_tol=1e-7)
        and math.isclose(abs(edge['start_mm'][2] - edge['end_mm'][2]), 4, abs_tol=1e-7)})


def positive(page, previews, diff, report, output):
    base, old, candidate = (previews[key] for key in (BASE, OLD, NEW))
    open_history(page, candidate)
    panel = panel_for(page)
    expect(panel.locator('.diff-change strong')).to_have_text(['修改 · square-washer'])
    expect(panel.get_by_role('button', name=re.compile('新增'))).to_have_count(0)
    region = diff['changes'][0]['regions']['removed']
    expected = {'comparison_id': f"legacy-diff:{report['diff_report_sha256']}:solid-difference-1",
                'report_sha256': report['diff_report_sha256'],
                'region_sha256': diff['artifacts'][region['brep']]['sha256'],
                'part_id': 'square-washer', 'side': 'removed', 'before': diff['before'], 'after': diff['after']}
    removal = panel.get_by_role('button', name=re.compile(r'删除\s*22\.117 mm³'))
    overlay = f"/v1/previews/{NEW}/artifacts/diff/{region['glb']}"
    with page.expect_response(lambda response: urlsplit(response.url).path == overlay and response.ok):
        removal.click()
    canvas = cad.focused(page).locator('.model-canvas')
    expect(canvas).to_have_attribute('data-preview-id', BASE)
    expect(canvas).to_have_attribute('data-diff-side', 'removed')
    assert int(canvas.get_attribute('data-diff-meshes')) > 0
    hashes = [report['diff_report_sha256'], diff['artifacts'][region['glb']]['sha256']]
    page.wait_for_function('hashes => hashes.every(hash => window.archiveDigests.includes(hash))', arg=hashes)
    report['browser_3D'] = {'GLB_path': overlay, 'verified_hashes': hashes,
                           'removed_volume_label': removal.inner_text(),
                           'mesh_count': int(canvas.get_attribute('data-diff-meshes'))}
    page.screenshot(path=output / '01-real-removed-region.png', animations='disabled')

    start = len(report['network'])
    panel.get_by_role('button', name='并排精确剖面', exact=True).click()
    drawings = [cad.drawing(page.get_by_role('region', name=name, exact=True))
                for name in ('基准剖面', '候选剖面')]
    for drawing in drawings:
        expect(drawing).to_be_visible()
        expect(drawing).to_have_attribute('data-comparison-id', expected['comparison_id'])
        expect(drawing).to_have_attribute('data-comparison-report-digest', expected['report_sha256'])
        expect(drawing).to_have_attribute('data-comparison-region-digest', expected['region_sha256'])
    rows = [row for row in report['network'][start:] if row['phase'] == 'response'
            and row['path'].endswith('/cad-review')]
    assert len(rows) == 3 and all(row['status'] == 200 for row in rows), rows
    shared = [row for row in rows if row['request']['operation'] == 'comparison_section']
    full = [row for row in rows if row['request']['operation'] == 'section']
    assert len(shared) == 1 and len(full) == 2
    requests = [row for row in report['network'][start:] if row['phase'] == 'request'
                and row['path'].endswith('/cad-review')]
    assert len(requests) == 3 and requests[0]['body']['operation'] == 'comparison_section'
    assert shared[0]['time'] < min(row['time'] for row in requests if row['body']['operation'] == 'section')
    shared_result = save_section(output, 'region-XZ-section', shared[0])
    assert shared[0]['path'] == f'/v1/previews/{NEW}/cad-review'
    assert shared_result['comparison'] == expected
    assert shared_result['identity'] == candidate['cad_identity']
    assert vertical_walls(shared_result) == [-2.4, -2.0, 2.0, 2.4]
    assert len(shared_result['edges']) == 8, 'Two exact strips, not the complete washer'
    assert full[0]['request'] == full[1]['request']
    for row in rows:
        request, result = row['request'], row['body']['result']
        assert request['origin_mm'] == result['plane']['origin'] == [0, 0, 0]
        assert request['normal'] == result['plane']['normal'] == [0, -1, 0]
        assert request['section_id'] == shared[0]['request']['section_id'] == result['section_id']
        assert request['revision'] == result['revision'] == 0
        assert result['schema'] == 'cad-plane-section/v1' and result['status'] == 'intersected'
    by_id = {row['body']['preview_id']: row for row in full}
    assert set(by_id) == {BASE, NEW}
    whole = []
    for preview, radius, drawing, name in ((base, 2.0, drawings[0], 'base-XZ-section'),
                                          (candidate, 2.4, drawings[1], 'candidate-XZ-section')):
        result = save_section(output, name, by_id[preview['id']])
        assert result['identity'] == preview['cad_identity'] and 'comparison' not in result
        assert vertical_walls(result) == [-20.0, -radius, radius, 20.0]
        expect(drawing).to_have_attribute('data-section-digest', result['brep']['sha256'])
        whole.append({'preview_id': preview['id'], 'brep_sha256': result['brep']['sha256'],
                      'hole_walls_x_mm': [-radius, radius]})
    windows = [drawing.get_attribute('viewBox') for drawing in drawings]
    assert windows[0] == windows[1]
    x, y, width, height = map(float, windows[0].split())
    assert 0 < width < 20 and 0 < height < 20 and abs(x + width / 2) < 1e-7, windows
    assert x <= -2.4 and x + width >= 2.4 and y <= -4 and y + height >= 0
    report['browser_XZ'] = {'binding': expected, 'whole_model_sections': whole,
        'region_section_brep_sha256': shared_result['brep']['sha256'],
        'region_walls_x_mm': [-2.4, -2.0, 2.0, 2.4], 'same_viewBox': windows[0],
        'region_response_precedes_both_whole_requests': True,
        'scope': 'Actual UI default XZ/Y=0; region controls binding/window, both panes draw whole-model sections. No Z=2 UI claim.'}
    page.screenshot(path=output / '02-region-bound-paired-XZ.png', animations='disabled')

    open_history(page, old)
    expect(panel.get_by_text('此版本没有可核对的归档差异', exact=True)).to_be_visible()
    expect(panel.locator('.diff-change')).to_have_count(0)
    expect(panel.get_by_role('button', name='并排精确剖面', exact=True)).to_have_count(0)
    expect(cad.focused(page).locator('[data-comparison-id]')).to_have_count(0)
    assert cad.focused(page).locator('.model-canvas').get_attribute('data-diff-side') is None
    page.screenshot(path=output / '03-old-candidate-without-highlight.png', animations='disabled')
    report['old_candidate'] = {'preview_id': OLD, 'Diff_still_unavailable': True,
                               'no_region_binding_or_highlight_in_active_view': True}


def missing_region(browser, url, previews, report, output):
    context = context_for(browser, url, report)
    filtered = []
    try:
        page = context.new_page()
        page.set_default_timeout(30_000)
        observe(page, report, 'missing-region-inventory')

        def hide_brep(route):
            response = route.fetch()
            assert response.ok
            payload = response.json()
            candidate = next(item for item in payload if item['id'] == NEW)
            before = candidate['snapshot']['artifacts']
            removed = [item for item in before if item['name'] == REGION]
            assert len(removed) == 1
            candidate['snapshot']['artifacts'] = [item for item in before if item['name'] != REGION]
            filtered.append({'original_inventory_entry': removed[0],
                             'scope': 'Negative browser response only; frozen archive and successful CAD responses unchanged'})
            route.fulfill(response=response, json=payload)
        page.route(f'**/v1/sessions/{SID}/previews', hide_brep)
        page.goto('/?session=' + SID)
        open_history(page, previews[NEW])
        panel = panel_for(page)
        expect(panel.get_by_role('alert')).to_contain_text('无法读取归档差异')
        expect(panel.locator('.diff-change')).to_have_count(0)
        expect(panel.get_by_role('button', name='并排精确剖面', exact=True)).to_have_count(0)
        assert cad.focused(page).locator('.model-canvas').get_attribute('data-diff-side') is None
        expect(cad.focused(page).locator('[data-comparison-id]')).to_have_count(0)
        assert filtered and not any(row['case'] == 'missing-region-inventory' and
            (row['path'].endswith('/cad-review') or '/artifacts/diff/removed/' in row['path'])
            for row in report['network'])
        page.screenshot(path=output / '04-missing-region-rejected.png', animations='disabled')
        report['missing_region'] = {'negative_response_filter': filtered, 'no_region_download_or_CAD_query': True,
                                    'no_misleading_highlight_or_section_control': True}
    finally:
        context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('source-data', 'output', 'bin-dir', 'web-dir'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--cad-python', type=Path, default=CAD_PYTHON)
    parser.add_argument('--chromium', type=Path, default=Path('/usr/bin/chromium'))
    args = parser.parse_args()
    for name, value in vars(args).items():
        if isinstance(value, Path):
            setattr(args, name, value.resolve())
    assert (args.web_dir / 'index.html').is_file() and (args.bin_dir / 'marker-api').is_file()
    assert args.cad_python.is_file() and args.chromium.is_file()
    assert args.source_data.is_dir()
    assert not args.source_data.is_relative_to(args.output) and not args.output.is_relative_to(args.source_data), (
        'Source and output must be disjoint before creating any output', args.source_data, args.output)
    args.output.mkdir(parents=True, exist_ok=False)
    clean_env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8',
                 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(ROOT),
                 'OMP_NUM_THREADS': '1', 'OPENBLAS_NUM_THREADS': '1'}
    os.environ.clear()
    os.environ.update(clean_env)
    sys.dont_write_bytecode = True
    expect.set_options(timeout=30_000)
    report = {'schema': 'legacy-diff-region-section-browser/v1', 'status': 'prepared',
              'session_id': SID, 'network': [], 'blocked_requests': [], 'page_errors': [], 'cleanup_errors': [],
              'generated_models': 0, 'managed_agent': False, 'model_service': False,
              'browser_scope': 'Existing Compare default XZ/Y=0. Separate API Z=2 evidence is not a browser result.',
              'web_files': files(args.web_dir), 'script_sha256': sha256(Path(__file__).read_bytes()).hexdigest(),
              'api_sha256': sha256((args.bin_dir / 'marker-api').read_bytes()).hexdigest()}
    deploy = browser = context = page = None
    try:
        data = copy_data(args, report)
        git_before = files(data / 'model-sources')
        write(args.output / 'report.json', report)
        deploy = ConsumerWorkbench(data, args.output, args)
        deploy.env = clean_env.copy()
        report['API_command'] = list(map(str, deploy.command))
        url = deploy.start('api')
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(args.chromium), env=clean_env, args=[
                '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-dev-shm-usage',
                '--no-proxy-server', '--disable-background-networking', '--disable-component-update',
                '--disable-sync', '--no-first-run'])
            report['chromium_version'] = browser.version
            context = context_for(browser, url, report)
            page = context.new_page()
            page.set_default_timeout(30_000)
            observe(page, report, 'positive')
            before = state(page, SID)
            messages = api(page, f'/v1/sessions/{SID}/messages')
            previews = {item['id']: item for item in before['previews']}
            assert set(previews) == {BASE, OLD, NEW}
            assert previews[BASE]['base_preview_id'] is None
            assert previews[OLD]['base_preview_id'] == previews[NEW]['base_preview_id'] == BASE
            archives = {}
            for label, key in (('root', BASE), ('old-candidate', OLD), ('candidate', NEW)):
                hashes, bodies = download_archive(page, previews[key], args.output / (label + '-archive'))
                archives[key] = hashes
                assert previews[key]['source_commit_id'] == report['source_commits'][key]
                if key == NEW:
                    diff = json.loads(bodies[REPORT])
                    assert diff['before'] == previews[BASE]['cad_identity'] and diff['after'] == previews[NEW]['cad_identity']
                    assert diff['schema'] == 'cad-geometric-diff/v1' and len(diff['changes']) == 1
                    report['diff_report_sha256'] = sha256(bodies[REPORT]).hexdigest()
                    assert math.isclose(diff['changes'][0]['regions']['removed']['volume_mm3'],
                                        22.116812281272143, abs_tol=1e-7)
                else:
                    assert REPORT not in bodies and 'comparison/parts.json' not in bodies
            report['archive_hashes_before'] = archives
            page.goto('/?session=' + SID)
            positive(page, previews, diff, report, args.output)
            write(args.output / 'report.json', report)
            missing_region(browser, url, previews, report, args.output)
            assert state(page, SID) == before and api(page, f'/v1/sessions/{SID}/messages') == messages
            for key, preview in previews.items():
                hashes, _ = download_archive(page, preview)
                assert hashes == archives[key]
            assert files(data / 'model-sources') == git_before
            assert not report['page_errors'] and not report['blocked_requests']
            posts = [row for row in report['network'] if row['phase'] == 'request' and row['method'] == 'POST']
            assert len(posts) == 3 and all(row['path'].endswith('/cad-review') for row in posts)
            report.update(status='queries_verified', three_archives_and_source_commits_unchanged=True,
                          session_events_messages_previews_unchanged=True, read_only_CAD_POST_count=3)
            context.close()
            context = None
            browser.close()
            report['browser_closed'] = not browser.is_connected()
            browser = None
    except BaseException as error:
        report.update(status='failed', error=repr(error))
        if page is not None and not page.is_closed():
            try:
                page.screenshot(path=args.output / 'failure.png', animations='disabled')
                (args.output / 'failure.html').write_text(page.content())
            except Exception as screenshot_error:
                report['failure_capture_error'] = str(screenshot_error)
        raise
    finally:
        for name, action in [('context', context.close if context is not None else None),
                             ('browser', browser.close if browser is not None else None),
                             ('API/proxy', deploy.stop if deploy is not None else None)]:
            if action:
                try:
                    action()
                except Exception as error:
                    report['cleanup_errors'].append({'component': name, 'error': str(error)})
        if browser is not None:
            report['browser_closed'] = not browser.is_connected()
        if deploy is not None:
            report['API_and_proxy_stopped'] = deploy.stopped
        if 'source_files_before' in report:
            try:
                report['original_source_files_unchanged'] = files(args.source_data) == report['source_files_before']
            except Exception as error:
                report['original_source_files_unchanged'] = False
                report['cleanup_errors'].append({'component': 'original source verification', 'error': str(error)})
        if report['cleanup_errors'] or (deploy is not None and not report.get('API_and_proxy_stopped')):
            report['status'] = 'failed_cleanup'
        elif report.get('original_source_files_unchanged') is False:
            report['status'] = 'failed_original_source_changed'
        elif report['status'] == 'queries_verified':
            report['status'] = 'passed' if (report.get('browser_closed') is True and
                report.get('API_and_proxy_stopped') is True and
                report.get('original_source_files_unchanged') is True) else 'failed_cleanup'
        write(args.output / 'report.json', report)
        print(json.dumps({'status': report['status'], 'report': str(args.output / 'report.json')}, ensure_ascii=False))
    assert report['status'] == 'passed' and not report['cleanup_errors'], report.get('cleanup_errors')


if __name__ == '__main__':
    main()

"""Production web + real message API + retained local FreeCAD. No mock CAD or model calls."""
from hashlib import sha256
from io import BytesIO
import json
import shutil
from unittest.mock import patch
from uuid import uuid4

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from pcb_chat_journey import (
    arguments, prepared, connected, state, readback, unchanged,
    MOVE, ENVELOPE, GAP, write_snapshot, rearchive,
)
from first_project_parameters_browser import history_item


def button(scope, label):
    return scope.get_by_role('button', name=label, exact=True)


def review(page, f, row, rid, x, *, meta=None, focused=True):
    if meta is None:
        meta = readback(f, rid, x)
    assert meta['request_id'] == rid and meta['after_mm'] == x
    block = row.locator(f'[data-trial-request="{rid}"]')
    expect(block).to_be_visible(timeout=15000)
    expect(block).to_contain_text(f"{meta['before_mm']:g} → {x:g} mm")
    for ext in ('glb', 'stl', 'brep'):
        info = next(item for item in meta['artifacts'] if item['name'] == 'model.' + ext)
        anchor = block.get_by_role('link', name='下载 ' + ext.upper(), exact=True)
        assert anchor.get_attribute('href') == info['download_url']
        with page.expect_download() as event:
            anchor.click()
        download = event.value
        assert download.url == f.c.url + info['download_url']
        assert sha256(download.path().read_bytes()).hexdigest() == info['sha256']
    button(block, '查看此候选').click()
    dialog = page.get_by_role('dialog', name='只读试算候选')
    expect(dialog.locator('.model-stage')).to_have_attribute('data-state', 'ready', timeout=15000)
    expect(dialog.locator('.model-canvas')).to_have_attribute('data-preview-id', meta['candidate_id'])
    canvas = dialog.locator('canvas')
    expect(canvas).to_be_visible()
    renderer = canvas.evaluate("""el => {
        const gl = el.getContext('webgl2')
        const info = gl.getExtension('WEBGL_debug_renderer_info')
        return gl.getParameter(info ? info.UNMASKED_RENDERER_WEBGL : gl.RENDERER)
    }""")
    assert renderer
    first = canvas.screenshot()
    image = Image.open(BytesIO(first)).convert('RGB')
    assert image.width > 400 and image.height > 240
    assert max(count for count, _ in image.getcolors(image.width*image.height)) < image.width*image.height*.98
    button(dialog, '顶视图').click()
    expect(dialog.locator('.model-stage')).to_have_attribute('data-state', 'ready')
    top = canvas.screenshot()
    assert top != first
    button(dialog, '关闭候选').click()
    expect(dialog).not_to_be_visible()
    if focused:
        expect(page.locator('.editor-pane[data-focused] .model-canvas')).to_have_attribute('data-preview-id', f.base['id'])
    return dict(request_id=rid, after_mm=x, candidate=meta['candidate_id'], gap_mm=meta.get('gap_mm'),
                downloads={i['name']: i['sha256'] for i in meta['artifacts'] if i['name'].startswith('model.')},
                canvas=list(image.size), renderer=renderer, view=sha256(first).hexdigest(), top=sha256(top).hexdigest())


def work(page, f, builds):
    errors, requests, pending_loss = [], [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    path = f.path + '/messages'

    def forward(route):
        request = route.request
        if not request.url.startswith(f.c.url + '/'):
            return route.abort()
        if request.method == 'POST' and request.url.endswith(path):
            requests.append(request.post_data_json)
            if pending_loss and pending_loss[0] is None:
                response = route.fetch(max_retries=0, max_redirects=0)
                assert response.status == 201
                pending_loss[0] = response.json()
                return route.abort('connectionreset')
        route.continue_()

    page.route('**/*', forward)
    page.goto('/?session=' + f.sid)
    history_item(page, f.base).locator('button.preview-card').click()
    focus = page.locator('.editor-pane[data-focused]')
    canvas = focus.locator('.model-canvas')
    expect(canvas).to_have_attribute('data-preview-id', f.base['id'])
    expect(focus.locator('.model-stage')).to_have_attribute('data-state', 'ready', timeout=15000)
    button(focus, '顶视图').click()
    button(page.get_by_role('toolbar', name='公共工具栏', exact=True), '标注').click()
    # The centre of the 46 × 26 mm assembly projects inside the 16 mm board top.
    with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/annotations')) as event:
        canvas.click()
    assert event.value.status == 201
    ref = event.value.json()['reference']
    assert ref == dict(preview_id=f.base['id'], kind='face', entity_id='Board/face-0006'), ref
    print('picked', ref)
    composer = page.get_by_role('textbox', name='对话草稿', exact=True)

    def post(text, previous=None, change=None, lose=False):
        if change:
            button(change, '更正原版总量').click()
        composer.fill(text)
        label = '发送消息'
        if lose:
            pending_loss.append(None)
            button(page, label).click()
            label = '重试上次发送'
            expect(button(page, label)).to_be_enabled()
            assert pending_loss[0]
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith(path)) as event:
            button(page, label).click()
        response = event.value
        assert response.status == (200 if lose else 201), (response.status, response.text(), requests[-1])
        receipt = response.json()
        payload = requests[-1]
        assert payload['text'] == text and receipt.get('pcb_trial'), (payload, receipt, errors)
        assert payload['source_context'] == dict(base_preview_id=f.base['id'],
                    source_commit_id=f.base['source_commit_id'], expected_input_revision=f.base['input_revision'])
        assert payload['pcb_trial']['project_id'] == f.project
        assert payload['pcb_trial']['manifest_sha256'] == f.base['snapshot']['manifest_sha256']
        assert payload['pcb_trial'].get('reply_to') == previous
        assert len(payload['attachments']) == (0 if previous else 1)
        if lose:
            assert requests[-2] == payload and pending_loss[0] == receipt
        rid = receipt['pcb_trial']['request_id']
        row = page.locator('article.sent-message').filter(has_text=text)
        expect(row).to_have_count(1)
        result = state(f, rid)
        print('sent', text, rid, result['status'], result.get('reason'), result.get('missing'))
        return rid, row, result

    root, row, view = post(MOVE)
    assert view['missing'] == ['harness_insertion_envelope_mm', 'minimum_gap_mm']
    expect(row).to_contain_text(view['question'])
    two, row, view = post(ENVELOPE, root)
    assert view['missing'] == ['minimum_gap_mm']
    expect(row).to_contain_text(view['question'])
    assert builds.call_count == 0
    bad, rejected, view = post(GAP, two)
    assert view['reason'] == 'insufficient_clearance' and 'candidate' not in view
    expect(rejected).to_contain_text('插拔空间不足', timeout=15000)
    assert builds.call_count == 1
    one, first, view = post('改成 4 毫米', bad, rejected, lose=True)
    assert builds.call_count == 2
    p16 = review(page, f, first, one, 16)
    second, latest, view = post('改成 5 毫米', one, first)
    assert builds.call_count == 3
    p15 = review(page, f, latest, second, 15)
    assert p16['candidate'] != p15['candidate']
    unchanged(f)
    page.reload()
    again = review(page, f, first, one, 16)
    assert again['candidate'] == p16['candidate'] and again['downloads'] == p16['downloads']
    assert len(requests) == 6 and builds.call_count == 3
    unchanged(f)
    assert not errors, errors
    stale = {**requests[-1], 'submission_id': str(uuid4()), 'text': '改成 6 毫米',
             'pcb_trial': {**requests[-1]['pcb_trial'], 'reply_to': second}}
    old = view['candidate']['artifacts'][0]['download_url']
    rearchive(f.c, f.sid, f.base, f.snapshot)
    f.c.reject('POST', path, stale, 'stale_selection')
    f.c.reject('GET', old, None, 'stale_selection')
    expect(latest).to_contain_text('原版或选区已失效', timeout=15000)
    expect(page.locator('[data-trial-request]')).to_have_count(0)
    assert builds.call_count == 3 and not errors, errors
    return dict(result='passed', messages=5, posts=len(requests), actual_cad=builds.call_count,
                base=f.base['id'], face=ref['entity_id'], replay='201 lost then 200 identical', stale='rejected',
                first=p16, second=p15, reopened_first=True, original_unchanged_before_switch=True,
                webgl2=True, counters_before_switch=f.before)


def verify(args):
    with prepared(args) as f, connected(f), sync_playwright() as pw, \
            patch('cad_samples.freecad_pcb.write_snapshot', wraps=write_snapshot) as builds:
        browser = pw.chromium.launch(executable_path=shutil.which('chromium'),
            args=['--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-dev-shm-usage',
                  '--no-proxy-server', '--disable-background-networking', '--disable-sync'])
        try:
            page = browser.new_page(base_url=f.c.url, viewport=dict(width=1600, height=1000), service_workers='block')
            page.set_default_timeout(10000)
            result = work(page, f, builds)
            print(json.dumps(dict(result, chromium=browser.version)))
        except Exception:
            print(page.locator('body').inner_text()[-1150:])
            raise
        finally:
            browser.close()


if __name__ == '__main__':
    verify(arguments(__doc__))

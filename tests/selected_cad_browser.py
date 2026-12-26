"""Selected fixture → ordinary browser Send → real FreeCAD → private review.

Run against a production web build and marker-api --features pcb-inspect.
Only loopback is allowed. Interception drops one real response after commit.
"""
from contextlib import closing, contextmanager
import json
import shutil
import sqlite3
import sys
from unittest.mock import patch
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

from pcb_browser_journey import button, history_item, review
from pcb_chat_journey import (arguments, prepared, connected, state, readback, unchanged, rearchive,
                              counts, read_trial_artifact, ENVELOPE, GAP, files as tree)
from trial_lineage_http import cold, files, origin, follow
from cad_samples.freecad_pcb.archive import native


class Conversation:
    def __init__(self, page, f):
        self.page = page
        self.fixture = f
        self.sent = []
        self.drop = False
        self.lost = None
        self.path = f.path + '/messages'
        self.errors = []
        page.on('pageerror', lambda error: self.errors.append(str(error)))
        page.route('**/*', self.forward)
        page.goto('/?session=' + f.sid)

    def check_headers(self, headers):
        assert not {'x-workbench-access', 'x-provider-version', 'x-selected-agent'} & headers.keys()

    def forward(self, route):
        request = route.request
        if not request.url.startswith(self.fixture.c.url + '/'):
            return route.abort()
        if request.method == 'POST' and request.url.endswith(self.path):
            self.check_headers(request.headers)
            self.sent.append(request.post_data_json)
            if self.drop:
                self.drop = False
                response = route.fetch(max_retries=0, max_redirects=0)
                assert response.status == 201
                self.lost = response.json()
                return route.abort('connectionreset')
        route.continue_()

    def pick(self, r1=False):
        page, f = self.page, self.fixture
        history_item(page, f.base).locator('button.preview-card').click()
        focus = page.locator('.editor-pane[data-focused]')
        canvas = focus.locator('.model-canvas')
        expect(canvas).to_have_attribute('data-preview-id', f.base['id'])
        expect(focus.locator('.model-stage')).to_have_attribute('data-state', 'ready', timeout=15000)
        button(focus, '顶视图').click()
        button(page.get_by_role('toolbar', name='公共工具栏', exact=True), '标注').click()
        # R1 left top is at X9 in the 40 mm plate. PCB centre of view
        # projects to an off-centre point on the editable Board, not X20.
        rect = canvas.bounding_box()
        dx = -11 * min(rect['width'], rect['height']) / (40 * 1.55) if r1 else 0
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/annotations')) as event:
            canvas.click(position=dict(x=rect['width']/2 + dx, y=rect['height']/2))
        assert event.value.status == 201
        ref = event.value.json()['reference']
        entity = ('left/' if r1 else 'Board/') + f.site['reference']['element_id']
        assert ref == dict(preview_id=f.base['id'], kind='face', entity_id=entity), ref
        print('picked', ref)
        return ref

    def send(self, text, *, reply=None, source=None, lose=False):
        page, f = self.page, self.fixture
        page.get_by_role('textbox', name='对话草稿', exact=True).fill(text)
        label = '发送消息'
        if lose:
            self.drop = True
            button(page, label).click()
            label = '重试上次发送'
            expect(button(page, label)).to_be_enabled()
            assert self.lost
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith(self.path)) as event:
            button(page, label).click()
        response = event.value
        assert response.status == (200 if lose else 201), (response.status, response.text(), self.sent[-1])
        receipt = response.json()
        payload = self.sent[-1]
        assert payload['text'] == text and receipt.get('pcb_trial'), (payload, receipt, self.errors)
        assert payload['source_context'] == dict(base_preview_id=f.base['id'],
            source_commit_id=f.base['source_commit_id'], expected_input_revision=f.base['input_revision'])
        target = payload['pcb_trial']
        assert target['project_id'] == f.project and target['manifest_sha256'] == f.base['snapshot']['manifest_sha256']
        assert target.get('reply_to') == reply and target.get('origin') == source
        assert receipt['pcb_trial'].get('origin') == source and receipt['session_id'] == f.sid
        assert len(payload['attachments']) == (0 if reply or source else 1)
        if lose:
            assert self.sent[-2] == payload and self.lost == receipt
        rid = receipt['pcb_trial']['request_id']
        row = page.locator(f"article.sent-message#user-message-{f.sid}-{receipt['id']}")
        expect(row).to_have_count(1)
        expect(row.locator('.conversation-user')).to_have_text(text)
        view = state(f, rid)
        print('sent', text, rid, view['status'], view.get('reason'), view.get('missing'))
        return row, view

    def inspect(self, row, view, after, *, parent=None, r1=False):
        f, rid = self.fixture, view['request_id']
        meta = readback(f, rid, after, parent=parent, r1=r1)
        record = review(self.page, f, row, rid, after, meta=meta)
        proof = json.loads(read_trial_artifact(f.output, request_id=rid, name='provenance.json'))
        mark = proof['mark']
        before = parent['after_mm'] if parent else 10 if r1 else 20
        edge = view['lineage']
        assert edge == dict(root_id=f.base['id'], parent_id=parent['candidate_id'] if parent else f.base['id'],
                            before_mm=before, step_mm=after-before, after_mm=after, total_mm=after-(10 if r1 else 20))
        assert mark['root_version'] == f.tools._version
        assert mark['source_version'] == proof['parent'] and mark['origin'] == view.get('origin')
        assert mark['root_id'] == f.base['cad_identity']['preview_id']
        assert mark['parent_id'] == meta['parent']['identity']['preview_id']
        assert mark['selection']['reference']['preview_id'] == mark['parent_id']
        assert mark['selection']['reference']['geometry_sha256'] == meta['parent']['identity']['geometry_sha256']
        assert all(mark[k] == edge[k] for k in ('before_mm', 'after_mm', 'step_mm', 'total_mm'))
        assert all(mark['decision'][k] == view['decision'][k] for k in ('kind', 'op', 'driver_id', 'operand_mm'))
        root = mark['inspection']['anchor_mm']
        moved = mark['selection']['anchor_mm']
        assert abs(moved[0] - root[0] - (before-20 if parent else 0)) < 1e-6
        assert moved[1:] == root[1:]
        diff = json.loads(read_trial_artifact(f.output, request_id=rid, name='diff/diff.json'))
        assert diff['before'] == meta['parent']['identity'] and diff['after'] == meta['identity']
        affected = [part['part_id'] for part in diff['changes']]
        assert affected == (['left'] if r1 else ['Board', 'Panel'])
        record.update(manifest=meta['manifest_sha256'], lineage=edge, root_point=root, parent_point=moved,
                      parent_native=mark['parent_id'], changed=affected, operation=view['decision']['op'])
        print('verified model', rid, record['renderer'], edge)
        return meta, record


@contextmanager
def tab(browser, f, *, conversation=Conversation):
    page = browser.new_page(base_url=f.c.url, viewport=dict(width=1600, height=1000), service_workers='block')
    page.set_default_timeout(15000)
    try:
        chat = conversation(page, f)
        yield chat
        assert not chat.errors, chat.errors
    except Exception:
        print(page.locator('body').inner_text()[-1000:])
        raise
    finally:
        page.context.close()


def pillar(browser, args):
    with prepared(args, r1=True) as f, connected(f), tab(browser, f) as chat, \
            patch('cad_samples.freecad_pcb.archive.native', wraps=native) as builds:
        ref = chat.pick(r1=True)
        row, ask = chat.send('把选中的左方柱加高')
        assert ask['status'] == 'awaiting_input' and ask['missing'] == ['operand_mm']
        assert ask['decision'] == {'kind': 'ask', 'missing': ['operand_mm']}
        assert ask['question'] == '请补充选中左柱的加高量（毫米）。'
        expect(row).to_contain_text(ask['question'])
        assert builds.call_count == 0 and not f.output.exists()
        row, result = chat.send('1 毫米', reply=ask['request_id'])
        assert result['decision']['driver_id'] == 'Left.Height' and result['decision']['operand_mm'] == 1
        meta, record = chat.inspect(row, result, 11, r1=True)
        expect(row).to_contain_text('左柱高度 10 → 11 mm，顶面 Z 14 mm')
        expect(button(row, '从此候选续改')).to_have_count(0)
        # Submit an actual opposite top as a separate API annotation. An
        # R1 source alone does not authorize changing any other feature.
        index = json.loads((f.source / 'snapshot/geometry-index.json').read_bytes())
        right = next(face for face in index['faces'] if face['reference']['part_id'] == 'right'
                     and face['description']['centre_mm'] == [30, 12, 11])
        aid = f.c.annotate(f.base, {**ref, 'entity_id':'right/' + right['element_id']})['id']
        wrong = dict(id=aid, preview_id=f.base['id'],
                     source=dict(kind='annotation', annotation_id=aid, view=dict(point=[30,12,11])))
        f.c.reject('POST', chat.path, {**chat.sent[0], 'submission_id':str(uuid4()),
                   'attachments':[wrong]}, 'invalid_reference', 422)
        assert len(f.c.request('GET', chat.path)) == 2 and builds.call_count == 1
        unchanged(f)
        return dict(face=ref, wrong_face=422, question=ask['question'], candidate=record, added_mm3=meta['added_mm3'],
                    left_top_mm=meta['left_top_mm'], unchanged=['base', 'right'], native_builds=builds.call_count,
                    formal_counts=f.before)

def board(browser, args):
    with prepared(args) as f, patch('cad_samples.freecad_pcb.archive.native', wraps=native) as builds:
        with connected(f), tab(browser, f) as chat:
            ref = chat.pick()
            absolute = '把选中的控制板沿装配 X 负方向移动 4 毫米，' + ENVELOPE + '，' + GAP
            row, v16 = chat.send(absolute)
            p16, first = chat.inspect(row, v16, 16)
            assert builds.call_count == 1 and abs(first['root_point'][0] - 20) > 0.5
            previous = tree(f.output / p16['request_id'])
            button(row, '更正原版总量').click()
            sibling, v15 = chat.send('改成 5 毫米', reply=p16['request_id'])
            p15, direct = chat.inspect(sibling, v15, 15)
            assert v15['decision']['op'] == 'set' and builds.call_count == 2
            fixed = tree(f.output / p15['request_id'])
            # The newest candidate is X15. Select the earlier X16 deliberately.
            button(row, '从此候选续改').click()
            expect(chat.page.locator('[data-trial-origin]')).to_have_attribute('data-trial-origin', p16['request_id'])
            relative = '再沿装配 X 负方向移 1 mm'
            child, v = chat.send(relative, source=origin(p16), lose=True)
            p, step = chat.inspect(child, v, 15, parent=p16)
            assert v['decision']['op'] == 'add' and v['decision']['operand_mm'] == -1
            assert direct['downloads']['model.brep'] == step['downloads']['model.brep']
            assert p15['candidate_id'] != p['candidate_id'] and p15['manifest_sha256'] != p['manifest_sha256']
            assert step['root_point'] == first['root_point'] == direct['root_point']
            assert len(chat.sent) == 4 and builds.call_count == 3
            assert previous == tree(f.output / p16['request_id']) and fixed == tree(f.output / p15['request_id'])
            c = f.c
            # The direct parent must be a single receipt, never a mix of two.
            c.reject('POST', chat.path, follow(chat.sent[0], relative,
                     origin={**origin(p16), 'manifest_sha256': p15['manifest_sha256']}), 'stale_selection')
            c.reject('POST', chat.path, {**chat.sent[-1], 'pcb_trial': {
                **chat.sent[-1]['pcb_trial'], 'origin': origin(p15)}}, 'submission_conflict')
            assert c.request('POST', chat.path, chat.sent[-1]) == chat.lost
            assert len(c.request('GET', chat.path)) == 3 and builds.call_count == 3
            # Left on a screen is not an assembly axis. Retain the 6 mm,
            # ask only for direction and reject X10 before another build.
            replay_payload = chat.sent[-1]
            button(row, '从此候选续改').click()
            ask_row, ask = chat.send('再向左 6 mm', source=origin(p16))
            assert ask['missing'] == ['direction'] and ask['lineage']['before_mm'] == 16
            expect(ask_row).to_contain_text(ask['question'])
            rejected_row, rejected = chat.send('沿装配 X 负方向', reply=ask['request_id'], source=origin(p16))
            assert rejected['status'] == 'rejected' and rejected['reason'] == 'outside_driver_range'
            assert 'candidate' not in rejected and builds.call_count == 3
            expect(rejected_row).to_contain_text('超出可调范围')
            unchanged(f)
            hashes = files(c, p)
            print('two paths and replay passed', hashes['model.brep'])
        original = f.source.parent.rename(f.work / 'offline-producer')
        f.output.rename(f.work / 'offline-trials')
        assert not f.source.exists() and not f.output.exists()
        history = restore(browser, f, p, p15, hashes, replay_payload, chat.lost)
        assert tree(original / 'base') == f.original and builds.call_count == 3
        return dict(face=ref, x16=first, absolute=direct, relative=step, native_builds=builds.call_count,
                    replay='201 lost, 200 identical, no new CAD', unchanged_parents=True, mixed_origin=409,
                    direction_question=ask['question'], x10=rejected['reason'],
                    cold=history, formal_counts=f.before)

def restore(browser, f, child, direct, hashes, replay_payload, lost):
    c = f.c
    rid = child['request_id']
    url = f.path + '/pcb-trials/' + rid
    path = url + '/confirm'
    log = f.work / 'invocations.jsonl'
    observer = f.work / 'python-observer'
    observer.write_text(f"""#!{sys.executable}
import json, os, sys
with open({str(log)!r}, 'a') as stream:
    print(json.dumps(sys.argv[1:]), file=stream)
os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
""")
    observer.chmod(0o700)
    c.api_args = (*c.api_args[:-1], str(observer))
    with cold(f), tab(browser, f) as chat:
        page = chat.page
        session = c.request('GET', f.path)
        assert session['pcb_trial_history_available'] and 'pcb_trial_available' not in session
        assert session['current_preview_id'] == f.base['id']
        assert c.request('POST', chat.path, replay_payload) == lost
        assert state(f, rid)['candidate'] == child and files(c, child) == hashes
        row = page.locator(f"article.sent-message#user-message-{f.sid}-{lost['id']}")
        expect(row.locator('.conversation-user')).to_have_text(replay_payload['text'])
        expect(row).to_contain_text('续改来源 · 候选 X 16 mm')
        block = row.locator(f'[data-trial-request="{rid}"]')
        expect(button(block, '从此候选续改')).to_be_disabled()
        rendered = review(page, f, row, rid, 15, meta=child, focused=False)
        assert all(rendered['downloads'][k] == hashes[k] for k in rendered['downloads'])
        print('reopened after producer shutdown', rid)
        body = dict(project_id=f.project, candidate_id=child['candidate_id'],
                    manifest_sha256=child['manifest_sha256'], submission_id=str(uuid4()))
        c.reject('POST', path, {**body, 'candidate_id': direct['candidate_id']}, 'stale_selection')
        c.reject('POST', path.replace(f.sid, f.other), body, 'not_found', 404)
        c.reject('GET', child['artifacts'][0]['download_url'].replace(f.sid, f.other), None, 'not_found', 404)
        with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith(path)) as event:
            button(block, '确认此候选').click()
        confirmed = event.value
        assert confirmed.status == 201
        selection = confirmed.json()
        payload = confirmed.request.post_data_json
        assert payload == {**body, 'submission_id': payload['submission_id']}
        assert all(selection[k] == val for k, val in payload.items())
        assert selection['request_id'] == rid and selection['session_id'] == f.sid
        assert selection['status'] == 'confirmed' and selection['write_supported'] is False
        assert c.request('POST', path, payload) == selection
        expect(button(block, '已选定（私有）')).to_be_disabled()
        page.reload()
        expect(button(block, '已选定（私有）')).to_be_disabled()
        other = page.locator('[data-trial-request="' + direct['request_id'] + '"]')
        expect(button(other, '确认此候选')).to_be_enabled()
        assert state(f, rid)['confirmation'] == selection and state(f, direct['request_id'])['confirmation_required']
        with closing(sqlite3.connect(f'file:{c.data_dir}/state.sqlite3?mode=ro', uri=True)) as db:
            assert db.execute('SELECT request_id FROM pcb_trial_confirmations').fetchall() == [(rid,)]
            assert db.execute('SELECT count(*) FROM pcb_trial_artifacts').fetchone() == (12,)
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert files(c, child) == hashes and counts(c) == f.before and not chat.sent
        assert c.request('GET', f.path)['current_preview_id'] == f.base['id']
        assert c.request('GET', f.path + '/previews') == [f.base]
        print('private confirmation and reload passed', selection['confirmation_id'])
        # Force a genuinely different API preview of the same CAD identity.
        # No old selection may be used for a new confirmation or asset read.
        newer = rearchive(c, f.sid, f.base, f.snapshot)
        assert newer['id'] != f.base['id'] and newer['cad_identity'] == f.base['cad_identity']
        c.reject('GET', child['artifacts'][0]['download_url'], None, 'stale_selection')
        c.reject('POST', path, body, 'stale_selection')
        assert state(f, rid)['reason'] == 'stale_selection'
        expect(row).to_contain_text('原版或选区已失效', timeout=20000)
        expect(page.locator('[data-trial-request]')).to_have_count(0)
        assert counts(c) == {**f.before, 'attempts': 2, 'previews': 2}
    invocations = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(invocations) == 1 and '-c' in invocations[0] and 'import cadquery' in invocations[0][-1], invocations
    return dict(request_id=rid, candidate_id=child['candidate_id'], restored_hashes=hashes,
                new_cad=0, private_confirmations=1, confirmation_id=selection['confirmation_id'],
                confirmed_refresh=True, wrong_session=404, mixed_confirmation=409, stale_archive=409)

def verify(args):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=shutil.which('chromium'),
            args=['--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-dev-shm-usage',
                  '--no-proxy-server', '--disable-background-networking', '--disable-sync'])
        try:
            result = dict(chromium=browser.version, r1=pillar(browser, args), pcb=board(browser, args))
            print(json.dumps(result, ensure_ascii=False))
        finally:
            browser.close()


if __name__ == '__main__':
    verify(arguments(__doc__))

#!/usr/bin/env python3
"""Trace real mouse tab activation across existing workbench split panes."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from multipart_diff_consumer_browser import (
    ConsumerWorkbench, archive_pair, cad, file_hash, open_history_diff,
    ordinary_tab, record_network, write,
)

ROOT = Path(__file__).resolve().parents[1]

TRACE = r"""() => {
  const rect = node => { const r = node.getBoundingClientRect(); return {x:r.x,y:r.y,width:r.width,height:r.height}; };
  const panes = () => [...document.querySelectorAll('.editor-pane')].map((pane, group) => ({
    group, focused:pane.hasAttribute('data-focused'),
    active:pane.querySelector('[role=tab][aria-selected=true]')?.id,
    panel:pane.querySelector('[role=tabpanel]')?.id,
    preview:pane.querySelector('.model-canvas')?.getAttribute('data-preview-id'),
    diff:pane.querySelector('.model-canvas')?.getAttribute('data-diff-side'),
    scrollLeft:pane.querySelector('[role=tablist]')?.scrollLeft,
    toolbars:[...document.querySelectorAll('[role=toolbar]')].map(toolbar => ({label:toolbar.getAttribute('aria-label'),rect:rect(toolbar),visible:!!toolbar.getClientRects().length})),
    tabs:[...pane.querySelectorAll('[role=tab]')].map(tab => ({id:tab.id,selected:tab.getAttribute('aria-selected'),rect:rect(tab)}))
  }));
  window.tabTrace = [];
  window.tabSnapshot = panes;
  for (const type of ['pointerdown','pointerup','click','focusin','focusout']) {
    document.addEventListener(type, event => {
      const tab = event.target.closest?.('[role=tab]');
      const entry = {type,time:performance.now(),trusted:event.isTrusted,
        target:event.target.id || event.target.tagName,tab:tab?.id ?? null,
        x:event.clientX ?? null,y:event.clientY ?? null,phase:'capture',panes:panes()};
      window.tabTrace.push(entry);
      queueMicrotask(() => window.tabTrace.push({...entry,phase:'microtask',time:performance.now(),panes:panes()}));
      requestAnimationFrame(() => window.tabTrace.push({...entry,phase:'frame',time:performance.now(),panes:panes()}));
    }, true);
  }
}"""


def frame(page):
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")


def mouse_tab(page, tab_id, output, label):
    # Attribute selector keeps percent signs in IDs literal; no selector escaping guess.
    tab = page.locator(f'[role="tab"][id={json.dumps(tab_id)}]')
    expect(tab).to_have_count(1)
    initial = tab.evaluate("tab => ({rect:tab.getBoundingClientRect().toJSON(),strip:tab.closest('[role=tablist]').getBoundingClientRect().toJSON(),scrollLeft:tab.closest('[role=tablist]').scrollLeft})")
    r, strip = initial["rect"], initial["strip"]
    scrolled = r["x"] < strip["x"] or r["right"] > strip["right"]
    if scrolled:
        page.mouse.move(strip["x"] + strip["width"] / 2, strip["y"] + strip["height"] / 2)
        delta = r["x"] - strip["x"] - 2 if r["x"] < strip["x"] else r["right"] - strip["right"] + 2
        page.mouse.wheel(delta, 0)
        page.wait_for_function("id => {const t=document.getElementById(id),s=t.closest('[role=tablist]');const r=t.getBoundingClientRect(),v=s.getBoundingClientRect();return r.x>=v.x && r.right<=v.right}", arg=tab_id)
    current = tab.bounding_box()
    assert current and current["width"] > 0 and current["height"] > 0
    point = {"x": current["x"] + current["width"] / 2, "y": current["y"] + current["height"] / 2}
    hit = page.evaluate("point => document.elementFromPoint(point.x,point.y)?.closest('[role=tab]')?.id", point)
    assert hit == tab_id, (point, hit, tab_id)
    before = page.evaluate("window.tabSnapshot()")
    index = page.evaluate("window.tabTrace.length")
    page.screenshot(path=output / f"{label}-before.png", animations="disabled")
    page.mouse.click(**point, delay=50)
    frame(page)
    after = page.evaluate("window.tabSnapshot()")
    trace = page.evaluate("index => window.tabTrace.slice(index)", index)
    expected_group = next(pane["group"] for pane in before if any(t["id"] == tab_id for t in pane["tabs"]))
    selected = after[expected_group]["active"] == tab_id and after[expected_group]["focused"]
    evidence = {"label": label, "target_tab_id": tab_id, "expected_group": expected_group,
                "initial": initial, "physical_horizontal_wheel_used": scrolled,
                "before_click_tab_rect": current, "mouse": point, "hit_test": hit,
                "before": before, "after": after, "events": trace,
                "selected_target_in_expected_group": selected,
                "single_mouse_click": True, "mouse_down_up_delay_ms": 50}
    write(output / f"{label}.json", evidence)
    page.screenshot(path=output / f"{label}-after.png", animations="disabled")
    return evidence


def selected_mouse_tab(page, tab_id, output, label):
    evidence = mouse_tab(page, tab_id, output, label)
    assert evidence["selected_target_in_expected_group"], label
    clicks = [event for event in evidence["events"] if event["type"] == "click" and event["phase"] == "capture"]
    assert len(clicks) == 1 and clicks[0]["trusted"] and clicks[0]["tab"] == tab_id, clicks
    return evidence


def section_pane(page, tab_id):
    return page.locator(f'[role="tabpanel"][aria-labelledby={json.dumps(tab_id)}]')


def ordinary_section(page, preview, axes, z, output, label):
    focused = page.evaluate("window.tabSnapshot().find(pane => pane.focused)")
    assert focused["active"] == "tab-model-" + preview["id"]
    cad.choose(page, "剖面", "新建切面")
    editor = page.get_by_label("坐标与角度", exact=True)
    cad.button(editor, axes).click()
    editor.get_by_role("spinbutton", name="锚点 Z（mm）", exact=True).fill(str(z))
    cad.button(editor, "完成").click()
    with page.expect_response(lambda response: urlsplit(response.url).path == f"/v1/previews/{preview['id']}/cad-review"
                              and response.request.method == "POST" and response.request.post_data_json.get("operation") == "section") as pending:
        cad.choose(page, "剖面", "打开剖面")
    response = pending.value
    assert response.ok, (response.status, response.text())
    result = response.json()["result"]
    assert result["identity"] == preview["cad_identity"]
    tab_id = page.locator('.editor-pane[data-focused] [role="tab"][aria-selected="true"]').get_attribute("id")
    drawing = cad.drawing(section_pane(page, tab_id))
    expect(drawing).to_have_attribute("data-section-digest", result["brep"]["sha256"])
    assert drawing.get_attribute("data-comparison-id") is None
    write(output / f"{label}.json", {"source_group_before_tool": focused["group"], "source_preview": preview["id"],
          "request": response.request.post_data_json, "tab_id": tab_id,
          "identity": result["identity"], "brep_sha256": result["brep"]["sha256"]})
    return tab_id, result


def drag_tab_to_group(page, tab_id, group, output):
    tab = page.locator(f'[role="tab"][id={json.dumps(tab_id)}]')
    source = tab.bounding_box()
    target = page.locator('.editor-pane').nth(group).get_by_role('tablist').bounding_box()
    assert source and target
    start = [source['x'] + source['width']/2, source['y'] + source['height']/2]
    end = [target['x'] + target['width']/2, target['y'] + target['height']/2]
    before = page.evaluate('window.tabSnapshot()')
    page.mouse.move(*start)
    page.mouse.down()
    page.mouse.move(start[0] + 8, start[1] + 8, steps=3)
    page.mouse.move(*end, steps=12)
    page.mouse.up()
    frame(page)
    after = page.evaluate('window.tabSnapshot()')
    write(output / 'section-tab-drag.json', {'source_tab':tab_id,'target_group':group,'start':start,'end':end,'before':before,'after':after})
    assert after[group]['active'] == tab_id and any(t['id']==tab_id for t in after[group]['tabs'])


def dedicated_checks(page, base, candidate, output, events):
    a_tab, a_section = ordinary_section(page, base, 'XY', 2, output, 'ordinary-v1-section')
    drag_tab_to_group(page, a_tab, 0, output)
    b_model = ordinary_tab(page, candidate).get_attribute('id')
    selected_mouse_tab(page, b_model, output, 'select-v2-model')
    b_tab, b_section = ordinary_section(page, candidate, 'XZ', 0, output, 'ordinary-v2-section')
    selected_mouse_tab(page, a_tab, output, 'select-v1-section')
    a, b = section_pane(page, a_tab), section_pane(page, b_tab)
    a_drawing, b_drawing = cad.drawing(a), cad.drawing(b)
    for drawing, result in ((a_drawing, a_section), (b_drawing, b_section)):
        expect(drawing).to_have_attribute('data-section-digest', result['brep']['sha256'])
        expect(drawing).not_to_have_attribute('data-comparison-id', re.compile('.+'))
    cad.choose(page, '测量', '孔径')
    expect(a.get_by_text('点选剖面圆边', exact=True)).to_be_visible()
    expect(b.get_by_text('点选剖面圆边', exact=True)).to_have_count(0)
    expect(a_drawing).to_have_attribute('data-picking', 'true')
    expect(b_drawing).to_have_attribute('data-picking', 'false')
    cad.button(a, '翻转剖面观察方向').click()
    expect(a_drawing).to_have_attribute('data-observation-flipped', 'true')
    expect(b_drawing).to_have_attribute('data-observation-flipped', 'false')
    selected_mouse_tab(page, b_tab, output, 'select-v2-section')
    cad.choose(page, '测量', '两点距离')
    expect(b.get_by_text('依次点选两个位置', exact=True)).to_be_visible()
    expect(a.get_by_text('点选剖面圆边', exact=True)).to_be_visible()
    expect(a_drawing).to_have_attribute('data-section-digest', a_section['brep']['sha256'])
    expect(b_drawing).to_have_attribute('data-section-digest', b_section['brep']['sha256'])
    page.screenshot(path=output/'two-ordinary-sections.png',animations='disabled')

    # Hold one real archived-region response, then leave that tab for v2 before
    # delivery. There is no model generation and no fabricated response body.
    held, failed = {}, []
    region_path = f"/v1/previews/{candidate['id']}/artifacts/comparison/part-1/removed/model.glb"
    pattern = '**' + region_path
    def hold(route):
        response = route.fetch()
        assert response.ok
        held.update(route=route,response=response,body_sha256=sha256_bytes(response.body()),url=route.request.url)
    def request_failed(request):
        if urlsplit(request.url).path == region_path:
            failed.append({'path':region_path,'failure':request.failure})
    page.on('requestfailed',request_failed)
    page.route(pattern,hold)
    diff_tab = page.locator('[role="tab"]').filter(has_text='变更 · 删除').get_attribute('id')
    selected_mouse_tab(page,diff_tab,output,'open-delayed-region')
    deadline=time.monotonic()+10
    while not held and time.monotonic()<deadline:
        page.wait_for_timeout(50)
    assert held, 'Archived region request was not observed'
    selected_mouse_tab(page,b_model,output,'leave-delayed-region-for-v2')
    model=cad.focused(page).locator('.model-canvas')
    expect(model).to_have_attribute('data-preview-id',candidate['id'])
    before_delivery=page.evaluate('window.tabSnapshot()')
    delivery_error=None
    try:
        held['route'].fulfill(response=held['response'])
    except Exception as error:
        delivery_error=str(error)
        assert 'closed' in delivery_error.lower() or 'handled' in delivery_error.lower() or failed, delivery_error
    frame(page)
    expect(ordinary_tab(page,candidate)).to_have_attribute('aria-selected','true')
    expect(model).to_have_attribute('data-preview-id',candidate['id'])
    expect(model).not_to_have_attribute('data-diff-side','removed')
    expect(model).not_to_have_attribute('data-diff-side','added')
    expect(cad.focused(page).locator('[data-comparison-id]')).to_have_count(0)
    expect(b_drawing).to_have_attribute('data-section-digest',b_section['brep']['sha256'])
    page.unroute(pattern,hold)
    delayed={'held_path':region_path,'real_response_sha256':held['body_sha256'],
             'before_delivery':before_delivery,'after_delivery':page.evaluate('window.tabSnapshot()'),
             'request_failed_events':failed,'delivery_error':delivery_error,
             'v2_model_and_v2_section_unpolluted':True}
    write(output/'delayed-region.json',delayed)
    page.screenshot(path=output/'delayed-region-isolated.png',animations='disabled')
    return {'ordinary_sections':{'v1':{'tab':a_tab,'digest':a_section['brep']['sha256'],'plane':a_section['plane']},
                                 'v2':{'tab':b_tab,'digest':b_section['brep']['sha256'],'plane':b_section['plane']}},
            'group_scoped_measurement_tools_and_flip':True,'late_region':delayed}


def sha256_bytes(data):
    from hashlib import sha256
    return sha256(data).hexdigest()


def setup_split(page, base, candidate):
    panel = open_history_diff(page, base, candidate)
    cad.choose(page, "添加控件", "零件树")
    panel.get_by_role("button", name=re.compile(r"删除\s*66\.759 mm³")).click()
    expect(cad.focused(page).locator(".model-canvas")).to_have_attribute("data-diff-side", "removed")
    cad.button(panel, "并排精确剖面").click()
    for name in ("基准剖面", "候选剖面"):
        expect(cad.drawing(page.get_by_role("region", name=name, exact=True))).to_be_visible()
    expect(page.locator(".editor-pane")).to_have_count(2)
    return panel


def main():
    os.environ.pop("OPENAI_API_KEY", None)
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("archives", "bin-dir", "web-dir", "output"):
        parser.add_argument("--" + argument, type=Path, required=True)
    parser.add_argument("--cad-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--baseline-only", action="store_true")
    args = parser.parse_args()
    for name in ("archives", "bin_dir", "web_dir", "output", "cad_python"):
        setattr(args, name, getattr(args, name).resolve())
    args.output.mkdir(parents=True, exist_ok=False)
    expect.set_options(timeout=25_000)
    result = {"status": "running", "scope": "One real mouse cross-pane tab click; frozen multipart archives; no CAD generation or slicing"}
    events, sections, errors, external = [], [], [], []
    deploy = browser = context = page = None
    try:
        with TemporaryDirectory(prefix="marker-split-focus-") as directory, sync_playwright() as pw:
            temporary = Path(directory)
            deploy = ConsumerWorkbench(temporary / "data", args.output, args)
            try:
                url = deploy.start("api")
                sid, base, candidate = archive_pair(url, deploy.data, args.archives / "before", args.archives / "after")
                result.update(session_id=sid, before_preview_id=base["id"], after_preview_id=candidate["id"],
                              source_commit_ids=[base.get("source_commit_id"),candidate.get("source_commit_id")])
                browser = pw.chromium.launch(executable_path=args.chromium, env={**os.environ}, args=[
                    "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
                    "--no-proxy-server", "--disable-background-networking", "--disable-component-update", "--disable-sync"])
                context = browser.new_context(base_url=url, viewport={"width":1700,"height":1000})
                def local_only(route):
                    if urlsplit(route.request.url).netloc != urlsplit(url).netloc:
                        external.append(route.request.url)
                        route.abort()
                    else:
                        route.continue_()
                context.route("**/*",local_only)
                page=context.new_page()
                page.on("pageerror",lambda error:errors.append(str(error)))
                record_network(page,events,sections)
                page.goto(f"/?session={sid}")
                setup_split(page,base,candidate)
                page.evaluate(TRACE)
                target=ordinary_tab(page,base).get_attribute("id")
                click=mouse_tab(page,target,args.output,"cross-pane-v1")
                result.update(chromium=browser.version,click=click)
                assert click["selected_target_in_expected_group"], "Single mouse click did not activate its visible target tab in the target pane"
                if not args.baseline_only:
                    result.update(dedicated_checks(page,base,candidate,args.output,events))
                assert not errors and not external
                assert not any(event['status']==503 for event in events), events
                result["status"]="passed"
            finally:
                try:
                    if context is not None:context.close()
                    if browser is not None:browser.close()
                finally:
                    deploy.stop()
        result["temporary_database_removed"]=not temporary.exists()
    except BaseException as error:
        result.update(status="failed",error=repr(error))
        raise
    finally:
        result.update(all_test_services_stopped=deploy is None or deploy.stopped,
                      chromium_closed=browser is None or not browser.is_connected(),
                      page_errors=errors,external_requests_blocked=external,
                      git_head=subprocess.check_output(["git","rev-parse","HEAD"],cwd=ROOT,text=True).strip(),
                      harness_sha256=file_hash(Path(__file__)),web_index_sha256=file_hash(args.web_dir/"index.html"))
        result['temporary_database_removed']='temporary' not in locals() or not temporary.exists()
        write(args.output/"network.json",events)
        write(args.output/"report.json",result)
    print(json.dumps({"status":result["status"],"report":str(args.output/"report.json")}))


if __name__=="__main__":main()

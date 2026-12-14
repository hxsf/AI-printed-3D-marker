#!/usr/bin/env python3
"""Drag live cuts on the public A/B fixtures with CAD requests offline, then verify exact picks."""
import argparse
from importlib import import_module
import json
import math
from pathlib import Path
import re
from statistics import median

from playwright.sync_api import expect, sync_playwright

cad = import_module("check-cad-review")
measure = import_module("check-measurement-toolbar")
button, choose = cad.button, cad.choose


def make_cut(page, z):
    choose(page, "剖面", "新建切面")
    editor = page.get_by_label("坐标与角度")
    button(editor, "XY").click()
    for axis, value in zip("XYZ", (0, 0, z), strict=True):
        cad.field(editor, f"锚点 {axis}（mm）", value)
    button(editor, "完成").click()
    choose(page, "剖面", "打开剖面")


def drag_sample(page, panel, blocked):
    slider = panel.get_by_label("倾角滑块")
    # Passive DOM instrumentation only. The rAF callback is an opportunity to
    # paint, not a promise that the pixels have reached the physical monitor.
    observer = slider.evaluate_handle("""slider => {
        const root = slider.closest('.section-stage')
        const records = []
        function input() { records.push({start: performance.now(), angle: slider.valueAsNumber}) }
        slider.addEventListener('input', input, true)
        const observer = new MutationObserver(() => {
            const r = records.at(-1)
            const svg = root.querySelector('[data-mesh-segments]')
            if (!r || r.dom !== undefined || !svg) return
            r.dom = performance.now() - r.start
            r.revision = Number(svg.dataset.sectionRevision)
            r.segments = Number(svg.dataset.meshSegments)
            requestAnimationFrame(() => { r.frame = performance.now() - r.start })
        })
        observer.observe(root, {subtree: true, attributes: true, attributeFilter: ['d']})
        return () => {
            observer.disconnect()
            slider.removeEventListener('input', input, true)
            return records
        }
    }""")
    box = slider.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 12, y, steps=12)
    page.mouse.move(x - 12, y, steps=24)
    # Keep the pointer down longer than the CAD debounce interval.
    page.wait_for_timeout(340)
    assert len(blocked) == 1, blocked
    with page.expect_request(cad.CAD_ROUTE):
        page.mouse.up()
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => resolve()))")
    rows = observer.evaluate("finish => finish()")
    observer.dispose()
    assert len(rows) >= 24 and all("frame" in r and r["segments"] for r in rows), rows
    revisions = [r["revision"] for r in rows]
    assert revisions == sorted(set(revisions)), rows
    summary = {"inputs": len(rows), "queries_while_dragging": 0}
    for key in ("dom", "frame"):
        samples = sorted(r[key] for r in rows)
        summary[key + "_ms"] = {"median": median(samples), "p95": samples[math.ceil(len(samples)*0.95)-1],
                                "max": max(samples)}
    return summary, rows


def rough_view(panel):
    svg = panel.get_by_label("GLB 网格粗剖预览", exact=True)
    expect(svg).to_be_visible()
    expect(svg).to_have_attribute("data-picking", "false")
    assert not svg.get_attribute("data-section-digest")
    expect(svg.locator("polyline, .section-edge-hit, text, pattern")).to_have_count(0)
    expect(cad.drawing(panel)).to_have_count(0)
    return svg


def coordinates(svg):
    path = svg.locator("path").get_attribute("d")
    assert path and path.count("M") == path.count("L") == int(svg.get_attribute("data-mesh-segments"))
    return [[float(v) for v in re.split("[,L]", segment)] for segment in path.split("M")[1:]]


def radial_errors(segments, x, y, radius):
    errors = []
    for a, b, c, d in segments:
        r0, r1 = math.hypot(a-x, b+y), math.hypot(c-x, d+y)
        if max(r0, r1) < radius + 0.2:
            errors.extend((abs(r0-radius), abs(r1-radius), abs(math.hypot((a+c)/2-x, (b+d)/2+y)-radius)))
    assert len(errors) > 24 and max(errors) < 0.05, (len(errors), max(errors, default=None))
    return max(errors)


def check(page, output, label, z=5.1):
    panel = cad.focused(page)
    preview = panel.locator(".model-canvas").get_attribute("data-preview-id")
    blocked = []

    def offline(route):
        blocked.append(route.request.post_data_json)
        route.abort("internetdisconnected")

    page.route(cad.CAD_ROUTE, offline, times=2)
    with page.expect_request(cad.CAD_ROUTE):
        make_cut(page, z)
    svg = rough_view(panel)
    expect(svg).to_have_attribute("data-preview-id", preview)
    initial = coordinates(svg)
    cut = svg.get_attribute("data-section-id")
    assert blocked and blocked[0]["section_id"] == cut
    page.screenshot(path=output / f"{label}-mesh.png")
    expect(panel.get_by_text("无法读取精确剖面", exact=True)).to_be_visible()
    choose(page, "测量", "孔径")
    svg.click()
    expect(panel.get_by_label("测量读数")).to_have_count(0)
    choose(page, "标注", "轮廓")
    svg.click()
    expect(page.get_by_label("标注附件", exact=True).get_by_role("checkbox")).to_have_count(0)
    expect(page.get_by_role("dialog")).to_have_count(0)
    stats, rows = drag_sample(page, panel, blocked)
    (output / f"{label}-frames.json").write_text(json.dumps(rows, indent=2))
    print(label, "blocked", stats, flush=True)
    assert coordinates(svg) != initial
    latest = rows[-1]["revision"]
    expect(svg).to_have_attribute("data-section-revision", str(latest))
    assert len(blocked) == 2 and blocked[-1]["revision"] == latest
    expect(cad.drawing(panel)).to_have_count(0)
    cad.field(panel, "法向偏移（mm）", 100)
    expect(panel.get_by_text("网格未见交线，等待精确剖面…")).to_be_visible()
    expect(svg).to_have_count(0)
    cad.field(panel, "倾角（°）", 0)
    result = cad.response_to(page, "section", lambda: cad.field(panel, "法向偏移（mm）", 0))
    drawing = cad.drawing(panel)
    expect(drawing).to_have_attribute("data-section-digest", result["brep"]["sha256"])
    expect(drawing).to_have_attribute("data-section-revision", str(result["revision"]))
    expect(svg).to_have_count(0)
    assert result["section_id"] == cut and result["revision"] > latest
    assert blocked and all(body["section_id"] == cut for body in blocked)
    report = dict(stats, blocked=len(blocked), preview=preview, section=cut, revision=result["revision"],
                  brep=result["brep"]["sha256"], segments=len(initial))
    return report, result, initial


def public_pair(page, url, output):
    assets, reports = [], {}
    page.on("request", lambda r: assets.append(r.url) if r.url.endswith(("/model.glb", "/geometry-index.json")) else None)
    page.goto(url)
    for label, source, diameter in [("A", cad.A, 5.2), ("B", cad.B, 7)]:
        if label == "B":
            cad.focus_model(page, cad.A)
            button(page, f"打开预览 {source}").click()
        cad.focus_model(page, source)
        report, result, initial = check(page, output, label)
        edge = measure.section_hole(result, "CIRCLE")
        choose(page, "测量", "孔径")
        page.mouse.click(*measure.section_xy(page, result, edge))
        readout = cad.focused(page).get_by_label("测量读数")
        expect(readout).to_contain_text(f"Ø{diameter:.2f} mm")
        report["readout"] = readout.inner_text()
        report["max_sample_radial_error_mm"] = radial_errors(initial, 18, 18, diameter/2)
        page.screenshot(path=output / f"{label}-exact.png")
        reports[label] = report
        print(label, report, flush=True)
    assert reports["A"]["preview"] != reports["B"]["preview"]
    assert reports["A"]["brep"] != reports["B"]["brep"]
    assert len(assets) == len(set(assets)) == 4, assets
    return dict(reports, assets=assets)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:3000/")
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(exist_ok=True, parents=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=args.chromium, args=[
            "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage"])
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(15000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        report = public_pair(page, args.url, args.output)
        assert not errors, errors
        report["chromium"] = browser.version
        (args.output / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
        browser.close()


if __name__ == "__main__":
    main()

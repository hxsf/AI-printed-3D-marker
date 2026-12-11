#!/usr/bin/env python3
"""Read frozen multipart comparison reports through the real Chromium workbench.

This consumer never generates CAD. It imports existing public archives into a
fresh API database, uses the built Web assets, and closes every local service.
"""
import argparse
from hashlib import sha256
from importlib import import_module
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "web/scripts"))
from multipart_source_release_workbench import LoopbackWorkbench
from single_host_deployment import Deployment, record_web_crypto

cad = import_module("check-cad-review")
seed = import_module("seed-multipart")
REPORT = "comparison/parts.json"


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


class ConsumerWorkbench(LoopbackWorkbench):
    """Reuse the existing same-origin server without Bambu or Agent settings."""

    def __init__(self, data, output, args):
        Deployment.__init__(self, data, output, [args.bin_dir / "marker-api", "--data-dir", data,
            "--bind", "127.0.0.1:0", "--cad-python", args.cad_python])
        self.env.pop("OPENAI_API_KEY", None)
        self.env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(ROOT),
                        OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
        self.web_dir, self.front, self.stopped = args.web_dir, None, False

    def stop(self):
        try:
            if self.front is not None:
                self.front.shutdown()
                self.thread.join(timeout=10)
                self.front.server_close()
                assert not self.thread.is_alive(), "Loopback server did not stop"
                self.front = None
        finally:
            process = self.process
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
            self.stopped = process is None or process.poll() is not None
            self.process, self.url = None, None


def report_variant(source, target, mode):
    """Change only test report metadata and its declared archive digest."""
    shutil.copytree(source, target)
    report_path = target / REPORT
    report = json.loads(report_path.read_bytes())
    if mode == "unpaired":
        for row in report["parts"]:
            if row["part_id"] == "bored-plate":
                row.update(pairing_status="unpaired", classification="unpaired",
                           shape_changed=None, placement_changed=None, reason="placement-unavailable",
                           regions={"removed": None, "added": None},
                           before_local_to_world_mm=[[int(r == c) for c in range(4)] for r in range(4)],
                           after_local_to_world_mm=[[int(r == c) for c in range(4)] for r in range(4)])
        report["artifacts"] = {}
    elif mode == "bad-binding":
        report["before"]["geometry_sha256"] = "0" * 64
    else:
        raise ValueError(mode)
    write(report_path, report)
    manifest_path = target / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["artifacts"][REPORT] = {"sha256": file_hash(report_path), "bytes": report_path.stat().st_size}
    write(manifest_path, manifest)
    return target


def legacy_pair(fixture, target):
    """Package already-stored v1 diff files with the already-stored candidate."""
    target.mkdir()
    before, after = target / "before", target / "after"
    shutil.copytree(fixture / "a-countersink", before)
    shutil.copytree(fixture / "b-counterbore", after)
    for archive in (before, after):
        shutil.copytree(fixture / "source", archive / "source")
    shutil.copytree(fixture / "diff", after / "diff")
    manifest_path = after / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    for file in sorted((after / "diff").rglob("*")):
        if file.is_file():
            manifest["artifacts"][str(file.relative_to(after))] = {"sha256": file_hash(file), "bytes": file.stat().st_size}
    write(manifest_path, manifest)
    return before, after


def archive_pair(url, data, before, after):
    sid, base = seed.archive(url, seed.prepare(before, before / "source"))
    _, candidate = seed.archive(url, seed.prepare(after, after / "source"), sid, base["id"])
    write(data / "workbench-sessions.json", {"project": "已归档 CAD 比对验收",
          "sessions": [{"id": sid, "name": "冻结版本", "fixtureReplay": True}]})
    return sid, base, candidate


def record_network(page, events, sections):
    def received(response):
        path = urlsplit(response.url).path
        if not path.startswith("/v1/"):
            return
        row = {"method": response.request.method, "path": path, "status": response.status}
        if response.headers.get("etag"):
            row["etag"] = response.headers["etag"]
        if path.endswith("/cad-review") and response.request.method == "POST":
            row["request"] = response.request.post_data_json
            if response.ok:
                result = response.json()["result"]
                sections.append({"path": path, "request": row["request"], "result": result})
                row["result"] = {key: result.get(key) for key in
                                 ("schema", "identity", "section_id", "revision", "status", "comparison", "plane")}
                row["result"]["brep_sha256"] = (result.get("brep") or {}).get("sha256")
                row["result"]["edge_count"] = len(result.get("edges", []))
        events.append(row)
    page.on("response", received)


def ordinary_tab(page, preview):
    part, version = preview["cad_identity"]["part_id"], preview["cad_identity"]["version"]
    part = "风扇座" if part == "fan-seat" else part
    version = {"a-countersink": "初版 · 沉头孔", "b-counterbore": "修订版 · 平底沉孔"}.get(version, version)
    return page.get_by_role("tab", name=f"模型 · {part} · {version}", exact=True)


def preview_name(preview):
    version = preview["cad_identity"]["version"]
    return {"a-countersink": "初版 · 沉头孔", "b-counterbore": "修订版 · 平底沉孔"}.get(version, version)


def open_history_diff(page, base, candidate):
    cad.button(page, "打开预览 " + preview_name(base)).click()
    expect(cad.focused(page).locator(".model-stage")).to_have_attribute("data-state", "ready")
    cad.button(page, "打开预览 " + preview_name(candidate)).click()
    ordinary_tab(page, candidate).click()
    expect(cad.focused(page).locator(".model-stage")).to_have_attribute("data-state", "ready")
    cad.choose(page, "添加控件", "变更审查")
    return page.get_by_role("region", name="变更审查", exact=True)


def assert_original_clear(page, base, panel):
    # Re-enter through the same history control, independent of split-pane tab
    # strip scrolling, and prove that the ordinary model became selected.
    cad.button(page, "打开预览 " + preview_name(base)).click()
    expect(ordinary_tab(page, base)).to_have_attribute("aria-selected", "true")
    expect(cad.focused(page).locator(".model-stage")).to_have_attribute("data-state", "ready")
    canvas = cad.focused(page).locator(".model-canvas")
    expect(canvas).to_have_attribute("data-preview-id", base["id"])
    expect(canvas).not_to_have_attribute("data-diff-side", "removed")
    expect(canvas).not_to_have_attribute("data-diff-side", "added")
    expect(cad.focused(page).get_by_text("已显示归档 CAD 变更", exact=True)).to_have_count(0)
    expect(cad.focused(page).locator("[data-comparison-id]")).to_have_count(0)
    expect(cad.focused(page).locator("[data-comparison-region-digest]")).to_have_count(0)
    expect(panel.get_by_text("此版本没有基准预览", exact=True)).to_be_visible()
    expect(panel.locator(".diff-change")).to_have_count(0)


def positive(page, panel, base, candidate, after, output, sections):
    report_path = after / REPORT
    report = json.loads(report_path.read_bytes())
    region = next(row for row in report["parts"] if row["part_id"] == "bored-plate")["regions"]["removed"]
    expect(panel.locator(".diff-change strong")).to_have_text(["修改 · bored-plate"])
    expect(panel.get_by_text(re.compile("pose-block"))).to_have_count(0)
    expect(panel.get_by_role("button", name=re.compile("新增"))).to_have_count(0)
    cad.choose(page, "添加控件", "零件树")
    parts = page.get_by_role("region", name="零件树", exact=True)
    expect(cad.button(parts, "pose-block")).to_be_visible()
    expect(cad.button(parts, "bored-plate")).to_be_visible()
    removal = panel.get_by_role("button", name=re.compile(r"删除\s*66\.759 mm³"))
    path = f"/v1/previews/{candidate['id']}/artifacts/comparison/{region['glb']}"
    with page.expect_response(lambda response: urlsplit(response.url).path == path and response.ok):
        removal.click()
    canvas = cad.focused(page).locator(".model-canvas")
    expect(canvas).to_have_attribute("data-preview-id", base["id"])
    expect(canvas).to_have_attribute("data-diff-side", "removed")
    assert int(canvas.get_attribute("data-diff-meshes")) > 0
    page.wait_for_function("hashes => hashes.every(hash => window.archiveDigests.includes(hash))", arg=[
        file_hash(report_path), report["artifacts"][region["glb"]]["sha256"]])
    page.screenshot(path=output / "removed-hole.png", animations="disabled")

    fault = {}
    route_pattern = f"**/v1/previews/{candidate['id']}/cad-review"
    def wrong_binding_once(route):
        body = route.request.post_data_json if route.request.method == "POST" else {}
        if body.get("operation") == "comparison_section" and not fault:
            response = route.fetch()
            payload = response.json()
            if not response.ok:
                write(output / "unexpected-comparison-response.json", {"status": response.status, "body": payload})
                route.fulfill(response=response)
                return
            assert payload["result"]["comparison"]["region_sha256"] == report["artifacts"][region["brep"]]["sha256"]
            fault.update(original_binding=payload["result"]["comparison"].copy(), injected_region_sha256="0" * 64)
            payload["result"]["comparison"]["region_sha256"] = fault["injected_region_sha256"]
            route.fulfill(response=response, json=payload)
        else:
            route.continue_()
    page.route(route_pattern, wrong_binding_once)
    cad.button(panel, "并排精确剖面").click()
    old, new = (page.get_by_role("region", name=name, exact=True) for name in ("基准剖面", "候选剖面"))
    for scope in (old, new):
        expect(scope.get_by_text("返回的差异剖面与当前归档区域不一致", exact=True)).to_be_visible()
        expect(cad.drawing(scope)).to_have_count(0)
        expect(scope.locator("[data-comparison-id]")).to_have_count(0)
    assert fault
    assert not any(row["request"]["operation"] == "section" for row in sections), "Full-model sections started before a valid region binding"
    page.screenshot(path=output / "wrong-section-binding-blocked.png", animations="disabled")
    cad.button(old, "重试").click()
    drawings = [cad.drawing(scope) for scope in (old, new)]
    for drawing in drawings:
        expect(drawing).to_be_visible()
        expect(drawing).to_have_attribute("data-comparison-id", report["comparison_id"])
        expect(drawing).to_have_attribute("data-comparison-report-digest", file_hash(report_path))
        expect(drawing).to_have_attribute("data-comparison-region-digest", report["artifacts"][region["brep"]]["sha256"])
    full = [row for row in sections if row["request"]["operation"] == "section"]
    shared = [row for row in sections if row["request"]["operation"] == "comparison_section"
              and row["result"]["comparison"]["region_sha256"] != fault["injected_region_sha256"]]
    assert len(full) == 2 and len(shared) == 1, sections
    assert sections.index(shared[0]) < min(sections.index(row) for row in full)
    assert all(row["request"] == full[0]["request"] for row in full)
    assert {row["path"] for row in full} == {f"/v1/previews/{p['id']}/cad-review" for p in (base, candidate)}
    result = shared[0]["result"]
    binding = {"comparison_id": report["comparison_id"], "part_id": "bored-plate", "side": "removed",
               "report_sha256": file_hash(report_path), "region_sha256": report["artifacts"][region["brep"]]["sha256"],
               "before": report["before"], "after": report["after"]}
    assert result["comparison"] == binding
    assert shared[0]["path"] == f"/v1/previews/{candidate['id']}/cad-review"
    for key in ("origin_mm", "normal"):
        assert shared[0]["request"][key] == full[0]["request"][key]
    for key in ("comparison_id", "part_id", "side"):
        assert shared[0]["request"][key] == binding[key]
    viewboxes = [drawing.get_attribute("viewBox") for drawing in drawings]
    assert viewboxes[0] == viewboxes[1]
    x, y, width, height = map(float, viewboxes[0].split())
    # Rendered SVG uses the cut's X-right/Z-up frame. The kernel may return a
    # different in-plane basis, so compare world points rather than raw UV signs.
    frame = result["plane"]
    points = [[frame["origin"][axis] + u * frame["horizontal_axis"][axis] + v * frame["vertical_axis"][axis]
               for axis in range(3)] for edge in result["edges"] for u, v in edge["display_polyline_uv_mm"]]
    assert points and 0 < width < 25 and 0 < height < 20, viewboxes
    assert all(x <= point[0] <= x + width and y <= -point[2] <= y + height for point in points)
    assert abs(x + width / 2 - 20) < 1e-6, "Section view must focus the returned hole region, not the assembly"
    page.screenshot(path=output / "paired-hole-sections.png", animations="disabled")
    page.unroute(route_pattern, wrong_binding_once)
    assert_original_clear(page, base, panel)
    page.screenshot(path=output / "original-without-highlight.png", animations="disabled")
    return {"report_sha256": file_hash(report_path), "only_shape_change_part": "bored-plate",
            "placement_only_part_omitted": "pose-block", "removed_region_sha256": report["artifacts"][region["glb"]]["sha256"],
            "original_parts_tree": ["bored-plate", "pose-block"],
            "shared_region_section_binding": binding, "section_viewboxes": viewboxes,
            "section_requests": [row["request"] for row in sections], "highlight_did_not_leak": True,
            "full_sections_waited_for_region_binding": True,
            "wrong_section_binding_blocked_both_panes_then_retried": fault}


def blocked(page, panel, base, candidate, after, output, mode, events):
    page.wait_for_function("hash => window.archiveDigests.includes(hash)", arg=file_hash(after / REPORT))
    if mode == "bad-binding":
        expect(panel.get_by_role("alert")).to_contain_text("无法读取归档差异")
    else:
        expect(panel.get_by_text("此版本没有可核对的归档差异", exact=True)).to_be_visible()
        expect(panel.get_by_text("CAD 内核未检出实体变化", exact=True)).to_have_count(0)
    expect(panel.locator(".diff-change")).to_have_count(0)
    expect(panel.get_by_role("button", name="并排精确剖面", exact=True)).to_have_count(0)
    expect(cad.focused(page).locator(".model-canvas")).not_to_have_attribute("data-diff-side", "removed")
    assert not any("/artifacts/comparison/part-" in row["path"] or row["path"].endswith("/cad-review") for row in events)
    page.screenshot(path=output / f"{mode}-blocked.png", animations="disabled")
    assert_original_clear(page, base, panel)
    return {"report_sha256": file_hash(after / REPORT), "synthetic_report_only": True,
            "archive_hash_valid": True, "no_change_controls_or_region_download": True,
            "no_cad_queries": True, "highlight_did_not_leak": True}


def legacy(page, panel, base, candidate, after, output, events):
    report = json.loads((after / "diff/diff.json").read_bytes())
    region = report["changes"][0]["regions"]["removed"]
    expect(panel.locator(".diff-change strong")).to_have_text(["修改 · 风扇座"])
    item = panel.get_by_role("button", name=re.compile(r"删除\s*29\.518 mm³"))
    item.click()
    canvas = cad.focused(page).locator(".model-canvas")
    expect(canvas).to_have_attribute("data-preview-id", base["id"])
    expect(canvas).to_have_attribute("data-diff-side", "removed")
    assert int(canvas.get_attribute("data-diff-meshes")) > 0
    assert not any(row["path"].endswith("/cad-review") for row in events)
    page.screenshot(path=output / "legacy-v1-diff.png", animations="disabled")
    assert_original_clear(page, base, panel)
    return {"schema": report["schema"], "region_sha256": report["artifacts"][region["glb"]]["sha256"],
            "legacy_region_loaded": True, "no_legacy_cad_execution": True, "highlight_did_not_leak": True}


def check(browser, args, temporary, before, after, mode):
    output = args.output / mode
    output.mkdir()
    deploy = ConsumerWorkbench(temporary / (mode + "-db"), output, args)
    context = page = None
    events, sections, errors, external = [], [], [], []
    result = {"status": "running", "mode": mode}
    try:
        url = deploy.start("api")
        sid, base, candidate = archive_pair(url, deploy.data, before, after)
        context = browser.new_context(base_url=url, viewport={"width": 1700, "height": 1000})
        record_web_crypto(context)
        def allow_local(route):
            requested = urlsplit(route.request.url)
            if requested.scheme in ("http", "https") and requested.netloc != urlsplit(url).netloc:
                external.append(route.request.url)
                route.abort()
            else:
                route.continue_()
        context.route("**/*", allow_local)
        page = context.new_page()
        page.set_default_timeout(25_000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        record_network(page, events, sections)
        page.goto(f"/?session={sid}")
        panel = open_history_diff(page, base, candidate)
        if mode == "positive":
            outcome = positive(page, panel, base, candidate, after, output, sections)
        elif mode == "legacy":
            outcome = legacy(page, panel, base, candidate, after, output, events)
        else:
            outcome = blocked(page, panel, base, candidate, after, output, mode, events)
        assert not errors, errors
        assert not external, external
        assert not any(row["status"] == 503 for row in events), events
        result.update(status="passed", session_id=sid, base_preview_id=base["id"], candidate_preview_id=candidate["id"],
                      base_source_commit_id=base.get("source_commit_id"), candidate_source_commit_id=candidate.get("source_commit_id"),
                      **outcome)
        return result
    except BaseException as error:
        result.update(status="failed", error=repr(error))
        if page is not None:
            try:
                page.screenshot(path=output / "failure.png", animations="disabled")
                (output / "failure.html").write_text(page.content())
            except Exception:
                pass
        raise
    finally:
        try:
            if context is not None:
                context.close()
        finally:
            deploy.stop()
        result.update(all_test_services_stopped=deploy.stopped, browser_page_closed=page is None or page.is_closed(),
                      external_requests_blocked=external, page_errors=errors)
        write(output / "network.json", events)
        write(output / "result.json", result)


def main():
    os.environ.pop("OPENAI_API_KEY", None)
    sys.dont_write_bytecode = True
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("archives", "bin-dir", "web-dir", "output"):
        parser.add_argument("--" + argument, type=Path, required=True)
    parser.add_argument("--legacy-fixture", type=Path, default=ROOT / "artifacts/cad-sample")
    parser.add_argument("--cad-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--chromium", default="/usr/bin/chromium")
    parser.add_argument("--case", action="append", choices=("positive", "unpaired", "bad-binding", "legacy"))
    args = parser.parse_args()
    for name in ("archives", "bin_dir", "web_dir", "output", "legacy_fixture", "cad_python"):
        setattr(args, name, getattr(args, name).resolve())
    assert (args.web_dir / "index.html").is_file(), "Build the existing frontend before running this harness"
    args.output.mkdir(parents=True, exist_ok=False)
    expect.set_options(timeout=25_000)
    outcome = {"status": "running", "scope": "Existing Web Diff consumer, archived public CAD and local Rust API only",
               "cad_generation": False, "managed_agent": False, "bambu_or_slicing": False, "cases": []}
    try:
        with TemporaryDirectory(prefix="marker-diff-consumer-") as directory, sync_playwright() as pw:
            temporary = Path(directory)
            before, after = args.archives / "before", args.archives / "after"
            browser = pw.chromium.launch(executable_path=args.chromium, env={**os.environ}, args=[
                "--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--disable-dev-shm-usage",
                "--no-proxy-server", "--disable-background-networking", "--disable-component-update", "--disable-sync", "--no-first-run"])
            try:
                outcome["chromium"] = browser.version
                for mode in args.case or ("positive", "unpaired", "bad-binding", "legacy"):
                    old, new = before, after
                    if mode in ("unpaired", "bad-binding"):
                        new = report_variant(after, temporary / mode, mode)
                    elif mode == "legacy":
                        old, new = legacy_pair(args.legacy_fixture, temporary / "legacy")
                    outcome["cases"].append(check(browser, args, temporary, old, new, mode))
            finally:
                browser.close()
                outcome["chromium_closed"] = not browser.is_connected()
        outcome["status"] = "passed"
        outcome["temporary_databases_removed"] = not temporary.exists()
    except BaseException as error:
        outcome.update(status="failed", error=repr(error))
        raise
    finally:
        outcome["git_head"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        outcome["api_binary_sha256"] = file_hash(args.bin_dir / "marker-api")
        outcome["harness_sha256"] = file_hash(Path(__file__))
        write(args.output / "browser-report.json", outcome)
    print(json.dumps({"status": outcome["status"], "report": str(args.output / "browser-report.json")}, ensure_ascii=False))


if __name__ == "__main__":
    main()

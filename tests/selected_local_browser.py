"""PartDesign C-lane browser proof before the other three components integrate.

Real imports, saved annotations and exact projection. Only the trial capability,
message/status/confirmation endpoints (including drop + replay) are controlled.
No PartDesign edit, Agent inference, asset bytes or host counts are simulated as
real. Use selected_local.py for a real retained native host and mesh review.
"""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from playwright.sync_api import expect

from selected_local import arguments, archive, chromium, launcher, stopped
from pcb_browser_journey import button, history_item

ROOT_HASH = "e51c3a30159cf083b9e9efa7ef1c45ba420d058d6569ab05f995ca77fc1a8107"
ASK = "这个槽再深一点"
QUESTION = "请补充槽的加深量（毫米）。"


def import_appendix(url, root):
    snapshot = root / "base/snapshot"
    # Accept only the handoff reference output. This test reads its archive
    # as bytes and never launches an uploaded FCStd or any source in it.
    version = archive.pin(snapshot)
    if version["manifest_sha256"] != ROOT_HASH or version["fcstd_sha256"] != launcher.FCSTD:
        raise ValueError("Expected the exact trusted appendix root")
    site = json.loads((snapshot / "provenance.json").read_bytes())["pocket_floor_reference"]
    producer = SimpleNamespace(_base=snapshot, _version=version,
                               inspect=lambda: {"source_version": version, "reference": site})
    receipt = launcher.import_root(url, producer, root)
    assert site["geometry_sha256"] == launcher.BREP
    return receipt, site


def open_original(page, base):
    history_item(page, base).locator("button.preview-card").click()
    focus = page.locator(".editor-pane[data-focused]")
    canvas = focus.locator(".model-canvas")
    expect(canvas).to_have_attribute("data-preview-id", base["id"])
    expect(focus.locator(".model-stage")).to_have_attribute("data-state", "ready", timeout=15000)
    return focus, canvas


def pick(page, base, site):
    focus, canvas = open_original(page, base)
    button(focus, "顶视图").click()
    button(page.get_by_role("toolbar", name="公共工具栏", exact=True), "标注").click()
    rect = canvas.bounding_box()
    w, h = rect["width"], rect["height"]
    scale = min(w, h) / (145 * 1.55)
    with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/annotations")) as event:
        canvas.click(position=dict(x=w / 2 - 17.5 * scale, y=h / 2 + 15 * scale))
    assert event.value.status == 201
    annotation = event.value.json()
    assert annotation["reference"] == dict(preview_id=base["id"], kind="face",
        entity_id=site["part_id"] + "/" + site["element_id"])
    return annotation


def controlled_candidate(base, path, rid):
    # Metadata only. Downloads and model bytes are intentionally not mocked.
    def digest(label):
        return sha256(("controlled-" + label).encode()).hexdigest()

    candidate = "preview-" + digest(rid)
    child = {**base["cad_identity"], "version": "partdesign-v2", "preview_id": candidate,
             "geometry_sha256": digest("model.brep")}
    names = ("model.glb", "model.stl", "model.brep", "geometry-index.json")
    return dict(request_id=rid, candidate_id=candidate, identity=child,
        parent=dict(identity=base["cad_identity"], manifest_sha256=ROOT_HASH),
        manifest_sha256=digest("manifest"), before_mm=15, after_mm=17, pocket_depth_mm=17,
        floor_z_mm=-17, removed_mm3=3266.5746301,
        artifacts=[dict(name=name, byte_length=1, sha256=digest(name),
                        download_url=path + "/" + rid + "/artifacts/" + name) for name in names])


class Controlled:
    def __init__(self, url, receipt):
        self.url = url
        self.sid = receipt["session_id"]
        self.project = receipt["project_id"]
        self.path = "/v1/sessions/" + self.sid
        self.trials = self.path + "/pcb-trials"
        self.base = launcher.seed.request(url, self.path + "/previews")[0]
        self.annotation = None
        self.mode = "history"
        self.requests, self.rows, self.states, self.confirmations = [], [], {}, []
        self.errors = []

    def forward(self, route):
        request = route.request
        if not request.url.startswith(self.url + "/"):
            return route.abort()
        parsed = urlsplit(request.url)
        path = parsed.path
        if path == self.path and request.method == "GET":
            response = route.fetch(max_redirects=0)
            state = response.json()
            assert not state.get("pcb_trial_available")
            state["pcb_trial_history_available"] = True
            state["pcb_trial_available"] = self.mode != "history"
            if self.mode == "stale":
                state["input_revision"] += 1
            return route.fulfill(response=response, json=state)
        if path == self.path + "/messages":
            if request.method == "GET":
                after = int(parse_qs(parsed.query).get("after", ["0"])[0])
                return route.fulfill(json=[row for row in self.rows if row["id"] > after])
            assert request.method == "POST"
            assert not {"x-workbench-access", "x-provider-version"}.intersection(request.headers)
            body = request.post_data_json
            self.requests.append(body)
            if self.mode != "live":
                return route.fulfill(status=409, json={"code": "stale_selection"})
            for row in self.rows:
                if row["submission_id"] == body["submission_id"]:
                    return route.fulfill(status=200, json=row)
            return self.submit(route, body)
        if path.startswith(self.trials + "/"):
            if path.endswith("/confirm"):
                rid = path.split("/")[-2]
                body = request.post_data_json
                self.confirmations.append(body)
                answer = dict(**body, request_id=rid, session_id=self.sid, confirmation_id=str(uuid4()),
                              status="confirmed", write_supported=False, selected=True)
                self.states[rid].update(confirmation_required=False, confirmation=answer)
                return route.fulfill(status=201, json=answer)
            return route.fulfill(json=self.states[path.split("/")[-1]])
        return route.continue_()

    def submit(self, route, body):
        idx = len(self.rows) + 1
        rid = str(uuid4())
        saved = []
        if body["attachments"]:
            item = body["attachments"][0]
            source = dict(kind="annotation", annotation=self.annotation, view=item["source"]["view"])
            saved.append({**item, "source": source})
        row = dict(id=idx, submission_id=body["submission_id"], text=body["text"], attachments=saved,
                   role="user", session_id=self.sid, source_context=body.get("source_context"),
                   source_dispatch=dict(status="disabled"), pcb_trial=dict(request_id=rid, root_message_id=1))
        self.rows.append(row)
        state = dict(session_id=self.sid, message_id=idx, root_message_id=1, request_id=rid, project_id=self.project,
                     source_context=body.get("source_context"), manifest_sha256=ROOT_HASH, write_supported=False)
        self.states[rid] = state
        if idx == 1:
            state.update(status="awaiting_input", question=QUESTION, missing=["operand_mm"])
            return route.fulfill(status=201, json=row)
        state.update(status="preview_only", confirmation_required=True, missing=[],
                     candidate=controlled_candidate(self.base, self.trials, rid))
        # Controlled storage accepted it. Discard the response before the page
        # observes it, then require the browser to reuse the original bytes.
        return route.abort("connectionreset")

    def check(self, body, *, reply=None):
        expected = dict(project_id=self.project, manifest_sha256=ROOT_HASH)
        if reply:
            expected.update(reply_to=reply)
        assert set(body) == {"submission_id", "text", "attachments", "source_context", "pcb_trial"}, body.keys()
        assert str(UUID(body["submission_id"])) == body["submission_id"]
        assert body["pcb_trial"] == expected
        assert body["source_context"] == dict(base_preview_id=self.base["id"],
            source_commit_id=self.base["source_commit_id"], expected_input_revision=self.base["input_revision"])
        if reply:
            assert body["attachments"] == [] and body["text"] == "2 毫米"
            return
        assert body["text"] == ASK and len(body["attachments"]) == 1
        item = body["attachments"][0]
        assert item["id"] == item["source"]["annotation_id"] == self.annotation["id"]
        assert item["preview_id"] == self.base["id"] and item["source"]["kind"] == "annotation"
        assert set(item["source"]) == {"kind", "annotation_id", "view"}
        point = item["source"]["view"]["point"]
        exact = launcher.seed.request(self.url, "/v1/previews/" + item["preview_id"] + "/cad-review",
            dict(operation="pick_direction", reference=self.annotation["reference"], point_mm=point, max_distance_mm=.05))
        hit = exact["result"]
        assert abs(hit["point_mm"][2] + 15) < 1e-5 and hit["direction"] == [0, 0, 1]
        print("Real saved face and BREP projection", self.annotation["reference"], point, hit["point_mm"], hit["direction"])

    def run(self, page, receipt, site, other):
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.route("**/*", self.forward)
        page.goto(receipt["workbench_path"])
        self.annotation = pick(page, self.base, site)
        field = page.get_by_role("textbox", name="对话草稿", exact=True)
        send = button(page, "发送消息")
        retry = button(page, "重试上次发送")
        blocked = page.get_by_role("alert").filter(has_text="无法核对试算来源")
        field.fill(ASK)
        send.click()
        expect(blocked).to_be_visible()
        assert not self.requests
        self.mode = "live"
        page.reload()
        open_original(page, self.base)
        expect(field).to_have_value(ASK)
        field.fill("  ")
        send.click()
        expect(blocked).to_be_visible()
        assert not self.requests
        field.fill(ASK)
        send.click()
        first = page.locator("article.sent-message").first
        expect(first.locator(".conversation-reply")).to_contain_text(QUESTION)
        self.check(self.requests[0])
        ask = self.rows[0]["pcb_trial"]["request_id"]
        assert len(self.requests) == 1 and not self.confirmations
        expect(button(first, "补答此试算")).to_be_enabled()
        expect(button(page, "更正原版总量")).to_have_count(0)
        # A normal reload must preserve this exact adjacent question and face.
        page.reload()
        expect(first).to_contain_text(QUESTION)
        expect(page.locator(".editor-pane[data-focused] .model-canvas")).to_have_attribute("data-preview-id", self.base["id"])
        field.fill("2 毫米")
        send.click()
        expect(retry).to_be_enabled()
        assert len(self.requests) == len(self.rows) == 2
        self.check(self.requests[1], reply=ask)
        assert self.requests[0]["submission_id"] != self.requests[1]["submission_id"]
        page.goto("/?session=" + other)
        expect(field).to_have_value("")
        expect(retry).to_have_count(0)
        expect(page.locator("article.sent-message")).to_have_count(0)
        self.mode = "stale"
        page.goto(receipt["workbench_path"])
        open_original(page, self.base)
        retry.click()
        expect(blocked).to_be_visible()
        assert len(self.requests) == 2
        self.mode = "history"
        page.reload()
        open_original(page, self.base)
        retry.click()
        expect(blocked).to_be_visible()
        assert len(self.requests) == 2
        expect(button(page, "确认此候选")).to_be_disabled()
        self.mode = "live"
        page.reload()
        open_original(page, self.base)
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(self.path + "/messages")) as event:
            retry.click()
        assert event.value.status == 200 and event.value.json() == self.rows[1]
        assert self.requests == [self.requests[0], self.requests[1], self.requests[1]] and len(self.rows) == 2
        expect(retry).to_have_count(0)
        rid = self.rows[1]["pcb_trial"]["request_id"]
        block = page.locator('[data-trial-request="' + rid + '"]')
        expect(block).to_contain_text("槽深 15 → 17 mm，槽底 Z -17 mm，去料 3266.575 mm³")
        expect(button(block, "查看此候选")).to_be_enabled()
        expect(button(page, "更正原版总量")).to_have_count(0)
        expect(button(page, "从此候选续改")).to_have_count(0)
        for word in ("左柱", "线束", "控制板", "总位移"):
            expect(page.locator(".sent-message").last).not_to_contain_text(word)
        candidate = self.states[rid]["candidate"]
        for item in candidate["artifacts"]:
            if item["name"].startswith("model."):
                link = block.get_by_role("link", name="下载 " + item["name"][6:].upper(), exact=True)
                expect(link).to_have_attribute("href", item["download_url"])
        self.mode = "history"
        page.reload()
        expect(button(block, "确认此候选")).to_be_disabled()
        expect(button(block, "查看此候选")).to_be_enabled()
        assert not self.confirmations
        self.mode = "live"
        page.reload()
        button(block, "确认此候选").click()
        expect(button(block, "已选定（私有）")).to_be_disabled()
        assert len(self.confirmations) == 1
        confirm = self.confirmations[0]
        assert confirm == dict(submission_id=confirm["submission_id"], project_id=self.project,
            candidate_id=candidate["candidate_id"], manifest_sha256=candidate["manifest_sha256"])
        page.reload()
        expect(button(block, "已选定（私有）")).to_be_disabled()
        candidate["floor_z_mm"] = -15
        page.reload()
        expect(page.locator(".sent-message").last).to_contain_text("暂时无法核对试算状态")
        expect(block).to_have_count(0)
        assert not self.errors and len(self.confirmations) == 1 and len(self.requests) == 3
        print("Controlled capability and receipts passed: Ask, adjacent answer, session isolation, stale/history refusal, "
              "identical replay, private confirmation, mismatched floor rejected")


def verify(args):
    with TemporaryDirectory() as tmp, launcher.bootstrap(args.api_bin.resolve(), args.web_dir.resolve(), Path(tmp)) as url:
        receipt, site = import_appendix(url, args.root_dir.resolve())
        other = launcher.seed.request(url, "/v1/projects",
            dict(submission_id=str(uuid4()), start=dict(kind="blank")))["default_session_id"]
        chat = Controlled(url, receipt)
        with chromium() as browser:
            page = browser.new_page(base_url=url, viewport=dict(width=1600, height=1000), service_workers="block")
            page.set_default_timeout(15000)
            try:
                chat.run(page, receipt, site, other)
            except Exception:
                print(page.locator("body").inner_text()[-700:], chat.errors, "controlled posts", len(chat.requests))
                raise
            finally:
                page.context.close()
        launcher.verify_archive(url, receipt, live=False)
        assert not launcher.seed.request(url, chat.path + "/messages")
    stopped(url)


if __name__ == "__main__":
    verify(arguments(__doc__, appendix=True))

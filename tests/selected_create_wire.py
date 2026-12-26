"""Real isolated HTTPS transport with synthetic turns and a loopback Responses peer.

The peer supplies proposals. The Rust parser, history, user authorization and
FreeCAD dispatch are outside this transport test.
"""

import json
import unittest

import selected_responses_wire as wire


MARKER = "rect-pocket-create-v1"
ALPHA = "做一块长84毫米、宽54毫米、厚13毫米的板，顶面居中开一个长26毫米、宽18毫米的矩形盲槽。"
BETA = "做一块板，板长72.5毫米，板宽43.5毫米，板厚9.5毫米，顶面居中开一个矩形盲槽，槽长20.5毫米，槽宽13.5毫米，槽深2.75毫米。"
A = dict(zip(wire.CREATE_FIELDS, (84, 54, 13, 26, 18, 4), strict=True))
B = dict(zip(wire.CREATE_FIELDS, (72.5, 43.5, 9.5, 20.5, 13.5, 2.75), strict=True))
DEPTH, THICKNESS = "pocket_depth_mm", "stock_thickness_mm"


def turn(endpoint, text, known=None, pending=()):
    data = dict(schema="rect-pocket-create-input/v1", text=text, known_mm=known or {}, pending=list(pending))
    return dict(base=endpoint + "/a/v1", model="demo", key="fixture-only",
                selected_cad=dict(instructions=MARKER, input=data))


class CreateWire(wire.WireCase):
    def test_create_and_selected_are_distinct(self):
        sizes, prompts, edits = [], set(), []

        def audit(data, schema, instructions, body_bytes):
            assert data == config["selected_cad"]["input"]
            assert all(word in instructions for word in ("known_mm", "pending", "missing", "Never guess", "code"))
            assert MARKER not in instructions and data["text"] not in instructions
            assert body_bytes > len(json.dumps(data)) + len(json.dumps(schema))
            prompts.add(instructions)
            sizes.append(body_bytes)

        def decide(data, schema, waiting, release):
            assert len(calls) == len(sizes) + len(edits)
            return action

        depth, thickness = [DEPTH], [THICKNESS]
        known_a = {k: v for k, v in A.items() if k != DEPTH}
        known_b = {k: v for k, v in B.items() if k != THICKNESS}
        both = [THICKNESS, DEPTH]
        turns = [
            ("A ask", ALPHA, {}, [], dict(kind="ask", missing=depth)),
            ("A answer", "4 毫米", known_a, depth, dict(kind="create", dimensions=A)),
            ("A direct", ALPHA[:-1] + "，槽深4毫米。", {}, [], dict(kind="create", dimensions=A)),
            ("B direct", BETA, {}, [], dict(kind="create", dimensions=B)),
            ("B ask", BETA.replace("板厚9.5毫米，", ""), {}, [], dict(kind="ask", missing=thickness)),
            ("B answer", "9.5 mm", known_b, thickness, dict(kind="create", dimensions=B)),
            ("two missing", ALPHA.replace("、厚13毫米", ""), {}, [], dict(kind="ask", missing=both)),
            ("two labeled", "板厚13毫米，槽深4毫米", {k: v for k, v in A.items() if k not in both}, both,
             dict(kind="create", dimensions=A)),
            ("other feature", "再加两个孔", {}, [], wire.UNSUPPORTED),
            ("512 bytes", "板" * 170 + "mm", {}, [], wire.UNSUPPORTED),
        ]
        with wire.loopback(self.tmp, decide, audit_create=audit,
                           audit_selected=lambda *args: edits.append(args[-1])) as (endpoint, calls, _, _):
            for label, text, known, pending, action in turns:
                config = turn(endpoint, text, known, pending)
                self.invoke(config, 0, expected=json.dumps(dict(decision=action)))
                self.assertEqual(calls[-1], ("/a/v1/responses", "create-answer" if pending else "create"))
                print(label, "HTTP body bytes", sizes[-1], flush=True)
            self.assertEqual((len(prompts), len(sizes), len(calls), len(edits)), (1, len(turns), len(turns), 0))
            action = wire.ASK
            self.invoke(wire.selected(endpoint), 0, expected=json.dumps(dict(decision=action)))
            self.assertEqual(calls[-1], ("/a/v1/responses", "first"))
            self.assertEqual((len(edits), len(sizes)), (1, len(turns)))

    def test_bad_or_mixed_inputs_never_connect(self):
        with wire.loopback(self.tmp, lambda *_: wire.UNSUPPORTED) as (endpoint, calls, _, _):
            known = {k: v for k, v in A.items() if k != DEPTH}
            base = turn(endpoint, "4 毫米", known, [DEPTH])
            request = base["selected_cad"]
            data = request["input"]
            misplaced = {k: v for k, v in base.items() if k != "selected_cad"}
            invalid = [
                dict(base, input=data), dict(base, instructions=MARKER),
                dict(misplaced, input=data),
                dict(misplaced, input={"text": ALPHA, "clarification": None}, instructions=MARKER),
                dict(misplaced, input={"text": ALPHA, "clarification": None}, schema=data["schema"]),
                dict(base, selected_cad=dict(request, instructions=wire.RULES)),
                dict(base, selected_cad=dict(request, instructions=MARKER + " ")),
                dict(base, selected_cad=dict(request, path=wire.PRIVATE)),
                dict(base, selected_cad=dict(wire.selected(endpoint)["selected_cad"], instructions=MARKER)),
            ]
            patches = [dict(schema="selected-cad-input/v1"), dict(text="  "), dict(text="深" * 171),
                       dict(pending=[]), dict(pending=None), dict(pending=DEPTH), dict(pending=[DEPTH, DEPTH]),
                       dict(pending=[THICKNESS]), dict(pending=["offset_mm"]), dict(known_mm=A), dict(known_mm={}),
                       dict(known_mm=[]), dict(known_mm=dict(known, code=wire.PRIVATE))]
            patches.extend({key: wire.PRIVATE} for key in
                           ("reference", "cad_identity", "path", "bytes_base64", "prompt", "selection_id",
                            "project_id", "session_id", "reply_to", "files", "dimensions", "history", "key"))
            patches.extend(dict(known_mm=dict(known, stock_length_mm=n)) for n in
                           (True, "84", None, [], {}, 0, -1, 9.99, 201, 84.001, float("inf"), float("nan")))
            patches.extend(dict(known_mm=dict(known, **bad)) for bad in
                           (dict(stock_thickness_mm=51), dict(pocket_length_mm=199), dict(pocket_width_mm=.99)))
            invalid.extend(dict(base, selected_cad=dict(request, input=dict(data, **change))) for change in patches)
            for index, bad in enumerate(invalid):
                with self.subTest(index=index):
                    self.invoke(bad, 4)
            self.assertEqual(calls, [])
            print(len(invalid), "invalid private projections, zero POSTs", flush=True)

    def test_inner_tokens_and_single_output(self):
        # Rust must see duplicate keys and excess decimal places unchanged.
        raw = ' {"decision":{"kind":"create","dimensions":{"pocket_depth_mm":4.001,"pocket_depth_mm":4}}}\n'
        part = wire.message(raw)
        with wire.loopback(self.tmp, lambda *_: result) as (endpoint, calls, _, _):
            config = turn(endpoint, ALPHA)
            result = wire.response(part)
            self.invoke(config, 0, expected=raw)
            for result in (wire.response(part, part), wire.response(dict(part, content=part["content"] * 2)),
                           wire.response(dict(type="function_call", name="run", arguments=wire.PRIVATE))):
                self.invoke(config, 4)
            self.assertEqual(calls, [("/a/v1/responses", "create")] * 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Run the real Responses transport on synthetic candidate projections over loopback TLS.

The peer, instructions, opaque handles and turns are fixtures. No Rust admission,
browser, user settings or CAD worker participates in this test.
"""

from decimal import Decimal
import json
import unittest

import selected_responses_wire as wire


def projected(endpoint, depth, selection, text, *, edit):
    config = wire.selected(endpoint, answer=edit)
    data = config["selected_cad"]["input"]
    data.update(text=text, selection_id=selection)
    data["driver"].update(current_mm=depth, range_mm=[depth, 11.0])
    return config


class PocketQuestionWire(wire.WireCase):
    def test_two_depths_and_fresh_branches(self):
        # Same fixture handle for a question and its answer. A new question,
        # a direct command or a different parent gets a distinct one. Only
        # the integrated API can prove how these values were actually bound.
        turns = [
            # label, current depth, scope, text, expected increment, expected depth
            ("P ask",    6.0, "a", "再深一点", None, None),
            ("P answer", 6.0, "a", "1 mm",      1,    7),
            ("P direct", 6.0, "b", "再深1mm",   1,    7),
            ("P new",    6.0, "c", "再深一点", None, None),
            ("P max",    6.0, "c", "5 mm",      5,   11),
            ("S ask",    5.5, "d", "再深一点", None, None),
            ("S max",    5.5, "d", "5.5 毫米",  5.5, 11),
            ("S direct", 5.5, "e", "再深1mm",   1,    6.5),
            ("P min",    6.0, "f", "再深0.01mm", .01, 6.01),
        ]
        sizes = []

        def audit(data, schema, instructions, body_bytes):
            # loopback already checks the exact key sets, required fields,
            # decision alternatives and selection/driver/add enums on the wire.
            assert instructions == wire.RULES
            driver = dict(driver_id="Pocket.Length", current_mm=depth, range_mm=[depth, 11],
                          resolution_mm=.01, ops=["add"], frame="assembly", axis="Z", effect_sign=-1)
            assert data == dict(schema="selected-cad-input/v1", text=text, selection_id=selection,
                                pending=None if step is None else ["operand_mm"], required=["operand_mm"],
                                feature="Pocket", driver=driver)
            assert type(body_bytes) is int and body_bytes > len(json.dumps(data)) + len(json.dumps(schema))
            assert (selection in json.dumps(schema)) == (step is not None)
            sizes.append(body_bytes)

        def decide(data, schema, waiting, release):
            assert len(sizes) == len(calls)
            if data["pending"] is None:
                return wire.ASK
            amount = {"1 mm": 1, "再深1mm": 1, "5 mm": 5, "5.5 毫米": 5.5, "再深0.01mm": .01}[data["text"]]
            # Check the synthetic cases against the absolute bounds as received.
            driver = data["driver"]
            current, maximum = (Decimal(str(n)) for n in driver["range_mm"])
            increment = Decimal(str(amount))
            assert 0 < increment <= maximum - current
            assert increment % Decimal(str(driver["resolution_mm"])) == 0
            assert current == Decimal(str(driver["current_mm"])) and current + increment == Decimal(str(after))
            return dict(kind="edit", selection_id=data["selection_id"], driver_id=data["driver"]["driver_id"],
                        op="add", operand_mm=amount)

        with wire.loopback(self.tmp, decide, audit_selected=audit) as (endpoint, calls, _, _):
            for index, (label, depth, scope, text, step, after) in enumerate(turns, 1):
                selection = scope * 64
                config = projected(endpoint, depth, selection, text, edit=step is not None)
                action = wire.ASK
                if step is not None:
                    action = dict(kind="edit", selection_id=selection, driver_id="Pocket.Length",
                                  op="add", operand_mm=step)
                self.invoke(config, 0, expected=json.dumps(dict(decision=action)))
                self.assertEqual(len(calls), index)
                self.assertEqual(len(sizes), index)
                self.assertEqual(calls[-1], ("/a/v1/responses", "first" if step is None else "answer"))
                print(f"{label} HTTP body bytes {sizes[-1]}", flush=True)
        print(f"Synthetic projections, {len(calls)} loopback POSTs, {sum(sizes)} body bytes", flush=True)

    def test_private_fields_and_invalid_drivers_never_leave_the_client(self):
        def unexpected(*_):
            self.fail("Unexpected outbound request")

        fields = ("cad_reference", "floor_reference", "parent_id", "parent_archive", "manifest_sha256",
                  "confirmation_id", "project_id", "session_id", "reply_to", "files", "history", "source_context",
                  "binding", "candidate_id", "fcstd_base64", "code", "tools", "previous_response_id", "instructions")
        private = dict.fromkeys(fields, wire.PRIVATE)
        private.update(reference=dict(kind="face", preview_id=wire.PRIVATE, entity_id="Body/face-0011"),
                       anchor_mm=[20, 12, -6], normal=[0, 0, 1], path="parent.FCStd",
                       origin=dict(kind="candidate", request_id=wire.PRIVATE, candidate_id="preview-" + "b" * 64,
                                   manifest_sha256="c" * 64))
        invalid = ({"ops": ["set"]}, {"ops": ["add", "set"]}, {"axis": "X"}, {"frame": "part"},
                   {"effect_sign": 0}, {"resolution_mm": .1}, {"current_mm": 5.99},
                   {"current_mm": 11}, {"range_mm": [6, 6]}, {"range_mm": [6, 11, 12]},
                   {"path": wire.PRIVATE}, {"reference": {}}, {"origin": {}})
        count = 0
        with wire.loopback(self.tmp, unexpected, audit_selected=unexpected) as (endpoint, calls, _, _):
            for edit in (False, True):
                config = projected(endpoint, 6.0, "a" * 64, "1 mm" if edit else "再深一点", edit=edit)
                request = config["selected_cad"]
                data = request["input"]
                faults = [{name: value} for name, value in private.items()]
                faults.extend([{"selection_id": "a" * 63}, {"pending": []}, {"required": ["origin"]}])
                faults.extend({"driver": dict(data["driver"], **change)} for change in invalid)
                for change in faults:
                    bad = dict(request, input=dict(data, **change))
                    self.invoke(dict(config, selected_cad=bad), 4)
                    count += 1
            self.assertEqual(calls, [])
        print(f"{count} invalid projections, 0 loopback POSTs", flush=True)

    def test_inner_numbers_are_for_api_validation(self):
        # A misbehaving peer can ignore the schema. These are simulated
        # outputs to an in-range answer, never out-of-range user requests.
        # Rust must reject them without starting geometry work.
        sizes = []

        def audit(data, schema, instructions, body_bytes):
            assert data == config["selected_cad"]["input"] and instructions == wire.RULES
            edit, = [p for p in wire.properties(schema)["decision"]["anyOf"]
                     if "operand_mm" in p["properties"]]
            assert wire.properties(edit)["operand_mm"] == {"type": "number"}
            sizes.append(body_bytes)

        def decide(data, schema, waiting, release):
            return wire.response(wire.message(raw))

        with wire.loopback(self.tmp, decide, audit_selected=audit) as (endpoint, calls, _, _):
            config = projected(endpoint, 6.0, "a" * 64, "1 mm", edit=True)
            # The remaining 5 mm, old depth 6 and target depth 7 are all wrong
            # answers even though each is a well-formed JSON number.
            invalid = ("0", "-1", "0.001", "1e0", "5", "5.01", "6", "7")
            for number in invalid:
                raw = ('{"decision":{"kind":"edit","selection_id":"' + "a" * 64 +
                       '","driver_id":"Pocket.Length","op":"add","operand_mm":' + number + '}}')
                self.invoke(config, 0, expected=raw)
            self.assertEqual(len(calls), len(invalid))
            self.assertEqual(len(sizes), len(calls))
        print(f"Invalid replies preserved for API validation, {len(calls)} loopback POSTs, "
              f"{sum(sizes)} body bytes", flush=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Check response framing and errors for the managed provider transport."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch


TRANSPORT = Path(__file__).resolve().parents[1] / "src" / "responses.py"
PRIVATE = "synthetic vendor diagnostic"
REPLY = "Measured dimensions in mm: 47.500, 3.400, 6.200"


def message(**part):
    return dict(type="message", role="assistant", status="completed", content=[part])


class Responses(unittest.TestCase):
    def check_transport(self, code, *, reply=None, status=200, failure=None, text=""):
        config = dict(base="https://offline.invalid/v1", key="synthetic-key", model="offline",
                      managed_root=True, input=dict(text="private request", clarification=None))
        out, err = StringIO(), StringIO()
        with (patch("http.client.HTTPSConnection") as connect,
              patch("sys.stdin", StringIO(json.dumps(config))),
              redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as exit_status):
            conn = connect.return_value
            conn.getresponse.side_effect = failure
            response = conn.getresponse.return_value
            response.status = status
            response.read.return_value = json.dumps(reply).encode()
            runpy.run_path(str(TRANSPORT))
        self.assertEqual(exit_status.exception.code, code)
        if text:
            frame = json.loads(out.getvalue())
            self.assertEqual(frame["type"], "result")
            self.assertEqual(json.loads(frame["data"]), {"reply": text})
        else:
            self.assertEqual(out.getvalue(), "")
        self.assertFalse(err.getvalue(), "transport wrote diagnostics")
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(conn.request.call_count, 1)
        request = json.loads(conn.request.call_args.args[2])
        self.assertNotIn("max_output_tokens", request)
        self.assertNotIn("calls_after_this", json.loads(request["input"]))
        if status != 200:
            response.read.assert_not_called()

    def test_incomplete_never_consumes_a_partial_decision(self):
        output = [message(type="output_text", text=REPLY)]
        for reason, code in [("max_output_tokens", 6), (PRIVATE, 7)]:
            self.check_transport(code, reply=dict(status="incomplete", output=output,
                                                  incomplete_details=dict(reason=reason)))
        self.check_transport(4, reply=dict(status="completed", output=output,
                                           incomplete_details=dict(reason="max_output_tokens")))
        self.check_transport(6, reply=dict(status="incomplete",
                                           incomplete_details=dict(reason="max_output_tokens")))

    def test_refusal_and_malformed_response_are_private(self):
        refusal = message(type="refusal", refusal=PRIVATE)
        self.check_transport(8, reply=dict(status="completed", output=[refusal]))
        self.check_transport(4, reply=dict(status="completed", error=dict(message=PRIVATE)))
        self.check_transport(4, reply=dict(status="completed", output=[refusal, refusal]))

    def test_http_errors_are_not_read_or_retried(self):
        for status, code in [(401, 5), (403, 5), (302, 3), (503, 3)]:
            self.check_transport(code, status=status, reply=dict(error=dict(message=PRIVATE)))
        self.check_transport(1, failure=ConnectionError(PRIVATE))
        self.check_transport(2, failure=TimeoutError(PRIVATE))

    def test_completed_message_joins_visible_parts_and_leaves_generation_to_provider(self):
        output = message(type="output_text", text=REPLY[:12])
        output["content"].append(dict(type="output_text",text=REPLY[12:]))
        self.check_transport(0, reply=dict(status="completed", output=[output]), text=REPLY)

    def test_completed_text_preserves_original_number_tokens_for_rust(self):
        output = [dict(type="reasoning", summary=[PRIVATE]), message(type="output_text", text=REPLY)]
        self.check_transport(0, reply=dict(status="completed", output=output), text=REPLY)


if __name__ == "__main__":
    unittest.main(verbosity=2)

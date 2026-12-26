"""Real API, projection and TLS during settings rotation. No native edits.

--base-dir points at producer/base from a trusted local PartDesign import.
Only the already pinned snapshot bytes are used. No source files are executed.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from selected_agent_http import annotation, channel, counts, message, partdesign, post, quiet
from selected_responses_wire import ASK, loopback

MODE = "responses-v1"


def paused(data, schema, waiting, release):
    assert data["pending"] is None and data["driver"]["driver_id"] == "Pocket.Length"
    waiting.set()
    assert release.wait(timeout=20)
    return ASK


def verify(f, directory):
    token = secrets.token_hex(24)
    access = directory / "access"
    access.write_text(token)
    access.chmod(0o600)
    route = f.path + "/messages"
    config = dict(MARKER_SELECTED_AGENT_SESSION_ID=f.sid, MARKER_PROVIDER_ACCESS_FILE=str(access),
                  SSL_CERT_FILE=str(directory / "fixture.crt"))

    def save(prefix):
        settings = dict(action="save", base=origin + prefix, model="demo",
                        key="fixture-only" if prefix == "/a/v1" else "fixture-B")
        auth = {"x-workbench-access": token}
        status, body = post(f.c, "/v1/provider", settings, auth)
        assert status == 200 and body["selected_only"] and "key" not in body
        return {**auth, "x-provider-version": body["version"], "x-selected-agent": MODE}

    with patch.dict(os.environ, config), loopback(directory, paused) as (origin, calls, waiting, release):
        with channel(f, MODE) as sock:
            sibling = f.c.request("POST", "/v1/projects/" + f.project + "/sessions",
                                  {"submission_id": str(uuid4())}, expected=201)["session_id"]
            path = "/v1/sessions/" + sibling
            info = f.c.request("GET", path)
            assert "selected_agent_mode" not in info and not info.get("pcb_trial_available")
            grant = save("/a/v1")
            pick = annotation(f, f.site["reference"], [0, 0, -14.99])
            body = message(f, "想把选中的凹槽做得更深些", pick)
            status, result = post(f.c, path + "/messages", body, grant)
            assert (status, result["error"]["code"]) == (409, "selected_agent_unavailable")
            assert not f.c.request("GET", path + "/messages")
            for omit, expected in (("x-workbench-access", (403, "provider_locked")),
                                   ("x-provider-version", (409, "provider_changed")),
                                   ("x-selected-agent", (409, "selected_agent_unavailable"))):
                status, result = post(f.c, route, body, {k: v for k, v in grant.items() if k != omit})
                assert (status, result["error"]["code"]) == expected
            assert not calls
            print("Sibling session and three missing headers rejected before HTTPS")
            with ThreadPoolExecutor(max_workers=4) as pool:
                tasks = [pool.submit(post, f.c, route, body, grant) for _ in range(4)]
                try:
                    assert waiting.wait(timeout=12)
                    assert calls == [("/a/v1/responses", "first")]
                    save("/b/v1")
                finally:
                    release.set()
                for task in tasks:
                    status, result = task.result()
                    assert (status, result["error"]["code"]) == (409, "provider_changed")
            assert not f.c.request("GET", route) and counts(f.c) == f.before
            quiet(sock)

        # Restart the binary with the same SQLite directory. Reconfiguration must
        # not allow the interrupted old request to consume a second proposal.
        with channel(f, MODE) as sock:
            status, result = post(f.c, route, body, save("/b/v1"))
            assert (status, result["error"]["code"]) == (409, "provider_changed")
            assert not f.c.request("GET", route) and counts(f.c) == f.before
            assert calls == [("/a/v1/responses", "first")]
            quiet(sock)
            print("Four identical POSTs, rotation during HTTPS, cold retry", status,
                  result["error"]["code"], calls, "no accepted messages or claims")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("--base-dir", "--bin-dir", "--web-dir"):
        parser.add_argument(option, type=Path, required=True)
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG", "XDG_CACHE_HOME",
                                      "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS") if k in os.environ}
    with patch.dict(os.environ, env, clear=True), TemporaryDirectory() as tmp, partdesign(parser.parse_args()) as fixture:
        verify(fixture, Path(tmp))

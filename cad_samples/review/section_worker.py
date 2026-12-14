"""Private pipe for marker-api. Keep imports warm, never retain an input shape."""
from contextlib import redirect_stderr, redirect_stdout
import json
import os
from pathlib import Path
import sys


def serve(replies):
    from .__main__ import main

    while line := sys.stdin.buffer.readline(65537):
        if len(line) > 65536 or not line.endswith(b"\n"):
            return 2
        token, directory, args = json.loads(line)
        if args[0] != "section":
            return 2
        # Only API-created arguments and paths arrive here. Use the same parser,
        # full snapshot verification, fresh BREP import and result as the CLI.
        root = Path(directory)
        with (
            (root / "stdout.json").open("w", encoding="utf-8") as output,
            (root / "stderr.log").open("w", encoding="utf-8") as errors,
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            if main(args):
                return 2
        replies.write(token.encode("ascii"))
        replies.flush()
    return 0


if __name__ == "__main__":
    # Reserve the protocol pipe before importing CAD. Native diagnostics on
    # file descriptor 1 must never become a receipt for a later query.
    with os.fdopen(os.dup(1), "wb") as replies:
        os.dup2(2, 1)
        raise SystemExit(serve(replies))

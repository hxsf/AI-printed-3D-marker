"""Pinned offline proof only. The Worker uses the shared native converter directly."""
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cad_samples.step_origin import LIMIT, cq, one_solid, prepare

PUBLIC_A = "fd840fb8bbd4794e96b1ae726d15f66b3df6daf4038670751054d334502c68ac"


if __name__ == "__main__":
    raw = sys.stdin.buffer.read(LIMIT + 1)
    if sys.argv[1:] or hashlib.sha256(raw).hexdigest() != PUBLIC_A:
        raise SystemExit("Only the explicitly staged public sample is admitted")
    with TemporaryDirectory() as tmp:
        json.dump(prepare(raw, Path(tmp)), sys.stdout)

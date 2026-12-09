"""Smoke-test the scoring CLI with two generated public R1 deliveries."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from cad_samples.multipart_fixture.model import r1_model

ROOT = Path(__file__).resolve().parents[1]


def freeze(folder, shape, base=None):
    folder.mkdir()
    path = folder / "model.brep"
    shape.exportBrep(str(path))
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    (folder / "manifest.json").write_text(json.dumps({
        "base_preview_id": base,
        "identity": {"preview_id": folder.name, "model_uid": "public-r1",
                     "geometry_sha256": digest},
        "units": {"CAD": "mm"},
        "artifacts": {"model.brep": {"bytes": len(data), "sha256": digest}},
    }))


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        before = root / "before"
        freeze(before, r1_model(10))
        record = root / "run.json"
        record.write_text(json.dumps({"execution": "public_fixture"}))
        for name, shape, verdict, code in [
            ("left", r1_model(11), "pass", 0),
            ("right", r1_model(10, 9), "wrong_target", 1),
        ]:
            after = root / name
            freeze(after, shape, base=before.name)
            result = subprocess.run([
                sys.executable, str(ROOT / "scripts/score-cad-delivery.py"), "r1",
                "--before", str(before), "--after", str(after), "--run", str(record),
            ], cwd=ROOT, text=True, capture_output=True)
            assert result.returncode == code, (result.stdout, result.stderr)
            output = json.loads(result.stdout)
            assert output["verdict"] == verdict, output
            assert output["left_top_before_mm"] == 13
            assert output["left_top_after_mm"] == (14 if code == 0 else 13)
            assert output["tokens"]["status"] == "no_model_uncounted"
            print(f"{name}: {verdict}")


if __name__ == "__main__":
    main()

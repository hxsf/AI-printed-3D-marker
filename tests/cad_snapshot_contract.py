"""Standard-library helpers for replaying pinned CAD bundles over HTTP.

No CAD kernel is loaded: these helpers test binding, artifact bytes and structure.
"""
import base64
import hashlib
import json
from pathlib import Path
import struct


SAMPLE_ROOT = Path(__file__).resolve().parents[1] / "artifacts" / "cad-sample"
VARIANTS = {"v1": "a-countersink", "v2": "b-counterbore"}


def encode(content):
    return base64.b64encode(content).decode("ascii")


def decode(content):
    return base64.b64decode(content, validate=True)


def fixture_dir(variant="v1", *, sample_root=SAMPLE_ROOT):
    return sample_root / VARIANTS[variant]


def bundle(variant="v1", *, sample_root=SAMPLE_ROOT):
    directory = fixture_dir(variant, sample_root=sample_root)
    source_dir = sample_root / "source"
    manifest_bytes = (directory / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    source_inventory = json.loads((source_dir / "inventory.json").read_bytes())
    return {
        "manifest_base64": encode(manifest_bytes),
        "artifacts": {name: encode((directory / name).read_bytes()) for name in manifest["artifacts"]},
        "source_files": {name: encode((source_dir / name).read_bytes())
                         for name in [*source_inventory, "inventory.json"]},
    }


def replace_artifact(snapshot, name, content):
    """Keep an intentionally altered artifact's manifest hash/length self-consistent."""
    manifest = json.loads(decode(snapshot["manifest_base64"]))
    manifest["artifacts"][name] = {"bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    snapshot["artifacts"][name] = encode(content)
    snapshot["manifest_base64"] = encode(json.dumps(manifest, sort_keys=True).encode())


def modify_glb(snapshot, mutate):
    """Change GLB JSON, rebuild lengths/padding, and bind resulting bytes in manifest."""
    original = decode(snapshot["artifacts"]["model.glb"])
    json_length, json_type = struct.unpack_from("<II", original, 12)
    if json_type != 0x4E4F534A:
        raise ValueError("Expected first GLB JSON chunk")
    document = json.loads(original[20:20 + json_length])
    mutate(document)
    encoded = json.dumps(document, separators=(",", ":")).encode()
    encoded += b" " * (-len(encoded) % 4)
    remaining = original[20 + json_length:]
    glb = struct.pack("<III", 0x46546C67, 2, 20 + len(encoded) + len(remaining))
    glb += struct.pack("<II", len(encoded), json_type) + encoded + remaining
    replace_artifact(snapshot, "model.glb", glb)

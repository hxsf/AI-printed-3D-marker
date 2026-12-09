#!/usr/bin/env python3
"""Archive complete, already-produced CAD snapshots through the workbench API."""

import argparse
from base64 import b64encode
from contextlib import suppress
import fcntl
import json
from pathlib import Path
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen
from uuid import UUID


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


LOCAL_HTTP = build_opener(ProxyHandler({}), NoRedirect())


def request(api, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    headers = {} if data is None else {"Content-Type": "application/json"}
    open_url = LOCAL_HTTP.open if urlsplit(api).hostname in {"localhost", "127.0.0.1", "::1"} else urlopen
    with open_url(Request(api.rstrip("/") + path, data=data, headers=headers), timeout=60) as response:
        return json.load(response)


def read_file(root, name, limit):
    relative = Path(name)
    if relative.is_absolute() or any(part in ("", ".", "..") for part in name.split("/")):
        raise ValueError(f"Expected a relative package file name: {name}")
    path = (root / relative).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f"Package file is outside its directory or not a file: {name}")
    with path.open("rb") as file:
        content = file.read(limit + 1)
    if len(content) > limit:
        raise ValueError(f"Package file is too large: {name}")
    return content


def prepare(folder, source):
    folder, source = folder.resolve(strict=True), source.resolve(strict=True)
    manifest_bytes = read_file(folder, "manifest.json", 128 * 1024)
    manifest = json.loads(manifest_bytes)
    if not isinstance(manifest, dict) or manifest.get("schema") != "cad-sample-snapshot/v1":
        raise ValueError("Expected cad-sample-snapshot/v1")
    identity = manifest["identity"]
    inventory_bytes = read_file(source, "inventory.json", 512 * 1024)
    inventory = json.loads(inventory_bytes)
    if not isinstance(inventory, dict) or not isinstance(manifest["artifacts"], dict):
        raise ValueError("Expected inventory and artifact maps")
    if len(manifest["artifacts"]) + len(inventory) + 2 > 128:
        raise ValueError("Snapshot has more than 128 files")
    remaining = 8 * 1024 * 1024 - len(manifest_bytes) - len(inventory_bytes)

    def encode_files(root, names, file_limit):
        nonlocal remaining
        files = {}
        for name in names:
            content = read_file(root, name, min(remaining, file_limit))
            remaining -= len(content)
            files[name] = b64encode(content).decode("ascii")
        return files

    artifacts = encode_files(folder, manifest["artifacts"], 4 * 1024 * 1024)
    source_files = encode_files(source, inventory, 512 * 1024)
    source_files["inventory.json"] = b64encode(inventory_bytes).decode("ascii")
    return identity, manifest["base_preview_id"], {
        "manifest_base64": b64encode(manifest_bytes).decode("ascii"),
        "artifacts": artifacts, "source_files": source_files,
    }


def archive(api, prepared, sid=None, base=None):
    identity, declared_base, snapshot = prepared
    if base:
        if not sid:
            raise ValueError("--base requires --session")
        base_preview = request(api, f"/v1/previews/{base}")
        if base_preview["session_id"] != sid or base_preview["binding_status"] != "bound":
            raise ValueError("Base must be a bound preview in the target session")
        bound = base_preview["cad_identity"]
        if (bound["preview_id"] != declared_base or
                any(bound[key] != identity[key] for key in ("model_uid", "part_id"))):
            raise ValueError("Explicit base does not match the manifest")
    elif declared_base is not None:
        raise ValueError("A derived snapshot requires an explicit --session and --base")

    session = request(api, f"/v1/sessions/{sid}") if sid else request(api, "/v1/sessions", {})
    sid = session["id"]
    if session["state"] != "idle" or (base is None and request(api, f"/v1/sessions/{sid}/previews")):
        raise ValueError("Target must be idle, with an empty preview history for a root snapshot")
    attempt = request(api, f"/v1/sessions/{sid}/attempts", {
        "expected_input_revision": session["input_revision"],
        "base_preview_id": base, "goal": "导入已生成的 CAD 快照",
    })
    path = f"/v1/attempts/{attempt['id']}"
    revision = attempt["input_revision"]
    try:
        preview = request(api, path + "/previews", {
            "input_revision": revision, "complete": True, "snapshot": snapshot,
        })
    except HTTPError as error:
        if 400 <= error.code < 500:
            with suppress(HTTPError):
                request(api, path + "/finish", {"input_revision": revision, "outcome": "failed"})
        raise
    return sid, preview


def seed(api, fixture):
    sid, base, previews = None, None, []
    for version in ("fixture-v1", "fixture-v2"):
        sid, preview = archive(api, prepare(fixture / version, fixture / "source"), sid, base)
        previews.append(preview)
        base = preview["id"]
    return sid, previews


def read_catalog(path):
    if not path.exists():
        return {"project": "CAD 工作台", "sessions": []}
    catalog = json.loads(path.read_bytes())
    if not isinstance(catalog, dict) or not isinstance(catalog.get("sessions"), list):
        raise ValueError("Invalid workbench session catalog")
    return catalog


def register(path, sid, name, fixture=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        catalog = read_catalog(path)
        if any(row["id"] == sid for row in catalog["sessions"]):
            return
        row = {"id": sid, "name": name}
        if fixture:
            row["fixtureReplay"] = True
        catalog["sessions"].append(row)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
            temp = Path(file.name)
            try:
                json.dump(catalog, file, ensure_ascii=False)
                file.close()
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", type=Path)
    mode.add_argument("--snapshot", type=Path)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--session", type=lambda value: str(UUID(value)))
    parser.add_argument("--base", type=lambda value: str(UUID(value)))
    parser.add_argument("--name")
    args = parser.parse_args()
    try:
        if args.snapshot:
            origin = urlsplit(args.api)
            if (origin.scheme != "http" or origin.hostname not in {"localhost", "127.0.0.1", "::1"}
                    or origin.username or origin.password or origin.path not in ("", "/")
                    or origin.query or origin.fragment):
                raise ValueError("Import requires a local loopback HTTP origin")
            if not args.source or not args.catalog:
                raise ValueError("--snapshot requires --source and --catalog")
            read_catalog(args.catalog)
            prepared = prepare(args.snapshot, args.source)
            sid, preview = archive(args.api, prepared, args.session, args.base)
            try:
                register(args.catalog, sid, args.name or prepared[0]["part_id"])
            except (OSError, ValueError, KeyError) as error:
                raise ValueError(f"Snapshot archived at /?session={sid}, but catalog registration failed: {error}") from error
            print(json.dumps({"session": sid, "preview": preview["id"], "workbench_path": f"/?session={sid}"}))
        else:
            if args.catalog and any(row["name"] == "公开多工件样件" for row in read_catalog(args.catalog)["sessions"]):
                raise ValueError("The public multipart session is already listed")
            sid, previews = seed(args.api, args.fixture)
            if args.catalog:
                register(args.catalog, sid, "公开多工件样件", fixture=True)
            print(json.dumps({"session": sid, "previews": [preview["id"] for preview in previews]}))
    except HTTPError as error:
        parser.exit(1, f"Import API returned {error.code}: {error.read(2048).decode(errors='replace')}\n")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Import failed: {error}\n")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Start one selected-CAD workbench on loopback, with an explicit decision mode."""
import argparse
from contextlib import closing, contextmanager
import fcntl
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import re
import selectors
import signal
import sqlite3
import ssl
import stat
import subprocess
import sys
from threading import Event
from urllib.error import HTTPError
from urllib.parse import urlsplit
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
EXAMPLE = Path("/usr/share/freecad/examples/examples/PartDesignExample.FCStd")
FCSTD = "306020ed8e32439d9e211ee474dcdd59bb95dcfc9c43bcc68771ea9c675c7c85"
BREP = "b67e2d9ebfc48b871e7b35d27958d93d5a298876207f2efc4b144cebfb03979c"
SOURCE = "380248afc74e7d38ef616069e24475863457af117d8e7c17dcfc74b20092e469"
READBACK = "233e2efb6209e9d5d339742cc67d8c5e7c421373ef9c5afdb2c42181fcff1ec7"

# Use the workbench's existing loopback-only HTTP importer. No uploaded code
# or archived source is imported as a Python module.
_spec = importlib.util.spec_from_file_location("selected_seed", ROOT / "web/scripts/seed-multipart.py")
seed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed)


def partdesign(root):
    if (EXAMPLE.is_symlink() or not EXAMPLE.is_file() or EXAMPLE.stat().st_size != 51794
            or sha256(EXAMPLE.read_bytes()).hexdigest() != FCSTD):
        raise ValueError("缺少受信 Debian PartDesign 样件或原件摘要不符")
    try:
        from cad_samples.selected_drivers import PartDesignTools
    except ImportError as error:
        raise RuntimeError("此构建缺少 PartDesignTools，无法启动选区试算") from error
    tools = PartDesignTools(root)
    snapshot = root / "base/snapshot"
    manifest = json.loads((snapshot / "manifest.json").read_bytes())
    identity = manifest["identity"]
    if (identity["model_uid"] != "public-freecad-partdesign" or identity["part_id"] != "Body"
            or identity["version"] != "partdesign-v1" or identity["geometry_sha256"] != BREP
            or manifest["source"]["sha256"] != SOURCE or tools._version["fcstd_sha256"] != FCSTD
            or manifest["artifacts"]["readback.json"]["sha256"] != READBACK):
        raise ValueError("PartDesign 根档证据不符")
    return tools


def fresh(work, web, *, new_data=True):
    work = Path(os.path.abspath(work))
    if work.resolve() != work or work.is_relative_to(web):
        raise ValueError("工作目录不能使用符号链接或位于 Web 目录内")
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = work.stat()
    if mode.st_uid != os.getuid() or mode.st_mode & 0o077 or any(work.iterdir()):
        raise ValueError("请选择本用户所有、权限 0700 的全新空目录")
    # Exclusive mkdir also prevents two simultaneous launches.
    (work / ("data" if new_data else "resume")).mkdir(mode=0o700)
    return work


@contextmanager
def single_owner(data):
    """Coordinate launchers on one local data directory, including a cold restart."""
    fd = os.open(data, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("数据目录正在使用，请先停止原启动器") from None
        yield
    finally:
        os.close(fd)


def loopback(url):
    if not re.fullmatch(r"http://127\.0\.0\.1:[1-9]\d{0,4}", url) or not urlsplit(url).port:
        raise ValueError("API 没有绑定到本机 IPv4 回环地址")
    return url


@contextmanager
def bootstrap(api_bin, web_dir, data_dir):
    env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG", "XDG_CACHE_HOME",
                                      "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS") if k in os.environ}
    command = [str(api_bin), "--bind", "127.0.0.1:0", "--single-worker", "--cad-python", sys.executable,
               "--data-dir", str(data_dir), "--web-dir", str(web_dir)]
    with subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, text=True) as api:
        try:
            with selectors.DefaultSelector() as ready:
                ready.register(api.stdout, selectors.EVENT_READ)
                if not ready.select(40):
                    raise TimeoutError("等待本机引导 API 超时")
                line = api.stdout.readline().strip()
            if not line.startswith("LISTENING "):
                raise RuntimeError("本机引导 API 启动失败")
            yield loopback(line.removeprefix("LISTENING "))
        finally:
            api.terminate()
            try:
                api.wait(timeout=8)
            except subprocess.TimeoutExpired:
                api.kill()
                api.wait()


def checked_id(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("API 标识无效")
    return value


def default_session(url, project, sid):
    members = seed.request(url, f"/v1/projects/{project}/sessions")
    if (members["project_id"] != project or members["default_session_id"] != sid
            or [(m["project_id"], m["session_id"]) for m in members["items"]] != [(project, sid)]):
        raise ValueError("新项目与默认会话不匹配")
    state = seed.request(url, f"/v1/sessions/{sid}")
    if state["id"] != sid or state["state"] != "idle":
        raise ValueError("默认会话不可用")
    return state


def verify_archive(url, receipt, *, live, selected_mode=None):
    sid, project, pid = (receipt[k] for k in ("session_id", "project_id", "preview_id"))
    state = default_session(url, project, sid)
    previews = seed.request(url, f"/v1/sessions/{sid}/previews")
    version = seed.request(url, f"/v1/previews/{pid}/source-version")
    source = version["source"]
    if (state["current_preview_id"] != pid or state["current_attempt_id"] != receipt["attempt_id"]
            or state["input_revision"] != receipt["input_revision"]
            or (state.get("pcb_trial_available") is True) != live or len(previews) != 1
            or state.get("selected_agent_mode") != selected_mode
            or version["preview_id"] != pid or not source or source["parent_commit_id"] is not None
            or source["model_uid"] != state["model_uid"] or source["source_commit_id"] != receipt["source_commit_id"]
            or not any(f["name"] == "source/inventory.json" and f["sha256"] == receipt["inventory_sha256"]
                       for f in source["files"])):
        raise ValueError("API 能力、源提交或原版绑定核对失败")
    preview = previews[0]
    if (preview["session_id"] != sid or preview["id"] != pid or preview["base_preview_id"] is not None
            or preview["binding_status"] != "bound" or preview["cad_identity"] != receipt["cad_identity"]
            or preview["source_commit_id"] != receipt["source_commit_id"]
            or preview["input_revision"] != receipt["input_revision"]
            or preview["attempt_id"] != receipt["attempt_id"]
            or preview["snapshot"]["manifest_sha256"] != receipt["manifest_sha256"]):
        raise ValueError("正式预览与本次受信根档不匹配")


def verified_package(tools, root):
    """Validate a host-built root before passing it to either archive transport."""
    from cad_samples.freecad_pcb.archive import verify_files
    snapshot = root / "base/snapshot"
    version = tools._version
    if tools._base != snapshot:
        raise ValueError("宿主根目录或来源已变化")
    verify_files(snapshot, version)
    inspected = tools.inspect()
    index = json.loads((snapshot / "geometry-index.json").read_bytes())
    if (inspected["source_version"] != version or index["identity"] != version["identity"]
            or not any(face["reference"] == inspected["reference"] for face in index["faces"])):
        raise ValueError("原生选区与归档版本不匹配")
    package = seed.prepare(snapshot, root / "base/source")
    if package[0] != version["identity"] or package[1] is not None:
        raise ValueError("只能导入已核验的原版")
    return package


def verify_blank(url, receipt, *, live, create_pocket=False):
    sid = receipt["session_id"]
    state = default_session(url, receipt["project_id"], sid)
    if (state["input_revision"] != 0 or state["current_preview_id"] or state["current_attempt_id"]
            or state.get("selected_root") is not None
            or (state.get("pcb_trial_available") is True) != live
            or (state.get("selected_import_available") is True) != (live and not create_pocket)
            or (state.get("selected_create_available") is True) != (live and create_pocket)
            or state.get("selected_agent_mode") != ("responses-v1" if live else None)
            or seed.request(url, f"/v1/sessions/{sid}/messages")
            or seed.request(url, f"/v1/sessions/{sid}/previews")):
        raise ValueError("空白会话或本机建根授权与预期不符")


def blank_project(url):
    submission = str(uuid4())
    project = seed.request(url, "/v1/projects", {"submission_id": submission, "start": {"kind": "blank"}})
    pid = checked_id(project["project_id"])
    sid = checked_id(project["default_session_id"])
    receipt = dict(project_id=pid, session_id=sid, project_submission_id=submission,
                   workbench_path="/?session=" + sid)
    verify_blank(url, receipt, live=False)
    return receipt


def import_root(url, tools, root):
    package = verified_package(tools, root)
    version = tools._version
    receipt = blank_project(url)
    sid = receipt["session_id"]
    owner, preview = seed.archive(url, package, sid)
    if (owner != sid or not re.fullmatch("[0-9a-f]{40}", preview["source_commit_id"])
            or preview["input_revision"] != 1):
        raise ValueError("根档导入回执不匹配")
    receipt.update(schema="selected-cad-local/v1", attempt_id=checked_id(preview["attempt_id"]),
                   preview_id=checked_id(preview["id"]), source_commit_id=preview["source_commit_id"],
                   input_revision=preview["input_revision"], cad_identity=version["identity"],
                   manifest_sha256=version["manifest_sha256"], fcstd_sha256=version["fcstd_sha256"],
                   inventory_sha256=sha256((root / "base/source/inventory.json").read_bytes()).hexdigest())
    verify_archive(url, receipt, live=False)
    return receipt


def provider_files(web, access, ca):
    """Never forward the access token on the command line or into the bootstrap API."""
    def read(path, private):
        file = Path(os.path.abspath(path))
        if file.resolve() != file or file.is_relative_to(web) or not file.is_file():
            raise ValueError("口令和 CA 必须是 Web 目录外的普通文件，不能使用符号链接")
        with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            meta = os.fstat(stream.fileno())
            if (not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o022
                    or meta.st_size > (256 if private else 1024 * 1024)):
                raise ValueError("口令或 CA 的大小或权限不符合要求")
            if private and (meta.st_uid != os.getuid() or meta.st_mode & 0o077):
                raise ValueError("访问口令须保存在当前用户的私有文件中（0600）")
            data = stream.read(meta.st_size + 1)
        if len(data) != meta.st_size:
            raise ValueError("口令或 CA 文件已变化")
        return file, data

    if access is None:
        raise ValueError("--responses 需要 --provider-access-file")
    access_path, data = read(access, True)
    if not re.fullmatch(rb"[!-~]{32,256}", data.strip()):
        raise ValueError("访问口令须至少含 32 个可见 ASCII 字符，总文件不超过 256 字节")
    files = dict(provider_access_file=access_path)
    if ca is not None:
        ca_path, pem = read(ca, False)
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cadata=pem.decode("ascii"))
            if b"PRIVATE KEY" in pem or not context.cert_store_stats()["x509_ca"]:
                raise ValueError
        except (ssl.SSLError, ValueError, UnicodeError):
            raise ValueError("请提供有效 PEM CA 证书，不可包含私钥") from None
        files["provider_ca_file"] = ca_path
    return files


def build_paths(api_bin, web_dir):
    api = Path(api_bin).resolve(strict=True)
    web = Path(web_dir).resolve(strict=True)
    if not api.is_file() or not os.access(api, os.X_OK) or not (web / "index.html").is_file():
        raise ValueError("需要可信的 marker-api 可执行文件和生产 Web 构建")
    return api, web


@contextmanager
def local_demo(*, api_bin, web_dir, work_dir, producer=partdesign, host=None, agent_mode="replay-v1",
               provider_access_file=None, provider_ca_file=None, import_pocket=False, continue_pocket=False,
               create_pocket=False):
    """The CLI has no option for injecting a producer, a path to a model or a host."""
    api, web = build_paths(api_bin, web_dir)
    responses = agent_mode == "responses-v1"
    blank = import_pocket or create_pocket
    if create_pocket and (import_pocket or continue_pocket):
        raise ValueError("对话建根不能同时启用文件导入")
    if continue_pocket and not import_pocket:
        raise ValueError("新建续改会话须先启用矩形槽导入")
    if blank and (not responses or producer is not partdesign or host is not None):
        raise ValueError("空白建根只支持本机专用 Responses 会话")
    if not responses and (agent_mode != "replay-v1" or provider_access_file is not None or provider_ca_file is not None):
        raise ValueError("只有 --responses 可以使用口令和 CA")
    options = provider_files(web, provider_access_file, provider_ca_file) if responses else {}
    work = fresh(Path(work_dir), web)
    data, root = work / "data", work / "producer"
    if host is None:
        from cad_samples.freecad_pcb.bridge import local_api as host
    if blank:
        from cad_samples.freecad_pcb.bridge import PocketImport
        if continue_pocket or create_pocket:
            options["pocket_continuation"] = "live-v1"
    else:
        tools = producer(root)
    with bootstrap(api, web, data) as url:
        receipt = blank_project(url) if blank else import_root(url, tools, root)
    if blank:
        # Exactly one authority for the new session. Only the API may register its first root.
        receipt.update(schema="selected-cad-empty/v1")
        if create_pocket:
            receipt["create_kind"] = "rect-pocket-create-v1"
            tools = PocketImport(root, receipt["project_id"], receipt["session_id"], verified_package, create=True)
        else:
            receipt["import_kind"] = "rect-pocket-v1"
            tools = PocketImport(root, receipt["project_id"], receipt["session_id"], verified_package)
    with (work / "receipt.json").open("x", encoding="utf-8") as out:
        json.dump(receipt, out, ensure_ascii=False, indent=2)
        out.write("\n")
    if responses:
        options["agent_session_id"] = receipt["session_id"]
    with single_owner(data), host(
            tools, api_bin=api, web_dir=web, data_dir=data, project_id=receipt["project_id"],
            output_root=work / "trials", agent_mode=agent_mode, **options) as url:
        if blank:
            verify_blank(loopback(url), receipt, live=True, create_pocket=create_pocket)
        else:
            verify_archive(loopback(url), receipt, live=True, selected_mode=agent_mode if responses else None)
        yield url, receipt


def registered_root(data, project, sid):
    """Read only the configured owner's registration before any API recovery writes.

    This preflight does not grant edit access. The API checks the registered
    version, its files and individual confirmed parents in its own transactions.
    """
    db = data / "state.sqlite3"
    for path in (db, data / "state.sqlite3-wal", data / "state.sqlite3-shm", data / "state.sqlite3-journal"):
        if path != db and not os.path.lexists(path):
            continue
        meta = path.lstat()
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077 or meta.st_nlink != 1):
            raise ValueError("恢复只接受本用户的私有工作台数据")
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            matches = conn.execute(
                """SELECT i.root_id, g.commit_id, p.input_revision, a.manifest_sha256
                   FROM selected_imports i JOIN project_sessions m USING(project_id, session_id)
                   JOIN sessions s ON s.id=i.session_id AND s.current_preview_id=i.root_id
                   JOIN previews p ON p.id=i.root_id AND p.session_id=s.id
                   JOIN preview_snapshots a ON a.preview_id=p.id
                   JOIN preview_source_commits g ON g.preview_id=p.id
                   WHERE i.project_id=? AND i.session_id=? AND i.state='ready'
                     AND p.base_preview_id IS NULL AND p.input_revision=s.input_revision LIMIT 2""",
                (project, sid)).fetchall()
    except sqlite3.Error:
        raise ValueError("无法核对本机已登记的盲槽会话") from None
    if len(matches) != 1:
        raise ValueError("数据目录内没有与该项目、会话和当前根版匹配的导入记录")
    pid, commit, revision, manifest = matches[0]
    if (revision != 1 or not re.fullmatch("[0-9a-f]{40}", commit or "")
            or not re.fullmatch("[0-9a-f]{64}", manifest or "")):
        raise ValueError("已登记的根版身份不完整")
    return dict(preview_id=checked_id(pid), source_commit_id=commit, input_revision=revision, manifest_sha256=manifest)


def verify_resume(url, receipt):
    project, sid = receipt["project_id"], receipt["session_id"]
    members = seed.request(url, f"/v1/projects/{project}/sessions")
    state = seed.request(url, f"/v1/sessions/{sid}")
    root = state.get("selected_root") or {}
    if (members["project_id"] != project or not any(
            m["project_id"] == project and m["session_id"] == sid for m in members["items"])
            or state["id"] != sid or state["state"] != "idle" or root.get("kind") != "rect-pocket-v1"
            or state.get("selected_pocket_continuation") != "resume-v1"
            or state.get("selected_agent_mode") != "responses-v1" or state.get("selected_import_available")
            or state.get("selected_create_available")
            or not all(state.get(k) is True for k in (
                "pcb_trial_available", "pcb_trial_history_available", "selected_native_available"))
            or state["current_preview_id"] != receipt["preview_id"]
            or state["input_revision"] != receipt["input_revision"]
            or any(root.get(k) != receipt[k] for k in (
                "preview_id", "source_commit_id", "input_revision", "manifest_sha256"))):
        raise ValueError("恢复失败，请核对原项目、会话、根版本及专用续改能力")


@contextmanager
def resume_pocket(*, api_bin, web_dir, work_dir, data_dir, project_id, session_id,
                  provider_access_file, provider_ca_file=None):
    """Resume only a trusted, stopped API store. No import, bootstrap or producer discovery."""
    project, sid = checked_id(project_id), checked_id(session_id)
    api, web = build_paths(api_bin, web_dir)
    data, work = (Path(os.path.abspath(p)) for p in (data_dir, work_dir))
    if (data.resolve(strict=True) != data or not data.is_dir() or data.stat().st_uid != os.getuid()
            or data.stat().st_mode & 0o077 or data.is_relative_to(web) or web.is_relative_to(data)
            or work.is_relative_to(data) or data.is_relative_to(work)):
        raise ValueError("恢复需要已停机的私有数据目录，须与 Web 及新输出目录分开")
    options = provider_files(web, provider_access_file, provider_ca_file)
    with single_owner(data):
        root = registered_root(data, project, sid)
        from cad_samples.freecad_pcb.bridge import PocketResume, local_api
        work = fresh(work, web, new_data=False)
        receipt = dict(schema="selected-cad-resume/v1", project_id=project, session_id=sid,
                       workbench_path="/?session=" + sid, **root)
        with local_api(PocketResume(project, sid), api_bin=api, web_dir=web, data_dir=data,
                       project_id=project, agent_session_id=sid, output_root=work / "resume/trials",
                       agent_mode="responses-v1", pocket_continuation="resume-v1", **options) as url:
            verify_resume(loopback(url), receipt)
            with (work / "receipt.json").open("x", encoding="utf-8") as out:
                json.dump(receipt, out, indent=2)
                out.write("\n")
            yield url, receipt


def main():
    parser = argparse.ArgumentParser(description="本机可信 PartDesign 选区试算。须明确选择模式。", allow_abbrev=False)
    parser.add_argument("--api-bin", type=Path, required=True)
    parser.add_argument("--web-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--demo", action="store_true", help="显式允许本机离线提案，不调用在线模型")
    modes.add_argument("--responses", action="store_true", help="仅为指定本机会话启用 Responses 提案")
    pocket = parser.add_mutually_exclusive_group()
    pocket.add_argument("--create-pocket", action="store_true",
                        help="配合 --responses，在空会话对话新建居中矩形盲槽板，支持选面和候选续改")
    pocket.add_argument("--import-pocket", action="store_true", help="仅配合 --responses，在空会话按支持的矩形槽参数重建副本")
    pocket.add_argument("--resume-pocket", type=Path, metavar="DATA",
                        help="仅恢复本机工作台自己保存的已停机完整 data 目录，禁止使用外来数据库")
    parser.add_argument("--continue-pocket", action="store_true", help="配合 --import-pocket 允许从已选定的重建候选续改一步")
    parser.add_argument("--project-id", help="恢复指定的项目 UUID")
    parser.add_argument("--session-id", help="恢复指定的会话 UUID")
    parser.add_argument("--provider-access-file", type=Path, help="本用户私有的工作台访问口令文件")
    parser.add_argument("--provider-ca-file", type=Path, help="本机 HTTPS 测试用 PEM CA 证书")
    args = parser.parse_args()
    if args.create_pocket and not args.responses:
        parser.error("--create-pocket 须配合 --responses")
    if args.import_pocket and not args.responses:
        parser.error("--import-pocket 须配合 --responses")
    if args.continue_pocket and not args.import_pocket:
        parser.error("--continue-pocket 须配合 --import-pocket")
    if args.resume_pocket is not None:
        if not args.responses or not args.project_id or not args.session_id:
            parser.error("--resume-pocket 须提供 --responses、--project-id 和 --session-id")
    elif args.project_id is not None or args.session_id is not None:
        parser.error("只有 --resume-pocket 接受项目和会话标识")
    if args.responses and args.provider_access_file is None:
        parser.error("--responses 需要 --provider-access-file")
    if args.demo and (args.provider_access_file or args.provider_ca_file):
        parser.error("--demo 不接受模型访问口令或 CA")
    mode = "responses-v1" if args.responses else "replay-v1"
    os.umask(0o077)
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    try:
        options = dict(api_bin=args.api_bin, web_dir=args.web_dir, work_dir=args.work_dir,
                       provider_access_file=args.provider_access_file, provider_ca_file=args.provider_ca_file)
        if args.resume_pocket is not None:
            run = resume_pocket(**options, data_dir=args.resume_pocket,
                                project_id=args.project_id, session_id=args.session_id)
        else:
            run = local_demo(**options, agent_mode=mode, import_pocket=args.import_pocket,
                             continue_pocket=args.continue_pocket, create_pocket=args.create_pocket)
        with run as (url, receipt):
            if args.create_pocket:
                print("请描述板长、板宽、板厚和顶面居中矩形盲槽的长、宽、深，单位为毫米。无需上传文件。", flush=True)
            if args.import_pocket:
                print("请在空会话选择受支持的 FCStd，按参数重建副本。不会保留原工程的其他内容。", flush=True)
            if args.resume_pocket is not None:
                print("已恢复指定会话。请从已私有选定的盲槽候选续改，原始文件和根版保持不变。", flush=True)
            print("本机选区试算（responses-v1）。请在本次会话的模型设置中解锁。发送可能计费。按 Ctrl+C 退出。"
                  if args.responses else "本机离线演示（replay-v1），不调用在线模型。按 Ctrl+C 退出。", flush=True)
            print(url + receipt["workbench_path"], flush=True)
            while not stop.wait(5):
                session = seed.request(url, "/v1/sessions/" + receipt["session_id"])
                if (session.get("pcb_trial_available") is not True or
                        session.get("selected_agent_mode") != (mode if args.responses else None)
                        or (args.resume_pocket is not None and (
                            session.get("selected_pocket_continuation") != "resume-v1"
                            or session.get("current_preview_id") != receipt["preview_id"]))
                        or (args.create_pocket and session.get("selected_import_available"))
                        or (not args.create_pocket and session.get("selected_create_available"))
                        or ((args.continue_pocket or args.create_pocket) and session.get("selected_root")
                            and session.get("selected_pocket_continuation") != "live-v1")):
                    raise RuntimeError("本地试算宿主已离线或会话模式已变化")
    except HTTPError as error:
        parser.exit(1, f"本机 API 拒绝请求（HTTP {error.code}）。\n")
    except (OSError, ImportError, KeyError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"启动或运行失败。{error}\n")


if __name__ == "__main__":
    main()

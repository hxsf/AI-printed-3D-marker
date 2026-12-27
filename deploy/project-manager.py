#!/usr/bin/env python3
"""The only Docker client in the project-worker stack. Linux, Python 3.11+."""
import asyncio
import contextlib
from dataclasses import dataclass, field
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import struct
import sys
import time
from uuid import UUID, uuid4


API_UID = 10001
IDLE_SECONDS = 600
MIB = 1024 * 1024
# Plan exchanges have no cumulative deadline. Its two directions share one
# idle timer; a silent API is normal while the agent streams, and vice versa.
PLAN_IDLE_SECONDS = 180
# Maximum request and response bytes per frame, then total deadline in seconds.
BUDGET = {"plan": (6 * MIB, 4 * MIB, None), "stage": (4 * MIB, 4 * MIB, 30),
          "query": (16 * MIB, 4 * MIB, 60),
          "build": (64 * MIB, 12 * MIB, 90)}
AGENT = "/app/bin/cad-agent"
# Match Docker::build_source. Only this one-shot container executes project code.
SANDBOX = ("--pull", "never", "--read-only", "--cap-drop", "ALL",
           "--security-opt", "no-new-privileges", "--user", "65532:65532",
           "--ulimit", "cpu=45:50", "--ulimit", "nproc=32:32", "--ulimit", "fsize=8388608:8388608",
           "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777", "--log-driver", "none")
CAD = ("-i", "PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "XDG_CACHE_HOME=/tmp",
       "OMP_NUM_THREADS=1", "OPENBLAS_NUM_THREADS=1", "python", "-I", "-B",
       "/app/cad_samples/source_runner/__main__.py")


def header(line):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError
        return dict(pairs)

    if len(line) > 256 or not line.endswith(b"\n"):
        raise ValueError
    data = json.loads(line.decode("ascii"), object_pairs_hook=unique)
    if data == {"op": "reset"}:
        return "reset", None
    if not isinstance(data, dict) or data.keys() != {"op", "project", "attempt"}:
        raise ValueError
    key = data["project"], data["attempt"]
    if data["op"] not in (*BUDGET, "settle") or any(
            not isinstance(value, str) or str(UUID(value)) != value for value in key):
        raise ValueError
    return data["op"], key


def resource_id(value):
    if not re.fullmatch("[a-f0-9]{64}", value):
        raise ValueError
    return value


async def kill_cli(child):
    if child.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            child.kill()
    # Drain any paused pipe before waiting for the transport to close.
    with contextlib.suppress(OSError, TimeoutError):
        await asyncio.wait_for(child.communicate(), 3)


@dataclass
class Worker:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0
    last_used: float = field(default_factory=time.monotonic)
    token: str = ""
    cid: str = ""
    network: str = ""


class Manager:
    def __init__(self):
        self.stack = os.environ["MARKER_STACK_ID"]
        host = os.environ["DOCKER_HOST"]
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", self.stack) or not host.startswith("unix:///"):
            raise ValueError
        # Do not inherit contexts, registry credentials, or proxy configuration.
        self.env = {"DOCKER_HOST": host, "PATH": "/usr/local/bin:/usr/bin:/bin",
                    "DOCKER_CONFIG": "/nonexistent", "HOME": "/nonexistent"}
        self.scope = "project-v1." + self.stack
        self.workers = {}
        self.active = {}
        self.builds = {}  # run token -> immutable runner ID, or None during docker create
        self.pending = {}
        self.resetting = False
        self.clients = {}

    async def spawn(self, *args, interactive=False):
        return await asyncio.create_subprocess_exec(
            "docker", *args, env=self.env, stdin=asyncio.subprocess.PIPE if interactive else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=4 * MIB + 1)

    async def docker(self, *args):
        child = await self.spawn(*args)
        try:
            # VFS rootless daemons may need longer to copy the FreeCAD image.
            deadline = 90 if args[0] in ("create", "rm") else 15
            out, _ = await asyncio.wait_for(child.communicate(), deadline)
            if child.returncode:
                raise RuntimeError
            return out.decode("ascii").strip()
        except BaseException:
            await kill_cli(child)
            raise

    async def initialize(self):
        security = json.loads(await self.docker("info", "--format", "{{json .SecurityOptions}}"))
        if "name=rootless" not in security:
            raise RuntimeError
        details = await self.docker("image", "inspect", "--format", '{{.Id}} {{json (index .Config "Volumes")}}',
                                    "--", os.environ["MARKER_WORKER_IMAGE"])
        image, volumes = details.split(" ", 1)
        if not re.fullmatch("sha256:[a-f0-9]{64}", image) or json.loads(volumes):
            raise RuntimeError
        expected = os.environ["MARKER_IMAGE_TAG"]
        actual = await self.docker("image", "inspect", "--format",
                                   '{{index .Config.Labels "org.opencontainers.image.revision"}}', image)
        if not re.fullmatch("[0-9a-f]{40}", expected) or actual != expected:
            raise RuntimeError
        self.image = image
        await self.sweep()

    def labels_for(self, project, token):
        return ["--label", "io.marker.manager=" + self.scope,
                "--label", "io.marker.stack=" + self.stack,
                "--label", "io.marker.project=" + project,
                "--label", f"io.marker.run={self.scope}.{token}"]

    async def sweep(self, token=None, *, reconcile=False):
        # Use one exact scope filter, then remove by immutable ID, never by
        # project name. Even a per-call cleanup is scoped to this stack.
        label = f"io.marker.run={self.scope}.{token}" if token else "io.marker.manager=" + self.scope
        filters = ("--filter", "label=" + label)
        # A timed-out create may become visible after an empty token sweep.
        # Reconcile by immutable IDs, including resources from a previous
        # manager. Never reclaim an in-flight create or a reusable worker.
        for listing, remove, field_name in (
            (("ps", "-aq"), ("rm", "-f"), "cid"),
            (("network", "ls", "-q"), ("network", "rm"), "network"),
        ):
            if reconcile and self.resetting:
                return
            ids = await self.docker(*listing, "--no-trunc", *filters)
            stale = set(map(resource_id, ids.splitlines()))
            if reconcile:
                # Re-read the live set *after* the await. A create that has
                # not returned an ID may already be in this listing. Defer
                # that pass, but don't let a long planning turn block cleanup.
                if self.resetting or any(w.users and not w.cid for w in self.workers.values()):
                    return
                if field_name == "cid":
                    if None in self.builds.values():
                        continue
                    stale.difference_update(self.builds.values())
                stale.difference_update(getattr(w, field_name) for w in self.workers.values())
            if stale:
                await self.docker(*remove, *sorted(stale))

    async def discard(self, token, key, *, build_id=None):
        # Track uncertain creates/removals until a scoped sweep succeeds. A
        # disconnected CLI by itself does not stop a docker exec or CAD process.
        try:
            if build_id:
                await self.docker("rm", "-f", build_id)
            else:
                await self.sweep(token)
        except BaseException:
            self.pending[token] = key
            raise

    async def acquire(self, key):
        project, _ = key
        worker = self.workers.setdefault(project, Worker())
        worker.users += 1
        try:
            async with worker.lock:
                if worker.cid:
                    return worker
                worker.token = uuid4().hex
                name = f"marker-{self.stack}-{project}"
                labels = self.labels_for(project, worker.token)
                # A per-project bridge permits provider egress without joining
                # the API, broker or another project's private network.
                try:
                    network = resource_id(await self.docker("network", "create", "--driver", "bridge",
                                                            *labels, name))
                    cid = resource_id(await self.docker(
                        "create", "--name", name, *labels, *SANDBOX, "--network", network,
                        "--env", "HOME=/tmp", "--env", "TOKIO_WORKER_THREADS=2",
                        "--entrypoint", "/usr/bin/sleep", self.image, "infinity"))
                    await self.docker("start", cid)
                except BaseException:
                    await self.discard(worker.token, key)
                    raise
                worker.cid = cid
                worker.network = network
                return worker
        except BaseException:
            worker.users -= 1
            raise

    async def retire(self, worker, key, cid):
        async with worker.lock:
            if cid and cid == worker.cid:
                worker.cid = ""
                worker.network = ""
                await self.discard(worker.token, key)

    async def reap(self):
        reconcile_at = time.monotonic() + 60
        while True:
            await asyncio.sleep(15)
            if self.resetting:
                continue
            for project, worker in list(self.workers.items()):
                if not worker.users and time.monotonic() - worker.last_used >= IDLE_SECONDS:
                    with contextlib.suppress(Exception):
                        await self.retire(worker, (project, None), worker.cid)
                    if not worker.users and self.workers.get(project) is worker:
                        del self.workers[project]
            for token in list(self.pending):
                with contextlib.suppress(Exception):
                    await self.sweep(token)
                    self.pending.pop(token, None)
            if time.monotonic() >= reconcile_at:
                reconcile_at = time.monotonic() + 60
                with contextlib.suppress(Exception):
                    await self.sweep(reconcile=True)

    async def control(self, key):
        if self.resetting:
            raise RuntimeError
        if key is None:
            self.resetting = True
        try:
            # A stop may race cold creation and subsequent removal (up to
            # 90s each plus network and CLI cleanup). Never acknowledge a
            # half-cleaned attempt or retire the whole project on this wait.
            async with asyncio.timeout(300):
                while (self.active if key is None else key in self.active):
                    await asyncio.sleep(.05)
                if key is None:
                    await self.sweep()
                    self.workers.clear()
                    self.pending.clear()
                elif key in self.pending.values():
                    raise RuntimeError
        finally:
            if key is None:
                self.resetting = False

    async def invoke(self, op, key, reader, writer, accept):
        worker = child = None
        cid = None
        success = False
        token = uuid4().hex
        try:
            if op == "build":
                project, attempt = key
                self.builds[token] = None
                cid = resource_id(await self.docker(
                    "create", *self.labels_for(project, token), "--label", "io.marker.attempt=" + attempt,
                    *SANDBOX, "--interactive", "--network", "none", "--entrypoint", "/usr/bin/env",
                    self.image, *CAD))
                self.builds[token] = cid
                command = ("start", "--attach", "--interactive", cid)
            else:
                worker = await self.acquire(key)
                cid = worker.cid
                command = (("exec", "-i", cid, "python", "-I", "-B", "/app/cad_samples/review/project.py")
                           if op == "query" else ("exec", "-i", cid, AGENT, op))
            if reader.at_eof():
                raise ConnectionError
            child = await self.spawn(*command, interactive=True)
            await accept()
            async with asyncio.timeout(BUDGET[op][2]) as deadline:
                response = await proxy(op, reader, writer, child, deadline)
                if op == "build":
                    state = await self.docker("inspect", "--format",
                                              "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}", cid)
                    if state != "exited 0 false":
                        raise RuntimeError
            success = True
        finally:
            try:
                if op == "build":
                    await self.discard(token, key, build_id=cid)
                elif worker is not None and not success:
                    await self.retire(worker, key, cid)
            finally:
                if op == "build":
                    self.builds.pop(token, None)
                if worker is not None:
                    worker.users -= 1
                    worker.last_used = time.monotonic()
                if child is not None and child.returncode is None:
                    await kill_cli(child)
        if response:
            writer.write(response)
            await asyncio.wait_for(writer.drain(), 10)

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.clients[task] = writer
        accepted = False

        async def accept():
            nonlocal accepted
            accepted = True
            writer.write(b"OK\n")
            await writer.drain()

        try:
            peer = writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", peer)[1] != API_UID:
                return  # A manager health probe only connects to the socket.
            line = await asyncio.wait_for(reader.readline(), 5)
            if not line:
                return
            op, key = header(line)
            if op in ("reset", "settle"):
                await self.control(key)
                await accept()
                return
            if self.resetting or any(owner[0] == key[0] for owner in self.pending.values()):
                raise RuntimeError
            self.active[key] = self.active.get(key, 0) + 1
            try:
                await self.invoke(op, key, reader, writer, accept)
            finally:
                self.active[key] -= 1
                if not self.active[key]:
                    del self.active[key]
        except Exception:
            # Never print the request, the CLI diagnostics or provider data.
            if not accepted and not writer.is_closing():
                writer.write(b"ERR\n")
        finally:
            writer.close()
            self.clients.pop(task, None)


async def proxy(op, reader, writer, child, deadline):
    """Stream progress and tool calls, but release all final results only after exit."""
    max_input, max_output, _ = BUDGET[op]
    sent = False

    def plan_activity():
        # Only complete frames count. Partial lines and blocked pipes must
        # eventually cancel both relay tasks and retire the worker.
        if not deadline.expired():
            deadline.reschedule(asyncio.get_running_loop().time() + PLAN_IDLE_SECONDS)

    if op == "plan":
        plan_activity()

    async def feed():
        nonlocal sent
        if op == "plan":
            while line := await reader.readline():
                if not line.endswith(b"\n") or len(line) > max_input + 1:
                    raise ValueError
                child.stdin.write(line)
                await child.stdin.drain()
                plan_activity()
                sent = True
            child.stdin.close()
            return
        # Stream large native files directly. API leaves its write half open,
        # so close the child's stdin at LF and keep watching for disconnect.
        size = 0
        while chunk := await reader.read(65536):
            size += len(chunk)
            if size > max_input + 1 or (b"\n" in chunk and chunk.index(b"\n") != len(chunk) - 1):
                raise ValueError
            child.stdin.write(chunk)
            await child.stdin.drain()
            if chunk.endswith(b"\n"):
                sent = True
                child.stdin.close()
                await reader.read(1)
                return

    async def receive():
        if op == "plan":
            data = None
            while line := await child.stdout.readline():
                if data is not None or len(line) > max_output + 1 or not line.endswith(b"\n"):
                    raise ValueError
                frame = json.loads(line)
                if not isinstance(frame, dict) or len(frame) != 1:
                    raise ValueError
                plan_activity()
                if "done" in frame:
                    # The API treats this frame followed by EOF as a decision.
                    # Hold its original bytes until docker exec has succeeded.
                    data = line
                    child.stdin.close()
                    continue
                writer.write(line)
                await writer.drain()
            if data is None:
                raise RuntimeError
        else:
            data = bytearray()
            while chunk := await child.stdout.read(65536):
                if len(data) + len(chunk) > max_output + (op == "stage"):
                    raise ValueError
                data.extend(chunk)
            if not data or len(data) > max_output and not data.endswith(b"\n"):
                raise ValueError
        if await child.wait() != 0 or not sent:
            raise RuntimeError
        return data

    send = asyncio.create_task(feed())
    reply = asyncio.create_task(receive())
    try:
        done, _ = await asyncio.wait((send, reply), return_when=asyncio.FIRST_COMPLETED)
        if send in done:
            await send
            if op != "plan":
                raise ConnectionError
            # A client may close immediately after receiving the final frame.
            return await asyncio.wait_for(reply, .5)
        return await reply
    finally:
        send.cancel()
        reply.cancel()
        await asyncio.gather(send, reply, return_exceptions=True)


async def main():
    path = Path(os.environ.get("MARKER_BROKER_SOCKET", "/run/marker/manager.sock"))
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
    info = os.fstat(parent)
    mode = stat.S_IMODE(info.st_mode)
    if not path.is_absolute() or info.st_uid != API_UID or mode not in (0o700, 0o770):
        raise PermissionError
    if os.geteuid() != API_UID and (mode != 0o770 or info.st_gid != API_UID or os.getegid() != API_UID):
        raise PermissionError
    if path.exists():
        if not stat.S_ISSOCK(path.lstat().st_mode):
            raise PermissionError
        path.unlink()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    manager = Manager()
    await manager.initialize()
    os.umask(0o117)
    server = await asyncio.start_unix_server(manager.handle, path=path, limit=6 * MIB + 1)
    try:
        reaper = asyncio.create_task(manager.reap())
        await stop.wait()
    finally:
        manager.resetting = True
        server.close()
        path.unlink(missing_ok=True)
        reaper.cancel()
        for writer in manager.clients.values():
            writer.transport.abort()
        await asyncio.gather(reaper, *manager.clients, return_exceptions=True)
        await manager.sweep()
        os.close(parent)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        sys.exit("Project manager unavailable. Check socket ownership, stack ID, rootless daemon and local worker image.")

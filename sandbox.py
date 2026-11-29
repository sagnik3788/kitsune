import asyncio
import argparse
import ctypes
import hashlib
import io
import json
import math
import os
import pwd
import re
import resource
import secrets
import shutil
import socket
import struct
import subprocess
import tarfile
import tempfile
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_EXPANDED_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 10_000
MAX_PATH_BYTES = 4096
MAX_FILE_BYTES = MAX_EXPANDED_BYTES
_FORBIDDEN_NAMES = {".git", ".opencode", "opencode.json", "opencode.jsonc"}
MAX_MESSAGE = 8 * 1024 * 1024
DEFAULT_TIMEOUT = 10.0
MAX_ENVELOPE = 1024
CHECKPOINT_OPERATION = "checkpoint"
_MESSAGE_HEADER = struct.Struct("!I")
_HANDSHAKE = re.compile(rb"OK ([1-9][0-9]{0,4})\n\Z")
_NONCE = re.compile(r"[0-9a-f]{64}\Z")
TASK_PORT = 7000
HOST_CID = 2
VMADDR_CID_ANY = getattr(socket, "VMADDR_CID_ANY", -1)
TASK_VM_STARTUP_TIMEOUT = 15.0
TASK_VM_MAX_LIFETIME = 3600.0
TASK_VM_READINESS_TIMEOUT = 30.0
TASK_VM_EXCHANGE_TIMEOUT = 10.0
MAX_TASK_PROMPT_BYTES = 32 * 1024
MAX_TASK_ENVELOPE = 64 * 1024
MAX_TASK_ARGV = 128
MAX_TASK_ARG_BYTES = 4096
MAX_TASK_OUTPUT = 48 * 1024
TASK_PHASE_TIMEOUT = 300.0
TASK_CHECK_TIMEOUT = 120.0
TASK_ALLOWED_TOOLS = ("read", "grep", "glob", "edit", "write")

def validate_checkpoint(raw: bytes) -> str:
    if not isinstance(raw, bytes) or len(raw) > MAX_ARCHIVE_BYTES:
        raise ValueError("checkpoint must be bytes within the archive limit")
    seen: dict[str, bool] = {}
    descendants: set[str] = set()
    expanded = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
            for entry_count, member in enumerate(archive, 1):
                if entry_count > MAX_ENTRIES:
                    raise ValueError("checkpoint entry count exceeds limit")
                name = member.name
                if not isinstance(name, str) or not name or "\0" in name or "\\" in name:
                    raise ValueError("invalid checkpoint path")
                if name.startswith("/") or len(name.encode("utf-8", "strict")) > MAX_PATH_BYTES:
                    raise ValueError("absolute or oversized checkpoint path")
                parts = name.split("/")
                if parts[-1] == "":
                    parts.pop()
                if not parts or any(part in ("", ".", "..") for part in parts):
                    raise ValueError("ambiguous or traversing checkpoint path")
                if any(part in _FORBIDDEN_NAMES for part in parts):
                    raise ValueError("repository metadata and OpenCode control paths are not checkpoint content")
                if member.isdir():
                    is_dir = True
                    if member.type != tarfile.DIRTYPE or member.size != 0:
                        raise ValueError("invalid checkpoint directory entry")
                elif member.isfile():
                    is_dir = False
                    if member.type != tarfile.REGTYPE:
                        raise ValueError("only exact regular files are allowed")
                    if member.size < 0 or member.size > MAX_FILE_BYTES:
                        raise ValueError("checkpoint file size exceeds limit")
                    expanded += member.size
                    if expanded > MAX_EXPANDED_BYTES:
                        raise ValueError("checkpoint expanded size exceeds limit")
                    if member.sparse is not None:
                        raise ValueError("sparse files are not allowed")
                else:
                    raise ValueError("links and special checkpoint entries are not allowed")
                if member.mode & 0o7000 or member.uid != 0 or member.gid != 0:
                    raise ValueError("dangerous checkpoint metadata")
                if any(key not in ("path", "mtime", "comment") for key in member.pax_headers):
                    raise ValueError("unsupported extended tar metadata")
                normalized = "/".join(parts)
                if normalized in seen:
                    raise ValueError("duplicate checkpoint path")
                for index in range(1, len(parts)):
                    parent_path = "/".join(parts[:index])
                    descendants.add(parent_path)
                    if parent_path in seen and not seen[parent_path]:
                        raise ValueError("file-parent path conflict")
                if not is_dir and normalized in descendants:
                    raise ValueError("file-parent path conflict")
                seen[normalized] = is_dir
                if member.isfile():
                    source = archive.extractfile(member)
                    if source is None:
                        raise ValueError("unreadable checkpoint entry")
                    remaining = member.size
                    while remaining:
                        chunk = source.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise ValueError("truncated checkpoint entry")
                        remaining -= len(chunk)
            trailer = raw[archive.offset:]
            if len(trailer) < 1024 or len(trailer) % 512 or any(trailer):
                raise ValueError("checkpoint must end with zero tar end blocks and no trailing data")
    except (tarfile.TarError, OSError, UnicodeError) as exc:
        raise ValueError("invalid uncompressed tar checkpoint") from exc
    return hashlib.sha256(raw).hexdigest()


def _validate_task_identity(task_id, epoch, nonce):
    if not isinstance(task_id, str):
        raise ValueError("task id must be a UUID")
    try:
        parsed_uuid = uuid.UUID(task_id)
    except (ValueError, AttributeError) as exc:
        raise ValueError("task id must be a UUID") from exc
    if str(parsed_uuid) != task_id:
        raise ValueError("task UUID must use canonical lowercase form")
    if type(epoch) is not int or epoch <= 0:
        raise ValueError("epoch must be a positive integer")
    if not isinstance(nonce, str) or _NONCE.fullmatch(nonce) is None:
        raise ValueError("nonce must be 32 random bytes in lowercase hex")
    return {"task_id": task_id, "epoch": epoch, "nonce": nonce}


def encode_envelope(task_id: str, epoch: int, nonce: str) -> bytes:
    identity = _validate_task_identity(task_id, epoch, nonce)
    encoded = json.dumps({**identity, "operation": CHECKPOINT_OPERATION},
                         sort_keys=True, separators=(",", ":")).encode("ascii")
    if len(encoded) > MAX_ENVELOPE:
        raise ValueError("application envelope exceeds limit")
    return encoded


def _unique_json_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate envelope field")
        value[key] = item
    return value


def parse_envelope(encoded: bytes) -> dict:
    if not isinstance(encoded, bytes) or not 0 < len(encoded) <= MAX_ENVELOPE:
        raise ValueError("invalid application envelope size")
    try:
        value = json.loads(encoded, object_pairs_hook=_unique_json_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid application envelope") from exc
    if not isinstance(value, dict) or set(value) != {"task_id", "epoch", "nonce", "operation"}:
        raise ValueError("invalid application envelope fields")
    if value["operation"] != CHECKPOINT_OPERATION:
        raise ValueError("unsupported checkpoint operation")
    return {**_validate_task_identity(value["task_id"], value["epoch"], value["nonce"]),
            "operation": CHECKPOINT_OPERATION}


def _check_message_limit(max_size: int) -> None:
    if type(max_size) is not int or not 0 <= max_size <= MAX_MESSAGE:
        raise ValueError("message limit must be between zero and 8 MiB")


def frame_message(payload: bytes, *, max_size: int = MAX_MESSAGE) -> bytes:
    _check_message_limit(max_size)
    if not isinstance(payload, bytes) or len(payload) > max_size:
        raise ValueError("message exceeds configured limit")
    return _MESSAGE_HEADER.pack(len(payload)) + payload


def parse_message_header(header: bytes, *, max_size: int = MAX_MESSAGE) -> int:
    _check_message_limit(max_size)
    if not isinstance(header, bytes) or len(header) != _MESSAGE_HEADER.size:
        raise ValueError("message header must be exactly four bytes")
    size, = _MESSAGE_HEADER.unpack(header)
    if size > max_size:
        raise ValueError("message exceeds configured limit")
    return size


async def _read_stream_exact(reader: asyncio.StreamReader, size: int) -> bytes:
    try:
        return await reader.readexactly(size)
    except asyncio.IncompleteReadError as exc:
        raise ConnectionError("truncated vsock protocol message") from exc


async def send_message(writer: asyncio.StreamWriter, payload: bytes, *,
                       max_size: int = MAX_MESSAGE) -> None:
    writer.write(frame_message(payload, max_size=max_size))
    await writer.drain()


async def receive_message(reader: asyncio.StreamReader, *,
                          max_size: int = MAX_MESSAGE) -> bytes:
    size = parse_message_header(await _read_stream_exact(reader, 4), max_size=max_size)
    return await _read_stream_exact(reader, size)


class VsockNotReady(ConnectionError):
    pass


async def _open_vsock(path: str, port: int, timeout: float):
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValueError("vsock UDS path must be absolute")
    if type(port) is not int or not 1 <= port <= 0xFFFFFFFF:
        raise ValueError("invalid guest vsock port")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and positive")
    try:
        reader, writer = await asyncio.open_unix_connection(path, limit=64)
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise VsockNotReady("vsock UDS is not accepting connections") from exc
    try:
        writer.write(f"CONNECT {port}\n".encode("ascii"))
        await writer.drain()
        try:
            reply = await reader.readuntil(b"\n")
        except asyncio.IncompleteReadError as exc:
            if not exc.partial:
                raise VsockNotReady("vsock listener is not ready") from exc
            raise ConnectionError("truncated vsock proxy handshake") from exc
        match = _HANDSHAKE.fullmatch(reply)
        if match is None or int(match.group(1)) > 65535:
            raise ConnectionError("invalid vsock proxy handshake")
        return reader, writer
    except (ConnectionResetError, BrokenPipeError) as exc:
        writer.close()
        raise VsockNotReady("vsock listener closed before its handshake reply") from exc
    except asyncio.LimitOverrunError as exc:
        writer.close()
        raise ConnectionError("invalid vsock proxy handshake") from exc
    except BaseException:
        writer.close()
        raise


async def exchange_checkpoint(path: str, port: int, checkpoint: bytes, *,
                              task_id: str, epoch: int,
                              max_size: int = MAX_MESSAGE,
                              timeout: float = DEFAULT_TIMEOUT) -> bytes:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be finite and positive")
    reader = writer = None
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await _open_vsock(path, port, timeout)
            nonce = secrets.token_hex(32)
            expected = {**_validate_task_identity(task_id, epoch, nonce),
                        "operation": CHECKPOINT_OPERATION}
            await send_message(writer, encode_envelope(task_id, epoch, nonce), max_size=MAX_ENVELOPE)
            await send_message(writer, checkpoint, max_size=max_size)
            if parse_envelope(await receive_message(reader, max_size=MAX_ENVELOPE)) != expected:
                raise ConnectionError("checkpoint response identity mismatch")
            return await receive_message(reader, max_size=max_size)
    finally:
        if writer is not None:
            writer.close()
            try:
                async with asyncio.timeout(min(timeout, 0.25)):
                    await writer.wait_closed()
            except (OSError, TimeoutError, asyncio.CancelledError):
                pass


def _task_request(operation: str, task_id: str, epoch: int, **values) -> tuple[str, bytes]:
    nonce = secrets.token_hex(32)
    identity = _validate_task_identity(task_id, epoch, nonce)
    envelope = {**identity, "operation": operation, **values}
    encoded = json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_TASK_ENVELOPE:
        raise ValueError("task request envelope exceeds limit")
    return nonce, encoded


def _parse_task_response(encoded: bytes, expected: dict) -> dict:
    if not isinstance(encoded, bytes) or not 0 < len(encoded) <= MAX_TASK_ENVELOPE:
        raise ValueError("invalid task response envelope size")
    try:
        value = json.loads(encoded, object_pairs_hook=_unique_json_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid task response envelope") from exc
    fields = set(expected)
    if expected["operation"] == "task_check":
        fields.add("exit_code")
    if (not isinstance(value, dict) or set(value) != fields
            or any(value.get(key) != item for key, item in expected.items())):
        raise ConnectionError("task response identity mismatch")
    return value


async def _task_exchange(path: str, task_id: str, epoch: int, operation: str,
                         checkpoint: bytes, values: dict, timeout: float) -> tuple[dict, bytes]:
    validate_checkpoint(checkpoint)
    nonce, request = _task_request(operation, task_id, epoch, **values)
    expected = {"task_id": task_id, "epoch": epoch, "nonce": nonce,
                "operation": operation}
    reader = writer = None
    try:
        async with asyncio.timeout(timeout):
            readiness_deadline = time.monotonic() + min(30.0, timeout)
            while reader is None:
                remaining = readiness_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("guest task service did not become ready")
                try:
                    reader, writer = await _open_vsock(path, TASK_PORT, remaining)
                except VsockNotReady:
                    await asyncio.sleep(min(0.1, max(0.0, readiness_deadline - time.monotonic())))
            await send_message(writer, request, max_size=MAX_TASK_ENVELOPE)
            await send_message(writer, checkpoint, max_size=MAX_MESSAGE)
            response = _parse_task_response(
                await receive_message(reader, max_size=MAX_TASK_ENVELOPE), expected)
            payload = await receive_message(reader, max_size=MAX_MESSAGE)
            return response, payload
    finally:
        if writer is not None:
            writer.close()
            try:
                async with asyncio.timeout(0.25):
                    await writer.wait_closed()
            except (OSError, TimeoutError, asyncio.CancelledError):
                pass


async def run_task_phase(path: str, *, task_id: str, epoch: int, checkpoint: bytes,
                         prompt: str, tools: list[str]) -> bytes:
    if not isinstance(prompt, str) or len(prompt.encode("utf-8")) > MAX_TASK_PROMPT_BYTES:
        raise ValueError("task prompt exceeds limit")
    if (not isinstance(tools, list) or len(tools) > len(TASK_ALLOWED_TOOLS)
            or any(not isinstance(tool, str) or tool not in TASK_ALLOWED_TOOLS for tool in tools)
            or len(set(tools)) != len(tools)):
        raise ValueError("unsupported task tool set")
    _, response = await _task_exchange(
        path, task_id, epoch, "task_phase", checkpoint,
        {"prompt": prompt, "tools": tools}, TASK_PHASE_TIMEOUT + 60.0,
    )
    validate_checkpoint(response)
    return response


async def run_task_check(path: str, *, task_id: str, epoch: int, checkpoint: bytes,
                         argv: list[str]) -> int:
    if (not isinstance(argv, list) or not argv or len(argv) > MAX_TASK_ARGV
            or any(not isinstance(arg, str) or not arg or len(arg.encode("utf-8")) > MAX_TASK_ARG_BYTES
                   for arg in argv)):
        raise ValueError("invalid trusted check argv")
    response, output = await _task_exchange(
        path, task_id, epoch, "task_check", checkpoint, {"argv": argv},
        TASK_CHECK_TIMEOUT + 60.0,
    )
    if len(output) > MAX_TASK_OUTPUT:
        raise ValueError("task check output exceeds limit")
    code = response.get("exit_code")
    if type(code) is not int or not 0 <= code <= 255:
        raise ValueError("invalid task check exit code")
    return code


def restore_checkpoint(checkpoint: bytes, scratch_root: str | os.PathLike) -> Path:
    validate_checkpoint(checkpoint)
    root = Path(scratch_root)
    root.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix="task-", dir=root))
    try:
        with tarfile.open(fileobj=io.BytesIO(checkpoint), mode="r:") as archive:
            for member in archive:
                target = workspace.joinpath(*member.name.rstrip("/").split("/"))
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    target.chmod(0o700)
                elif member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = archive.extractfile(member)
                    if source is None:
                        raise ValueError("unreadable checkpoint entry")
                    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                    if hasattr(os, "O_NOFOLLOW"):
                        flags |= os.O_NOFOLLOW
                    fd = os.open(target, flags, 0o700 if member.mode & 0o111 else 0o600)
                    with os.fdopen(fd, "wb") as output:
                        remaining = member.size
                        while remaining:
                            chunk = source.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise ValueError("truncated checkpoint entry")
                            output.write(chunk)
                            remaining -= len(chunk)
        return workspace
    except BaseException:
        shutil.rmtree(workspace, ignore_errors=True)
        raise


def capture_workspace(workspace: str | os.PathLike, *, quiesced: bool) -> bytes:
    if quiesced is not True:
        raise ValueError("workspace capture requires a quiesced workload")
    base = Path(workspace)
    if not base.is_dir():
        raise ValueError("workspace must be a directory")
    output = io.BytesIO()
    expanded = count = 0
    with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for current, dirs, files in os.walk(base, topdown=True, followlinks=False):
            current_path = Path(current)
            dirs.sort()
            files.sort()
            for name in list(dirs):
                path = current_path / name
                if path.is_symlink() or not path.is_dir():
                    raise ValueError("workspace contains a link or special entry")
                count += 1
                if count > MAX_ENTRIES:
                    raise ValueError("workspace entry count exceeds limit")
                info = tarfile.TarInfo(path.relative_to(base).as_posix() + "/")
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mtime = 0
                archive.addfile(info)
            for name in files:
                path = current_path / name
                if path.is_symlink() or not path.is_file():
                    raise ValueError("workspace contains a link or special entry")
                count += 1
                if count > MAX_ENTRIES:
                    raise ValueError("workspace entry count exceeds limit")
                before = path.stat(follow_symlinks=False)
                if before.st_size > MAX_EXPANDED_BYTES or expanded + before.st_size > MAX_EXPANDED_BYTES:
                    raise ValueError("workspace expanded size exceeds limit")
                expanded += before.st_size
                info = tarfile.TarInfo(path.relative_to(base).as_posix())
                info.size = before.st_size
                info.mode = 0o755 if before.st_mode & 0o111 else 0o644
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mtime = 0
                with path.open("rb") as source:
                    archive.addfile(info, source)
                if path.stat(follow_symlinks=False).st_size != before.st_size:
                    raise ValueError("workspace changed during capture")
                if output.tell() > MAX_ARCHIVE_BYTES:
                    raise ValueError("workspace archive exceeds limit")
    raw = output.getvalue()
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise ValueError("workspace archive exceeds limit")
    validate_checkpoint(raw)
    return raw


def _parse_task_request(encoded: bytes) -> dict:
    if not isinstance(encoded, bytes) or not 0 < len(encoded) <= MAX_TASK_ENVELOPE:
        raise ValueError("invalid task request envelope size")
    try:
        request = json.loads(encoded, object_pairs_hook=_unique_json_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid task request envelope") from exc
    if not isinstance(request, dict):
        raise ValueError("task request must be an object")
    operation = request.get("operation")
    fields = {
        "task_phase": {"task_id", "epoch", "nonce", "operation", "prompt", "tools"},
        "task_check": {"task_id", "epoch", "nonce", "operation", "argv"},
    }
    if not isinstance(operation, str) or operation not in fields or set(request) != fields[operation]:
        raise ValueError("invalid task request fields")
    identity = _validate_task_identity(request["task_id"], request["epoch"], request["nonce"])
    if operation == "task_phase":
        prompt, tools = request["prompt"], request["tools"]
        if not isinstance(prompt, str) or len(prompt.encode("utf-8")) > MAX_TASK_PROMPT_BYTES:
            raise ValueError("task prompt exceeds limit")
        if (not isinstance(tools, list) or len(tools) > len(TASK_ALLOWED_TOOLS)
                or any(not isinstance(tool, str) or tool not in TASK_ALLOWED_TOOLS for tool in tools)
                or len(set(tools)) != len(tools)):
            raise ValueError("unsupported task tool set")
        return {**identity, "operation": operation, "prompt": prompt, "tools": tools}
    argv = request["argv"]
    if (not isinstance(argv, list) or not argv or len(argv) > MAX_TASK_ARGV
            or any(not isinstance(arg, str) or not arg or len(arg.encode("utf-8")) > MAX_TASK_ARG_BYTES
                   for arg in argv)):
        raise ValueError("invalid check argv")
    return {**identity, "operation": operation, "argv": argv}


def _root_owned_readonly(path: Path) -> os.stat_result:
    metadata = path.stat()
    if not path.is_file() or path.is_symlink() or metadata.st_uid != 0 or metadata.st_mode & 0o022:
        raise RuntimeError(f"trusted guest file is not root-owned and immutable: {path}")
    for parent in path.parents:
        parent_stat = parent.stat()
        if parent.is_symlink() or parent_stat.st_uid != 0 or parent_stat.st_mode & 0o022:
            raise RuntimeError(f"trusted guest path has an unsafe parent: {parent}")
    return metadata


def _task_opencode_configuration(tools: list[str]) -> tuple[str, str]:
    binary = Path("/usr/bin/opencode")
    config_path = Path("/etc/kitsune/opencode.json")
    _root_owned_readonly(binary)
    _root_owned_readonly(config_path)
    try:
        config = json.loads(config_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("invalid trusted OpenCode config") from exc
    if not isinstance(config, dict) or set(config) != {"model_endpoint", "model_id"}:
        raise RuntimeError("trusted OpenCode config has unsupported fields")
    endpoint = config["model_endpoint"]
    from urllib.parse import urlparse
    parsed = urlparse(endpoint) if isinstance(endpoint, str) else None
    if (parsed is None or parsed.scheme not in ("http", "https")
            or parsed.hostname not in ("127.0.0.1", "localhost", "::1") or not parsed.port
            or parsed.username is not None or parsed.password is not None):
        raise RuntimeError("a guest-local model endpoint must be configured")
    if parsed.scheme != "http" or parsed.port is None:
        raise RuntimeError("task model endpoint must use loopback HTTP with an explicit port")
    model_id = config["model_id"]
    if (not isinstance(model_id, str) or not model_id or len(model_id) > 64
            or re.fullmatch(r"[A-Za-z0-9_-]+", model_id) is None):
        raise RuntimeError("trusted OpenCode model id is invalid")
    if (any(name not in TASK_ALLOWED_TOOLS for name in tools)
            or ("edit" in tools) != ("write" in tools)):
        raise RuntimeError("unsupported requested OpenCode tool")
    expected = {"*": "deny"}
    for name in tools:
        permission_tool = "edit" if name in ("edit", "write") else name
        if permission_tool in expected:
            continue
        expected[permission_tool] = "allow"
    model_name = f"kitsune/{model_id}"
    opencode_config = {
        "model": model_name,
        "provider": {"kitsune": {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Kitsune loopback",
            "options": {"baseURL": endpoint},
            "models": {model_id: {"name": model_id}},
        }},
        "permission": {"*": "deny", **{key: "allow" for key in expected if key != "*"}},
        "plugin": [],
    }
    return str(binary), json.dumps(opencode_config, separators=(",", ":"))


def _task_cgroup_root() -> Path:
    raw = os.environ.get("KITSUNE_TASK_CGROUP_ROOT", "")
    if not raw:
        raise RuntimeError("KITSUNE_TASK_CGROUP_ROOT must provide delegated cgroup v2 storage")
    root = Path(raw).resolve(strict=True)
    mount = Path("/sys/fs/cgroup").resolve(strict=True)
    if root == mount or not root.is_relative_to(mount):
        raise RuntimeError("task cgroup root must be a dedicated cgroup v2 child")
    if root.stat().st_uid != 0 or root.stat().st_mode & 0o022 or not (root / "cgroup.procs").exists():
        raise RuntimeError("task cgroup root is not trusted cgroup v2 storage")
    required = ("cgroup.kill", "cgroup.events", "memory.max", "memory.swap.max", "pids.max", "cpu.max")
    if any(not (root / name).exists() for name in required):
        raise RuntimeError("kernel must provide cgroup kill, memory, process, and CPU controls")
    return root


def _cgroup_populated(path: Path) -> bool:
    events = (path / "cgroup.events").read_text()
    value = next((line.split()[1] for line in events.splitlines()
                  if line.startswith("populated ")), None)
    if value not in ("0", "1"):
        raise RuntimeError("invalid cgroup.events")
    return value == "1"


def _stop_cgroup(path: Path) -> None:
    (path / "cgroup.kill").write_text("1")
    deadline = time.monotonic() + 2.0
    while _cgroup_populated(path):
        if time.monotonic() >= deadline:
            raise RuntimeError("task process tree did not quiesce")
        time.sleep(0.02)
    path.rmdir()


def _own_workspace(workspace: Path, uid: int, gid: int) -> None:
    for current, dirs, files in os.walk(workspace):
        os.chown(current, uid, gid)
        for name in dirs + files:
            os.chown(Path(current) / name, uid, gid, follow_symlinks=False)


def _run_task_child(workspace: Path, argv: list[str], timeout: float, *,
                    agent: bool, tools: list[str] | None = None) -> tuple[bytes, int]:
    account = pwd.getpwnam("kitsune")
    if account.pw_uid == 0 or account.pw_gid == 0:
        raise RuntimeError("kitsune workload account must be unprivileged")
    config_content = None
    if agent:
        binary, config_content = _task_opencode_configuration(tools or [])
        argv = [binary, "run", "--dir", str(workspace), argv[-1]]
    else:
        _root_owned_readonly(Path(argv[0]))
    _own_workspace(workspace, account.pw_uid, account.pw_gid)
    cgroup = _task_cgroup_root() / ("task-" + secrets.token_hex(12))
    cgroup.mkdir(mode=0o700)
    try:
        (cgroup / "memory.max").write_text(str(512 * 1024 * 1024))
        (cgroup / "memory.swap.max").write_text("0")
        (cgroup / "pids.max").write_text("128")
        (cgroup / "cpu.max").write_text("100000 100000")
    except BaseException:
        cgroup.rmdir()
        raise

    def child_setup() -> None:
        _check_restricted_proc()
        (cgroup / "cgroup.procs").write_text(str(os.getpid()))
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(38, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS failed")
        resource.setrlimit(resource.RLIMIT_CPU, (max(1, int(timeout) + 1), max(1, int(timeout) + 1)))
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_TASK_OUTPUT, MAX_TASK_OUTPUT))
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
        os.setgroups([])
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)

    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp/kitsune-home"}
    if config_content:
        env["OPENCODE_CONFIG_CONTENT"] = config_content
        env["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
    if not Path("/run/kitsune").is_dir() or Path("/run/kitsune").stat().st_uid != 0:
        cgroup.rmdir()
        raise RuntimeError("root-owned /run/kitsune tmpfs directory is required")
    try:
        with tempfile.TemporaryFile(dir="/run/kitsune") as output:
            process = subprocess.Popen(
                argv, cwd=workspace, env=env, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT, close_fds=True,
                start_new_session=True, preexec_fn=child_setup,
            )
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                (cgroup / "cgroup.kill").write_text("1")
                process.wait(timeout=2)
                raise TimeoutError("task workload exceeded its time limit")
            _stop_cgroup(cgroup)
            if code < 0:
                code = min(255, 128 - code)
            output.seek(0)
            data = output.read(MAX_TASK_OUTPUT + 1)
            if len(data) > MAX_TASK_OUTPUT:
                raise RuntimeError("task workload output exceeds limit")
            return data, code
    except BaseException:
        if cgroup.exists():
            _stop_cgroup(cgroup)
        raise


class GuestServer:
    def __init__(self, scratch: Path, timeout: float):
        self.scratch = scratch
        self.timeout = timeout
        self.identity = None
        self.lock = asyncio.Lock()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            peer = writer.get_extra_info("peername")
            if not isinstance(peer, tuple) or len(peer) < 2 or peer[0] != HOST_CID:
                return
            async with self.lock:
                async with asyncio.timeout(self.timeout):
                    envelope = _parse_task_request(await receive_message(reader, max_size=MAX_TASK_ENVELOPE))
                    if self.identity is not None and (envelope["task_id"], envelope["epoch"]) != self.identity:
                        return
                    checkpoint = await receive_message(reader, max_size=MAX_MESSAGE)
                self._execute_request(envelope, checkpoint, writer)
        except (ValueError, ConnectionError, OSError, TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    def _execute_request(self, envelope, checkpoint, writer):
        workspace = restore_checkpoint(checkpoint, self.scratch)
        try:
            if envelope["operation"] == "task_phase":
                _, code = _run_task_child(workspace, ["/usr/bin/opencode", "run", "--dir", str(workspace),
                                                        envelope["prompt"]], TASK_PHASE_TIMEOUT,
                                          agent=True, tools=envelope["tools"])
                if code != 0:
                    raise RuntimeError("trusted OpenCode workload failed")
                payload = capture_workspace(workspace, quiesced=True)
                response = {key: envelope[key] for key in ("task_id", "epoch", "nonce", "operation")}
            elif envelope["operation"] == "task_check":
                payload, code = _run_task_child(workspace, envelope["argv"], TASK_CHECK_TIMEOUT, agent=False)
                response = {key: envelope[key] for key in ("task_id", "epoch", "nonce", "operation")}
                response["exit_code"] = code
            else:
                raise ValueError("unsupported task operation")
            if self.identity is None:
                self.identity = (envelope["task_id"], envelope["epoch"])
            writer.write(frame_message(json.dumps(response, sort_keys=True, separators=(",", ":")).encode(),
                                       max_size=MAX_TASK_ENVELOPE))
            writer.write(frame_message(payload, max_size=MAX_MESSAGE))
        finally:
            shutil.rmtree(workspace, ignore_errors=True)


async def serve_task_guest():
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise RuntimeError("trusted task guest supervisor must run as root")
    raw_scratch = os.environ.get("TASK_GUEST_SCRATCH", "")
    if not raw_scratch or not Path(raw_scratch).is_absolute():
        raise RuntimeError("TASK_GUEST_SCRATCH must name an absolute pre-mounted scratch directory")
    scratch = Path(raw_scratch)
    if not scratch.is_dir() or scratch.is_symlink() or scratch.stat().st_uid != 0:
        raise RuntimeError("TASK_GUEST_SCRATCH must be a root-owned existing tmpfs directory")
    scratch_stats = os.statvfs(scratch)
    if not os.path.ismount(scratch) or scratch_stats.f_blocks * scratch_stats.f_frsize > 512 * 1024 * 1024:
        raise RuntimeError("TASK_GUEST_SCRATCH must be a separately mounted tmpfs capped at 512 MiB")
    listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    try:
        listener.bind((VMADDR_CID_ANY, TASK_PORT))
        listener.listen(16)
        server = GuestServer(scratch, DEFAULT_TIMEOUT)
        async with await asyncio.start_server(server.handle, sock=listener):
            await asyncio.Future()
    finally:
        listener.close()


def _check_restricted_proc() -> None:
    try:
        with open("/proc/self/mountinfo", encoding="ascii") as mounts:
            for line in mounts:
                fields = line.split()
                if len(fields) < 10 or fields[4] != "/proc":
                    continue
                separator = fields.index("-")
                options = set(fields[5].split(",")) | set(fields[separator + 3].split(","))
                value = next((item.split("=", 1)[1] for item in options if item.startswith("hidepid=")), "")
                if value in ("2", "ptraceable"):
                    return
                raise RuntimeError("guest procfs must use hidepid=2 or stronger")
    except (OSError, ValueError) as exc:
        raise RuntimeError("cannot verify guest procfs mount options") from exc
    raise RuntimeError("guest procfs must use hidepid=2 or stronger")


async def _stop_task_vm(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, 9)
    except ProcessLookupError:
        pass
    await process.wait()


def _task_vm_configuration() -> tuple[str, str, str, str]:
    values = (os.environ.get("FIRECRACKER_BIN"), os.environ.get("FIRECRACKER_TASK_KERNEL"),
              os.environ.get("FIRECRACKER_TASK_ROOTFS"), os.environ.get("FIRECRACKER_TASK_INITRD"))
    if not all(values):
        raise RuntimeError("task VM Firecracker images are not configured")
    paths = tuple(os.path.realpath(value) for value in values)
    if not all(os.path.isfile(path) and os.access(path, os.R_OK) for path in paths):
        raise RuntimeError("task VM image path is unavailable")
    if not os.access(paths[0], os.X_OK):
        raise RuntimeError("Firecracker binary is not executable")
    return paths


@asynccontextmanager
async def task_vm():
    task_sandbox_preflight()
    binary, kernel, rootfs, initrd = _task_vm_configuration()
    with tempfile.TemporaryDirectory(prefix="kitsune-task-vm-") as temporary:
        directory = Path(temporary)
        socket_path = directory / "firecracker.sock"
        config_path = directory / "firecracker.json"
        config_path.write_text(json.dumps({
            "boot-source": {"kernel_image_path": kernel, "initrd_path": initrd,
                            "boot_args": "console=ttyS0 reboot=k panic=1 pci=off kitsune.task_vm=1"},
            "drives": [{"drive_id": "rootfs", "path_on_host": rootfs,
                        "is_root_device": True, "is_read_only": True}],
            "machine-config": {"vcpu_count": 1, "mem_size_mib": 512,
                               "smt": False, "track_dirty_pages": False},
            "vsock": {"guest_cid": 3, "uds_path": str(socket_path)},
        }))
        process = await asyncio.create_subprocess_exec(
            binary, "--no-api", "--config-file", str(config_path),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin"},
            start_new_session=True, close_fds=True,
        )
        try:
            async with asyncio.timeout(TASK_VM_STARTUP_TIMEOUT):
                while not socket_path.exists():
                    if process.returncode is not None:
                        raise RuntimeError(f"Firecracker exited during startup: {process.returncode}")
                    await asyncio.sleep(0.05)
            async with asyncio.timeout(TASK_VM_MAX_LIFETIME):
                yield str(socket_path.resolve())
        finally:
            await _stop_task_vm(process)


async def _transport_task_checkpoint(checkpoint: bytes) -> bytes:
    async with task_vm() as socket_path:
        deadline = time.monotonic() + TASK_VM_READINESS_TIMEOUT
        while True:
            try:
                async with asyncio.timeout(min(TASK_VM_EXCHANGE_TIMEOUT, deadline - time.monotonic())):
                    return await exchange_checkpoint(
                        socket_path, TASK_PORT, checkpoint, task_id=str(uuid.uuid4()),
                        epoch=1, timeout=TASK_VM_EXCHANGE_TIMEOUT,
                    )
            except VsockNotReady:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("guest task service did not become ready")
                await asyncio.sleep(min(0.1, remaining))


def task_sandbox_preflight() -> None:
    if os.geteuid() == 0:
        raise RuntimeError("task VM worker must not run as root")
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        raise RuntimeError("task VM worker requires KVM access")
    _task_vm_configuration()


def _read_checkpoint(path: Path) -> bytes:
    with path.open("rb") as source:
        checkpoint = source.read(MAX_ARCHIVE_BYTES + 1)
    validate_checkpoint(checkpoint)
    return checkpoint


async def _checkpoint_cli(input_path: Path, output_path: Path) -> None:
    checkpoint = _read_checkpoint(input_path)
    response = await _transport_task_checkpoint(checkpoint)
    validate_checkpoint(response)
    with output_path.open("xb") as destination:
        destination.write(response)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m sandbox")
    subparsers = parser.add_subparsers(dest="command", required=True)
    checkpoint_parser = subparsers.add_parser("checkpoint")
    checkpoint_parser.add_argument("input", type=Path)
    checkpoint_parser.add_argument("output", type=Path)
    subparsers.add_parser("task-guest")
    args = parser.parse_args()
    try:
        if args.command == "checkpoint":
            asyncio.run(_checkpoint_cli(args.input, args.output))
        elif args.command == "task-guest":
            asyncio.run(serve_task_guest())
        else:
            raise ValueError("unsupported sandbox command")
    except (OSError, RuntimeError, TimeoutError, ValueError, ConnectionError) as exc:
        print(f"sandbox {args.command} failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()

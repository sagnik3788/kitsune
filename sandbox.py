import asyncio
import base64
import json
import os
import secrets
import tempfile
import time
from pathlib import Path

MAX_ARCHIVE = 8 * 1024 * 1024
MAX_OUTPUT = 64 * 1024


def _configured() -> tuple[str, str, str, str] | None:
    values = (os.getenv("FIRECRACKER_BIN"), os.getenv("FIRECRACKER_KERNEL"),
              os.getenv("FIRECRACKER_ROOTFS"), os.getenv("FIRECRACKER_INITRD"))
    if not all(values):
        return None
    paths = tuple(os.path.realpath(value) for value in values)
    if not all(os.path.isfile(path) and os.access(path, os.R_OK) for path in paths):
        return None
    if not os.access(paths[0], os.X_OK):
        return None
    return paths


def sandbox_configured() -> bool:
    return _configured() is not None and os.access("/dev/kvm", os.R_OK | os.W_OK)


async def run_test(checkpoint: bytes) -> tuple[int, str]:
    if not isinstance(checkpoint, bytes) or len(checkpoint) > MAX_ARCHIVE:
        raise ValueError("checkpoint must be a git archive tar of at most 8 MiB")
    configured = _configured()
    if configured is None or not os.access("/dev/kvm", os.R_OK | os.W_OK):
        raise RuntimeError("Firecracker sandbox is not configured (KVM and trusted image paths required)")

    binary, kernel, rootfs, initrd = configured
    if not checkpoint:
        raise ValueError("checkpoint archive must not be empty")
    with tempfile.TemporaryDirectory(prefix="kitsune-fc-") as temp:
        work = Path(temp)
        workspace = work / "workspace.img"
        config = work / "firecracker.json"
        block_size = 4096
        workspace_size = ((block_size + len(checkpoint) + block_size - 1) // block_size) * block_size
        nonce = secrets.token_hex(32)
        header = json.dumps({"size": len(checkpoint), "nonce": nonce},
                            separators=(",", ":")).encode("ascii")
        if len(header) > block_size:
            raise RuntimeError("workspace metadata exceeds one block")
        with workspace.open("wb") as disk:
            disk.write(header.ljust(block_size, b"\0"))
            disk.write(checkpoint)
            disk.truncate(workspace_size)
        os.chmod(workspace, 0o400)
        config.write_text(json.dumps({
            "boot-source": {"kernel_image_path": kernel, "initrd_path": os.path.realpath(initrd),
                            "boot_args": "console=ttyS0 reboot=k panic=1 pci=off"},
            "drives": [
                {"drive_id": "rootfs", "path_on_host": rootfs, "is_root_device": True,
                 "is_read_only": True},
                {"drive_id": "workspace", "path_on_host": str(workspace),
                  "is_root_device": False, "is_read_only": True},
            ],
            "machine-config": {"vcpu_count": 1, "mem_size_mib": 512,
                               "smt": False, "track_dirty_pages": False},
        }))
        console_r, console_w = os.pipe()
        os.set_inheritable(console_w, True)
        os.set_blocking(console_r, False)
        proc = None
        deadline = time.monotonic() + 120
        records = []
        pending = bytearray()
        try:
            proc = await asyncio.create_subprocess_exec(
                binary, "--no-api", "--config-file", str(config),
                stdin=asyncio.subprocess.DEVNULL, stdout=console_w,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
                pass_fds=(console_w,),
            )
            os.close(console_w)
            console_w = -1
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Firecracker guest exceeded 120 seconds")
                try:
                    await asyncio.wait_for(proc.wait(), min(0.05, remaining))
                except asyncio.TimeoutError:
                    pass
                while True:
                    try:
                        chunk = os.read(console_r, 4096)
                    except BlockingIOError:
                        break
                    if not chunk:
                        break
                    pending.extend(chunk)
                    while b"\n" in pending:
                        line, _, rest = pending.partition(b"\n")
                        pending[:] = rest
                        if b"KITSUNE1:" not in line:
                            continue
                        if len(line) > MAX_OUTPUT * 2 + 256:
                            raise RuntimeError("Firecracker completion frame exceeds limit")
                        records.append(line)
                        if len(records) > 1:
                            raise RuntimeError("Guest returned multiple completion frames")
                    if len(pending) > MAX_OUTPUT * 2 + 256:
                        raise RuntimeError("Firecracker console record exceeds limit")
                if proc.returncode is not None:
                    break
            if proc.returncode != 0:
                raise RuntimeError(f"Firecracker exited with status {proc.returncode}")
            if pending or len(records) != 1:
                raise RuntimeError("Guest did not return exactly one completion frame")
            frame = records[0].decode("ascii")
            try:
                fields = frame.split(":", 3)
                if len(fields) != 4 or fields[0] != "KITSUNE1" or fields[1] != nonce:
                    raise ValueError
                status = int(fields[2])
                text = base64.b64decode(fields[3], validate=True).decode("utf-8", "replace")
                if not 0 <= status <= 255 or len(text.encode("utf-8")) > MAX_OUTPUT:
                    raise ValueError
                return status, text
            except (ValueError, KeyError, TypeError) as exc:
                raise RuntimeError("Guest did not return a valid trusted completion record") from exc
        finally:
            if console_w >= 0:
                os.close(console_w)
            os.close(console_r)
            if proc is not None and proc.returncode is None:
                try:
                    os.killpg(proc.pid, 9)
                except ProcessLookupError:
                    pass
                await proc.wait()

import os
import pwd
import resource
import subprocess
import tarfile
import tempfile
import base64
import fcntl
import sys
import json
import ctypes

MAX_ARCHIVE = 8 * 1024 * 1024
MAX_OUTPUT = 48 * 1024


def unmount_proc() -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.umount2(b"/proc", 2) != 0 and os.path.ismount("/proc"):
        raise OSError(ctypes.get_errno(), "cannot hide procfs from guest action")


def main() -> None:
    os.umask(0o077)
    with open("/dev/vdb", "rb") as source:
        raw_header = source.read(4096).rstrip(b"\0")
        metadata = json.loads(raw_header)
        nonce = metadata.get("nonce", "")
    if len(nonce) != 64 or any(ch not in "0123456789abcdef" for ch in nonce):
        raise RuntimeError("invalid workspace nonce")
    for fd in (0, 1, 2):
        fcntl.fcntl(fd, fcntl.F_SETFD, fcntl.FD_CLOEXEC)
    if os.path.ismount("/proc"):
        unmount_proc()
    for device in ("/dev/console", "/dev/tty", "/dev/ttyS0", "/dev/ttyS1", "/dev/ttyAMA0"):
        if os.path.exists(device):
            os.chmod(device, 0o600)
    account = pwd.getpwnam("kitsune")
    if account.pw_uid == 0 or account.pw_gid == 0:
        raise RuntimeError("kitsune account must be unprivileged")
    result = 1
    output_path = "/run/kitsune/action-output"
    os.makedirs("/run/kitsune", mode=0o700, exist_ok=True)
    with open("/dev/vdb", "rb") as source:
            if metadata.get("nonce") != nonce or type(metadata.get("size")) is not int:
                raise ValueError("invalid workspace metadata")
            size = metadata["size"]
            if not 0 < size <= MAX_ARCHIVE:
                raise ValueError("invalid workspace size")
            archive = source.read(size)
    if len(archive) != size:
        raise ValueError("truncated workspace archive")
    with tempfile.TemporaryDirectory(prefix="checkpoint-", dir="/tmp") as directory:
        root = os.path.realpath(directory)
        os.chown(root, account.pw_uid, account.pw_gid)
        import io
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            members = tar.getmembers()
            for member in members:
                    target = os.path.realpath(os.path.join(root, member.name))
                    if not member.name or os.path.commonpath((root, target)) != root:
                        raise ValueError("unsafe archive path")
                    if not (member.isfile() or member.isdir()):
                        raise ValueError("archive links and special files are not allowed")
            for member in members:
                    member.mode &= 0o777
                    member.mode &= ~0o6000
            tar.extractall(root, members=members, filter="data")
        for base, dirs, files in os.walk(root):
            os.chown(base, account.pw_uid, account.pw_gid)
            os.chmod(base, 0o700)
            for name in files:
                path = os.path.join(base, name)
                os.chown(path, account.pw_uid, account.pw_gid)
                os.chmod(path, 0o600)

        def limits() -> None:
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.prctl(38, 1, 0, 0, 0) != 0:
                    raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS failed")
            os.setgroups([])
            os.setgid(account.pw_gid)
            os.setuid(account.pw_uid)
            resource.setrlimit(resource.RLIMIT_CPU, (90, 90))
            resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT, MAX_OUTPUT))
            resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))

        with open(output_path, "wb") as captured_file:
            completed = subprocess.run(
                    ["/usr/bin/python3", "-I", "-m", "unittest", "discover", "-s", "."], cwd=root,
                    stdin=subprocess.DEVNULL, stdout=captured_file,
                    stderr=subprocess.STDOUT, timeout=100, check=False,
                    preexec_fn=limits, close_fds=True,
                )
        result = completed.returncode
    with open(output_path, "rb") as captured_file:
        captured = captured_file.read(MAX_OUTPUT)
    frame = f"KITSUNE1:{nonce}:{result}:{base64.b64encode(captured).decode('ascii')}\n"
    os.write(1, frame.encode("ascii"))
    os.sync()
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.reboot(0x01234567) != 0:
        raise OSError(ctypes.get_errno(), "reboot syscall failed")


if __name__ == "__main__":
    main()

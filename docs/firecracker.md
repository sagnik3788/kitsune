# Firecracker test worker (experimental)

The worker API is `await sandbox.run_test(checkpoint: bytes) -> tuple[int, str]`.
The argument is an uncompressed `git archive --format=tar` payload, limited to
8 MiB. `sandbox.sandbox_configured()` reports whether all configured image and
KVM resources are available. The call raises for setup, boot, timeout, output,
and protocol failures; test failures are returned as the command's nonzero
status. Cancellation kills and reaps the Firecracker process group.

Configure `FIRECRACKER_BIN`, `FIRECRACKER_KERNEL`, `FIRECRACKER_ROOTFS`, and
`FIRECRACKER_INITRD` with absolute paths to operator-provisioned, trusted files.
These files must remain
immutable and inaccessible for modification by the gateway or guest. The
kernel must support virtio block and the normal Firecracker serial console
`ttyS0`; no `ttyS1` or custom serial-device configuration is assumed. The root
filesystem must contain Python 3.12 or newer at `/usr/bin/python3`, the
standard-library `unittest` module, `tarfile`, a `kitsune` unprivileged account,
and an immutable root PID 1 supervisor. Firecracker's root drive must be an
operator-created read-only snapshot/copy-on-write image, never a mutable host
root image. Mount `/tmp` and `/run` as bounded tmpfs, e.g. 128 MiB and 16 MiB, and mount no
guest-writable filesystem on the host. The checkpoint is copied after a
4096-byte JSON size-and-nonce header into an aligned temporary workspace block
image attached read-only as `/dev/vdb`; the guest reads only the declared size.
The host workspace is mode 0400 before launch. The guest has no network,
vsock, or metadata service. Do not place secrets or dependencies that require
network access in test submissions.

Install a pinned Firecracker release and build the guest kernel/rootfs through
your operator-controlled image pipeline; include all test dependencies in that
image. Do not download or install anything during a run. `sandbox_guest.py`
must be installed into an immutable initrd and invoked by trusted root PID 1.
Boot with an initramfs supervisor: mount the operator-provisioned read-only root
snapshot, mount `/tmp` as 128 MiB and `/run` as 16 MiB tmpfs, create root-owned mode-0600
`/dev/console` and `/dev/ttyS0`, and expose the workspace as `/dev/vdb`.
The nonce is read from the root-only workspace header; no procfs or boot-argument nonce is needed. PID 1 unmounts any procfs before executing the action, failing closed on error. PID 1 alone owns the console completion path, restricts console devices, closes
inherited descriptors for the action, and never forwards raw action output. It
validates tar paths/types, extracts as an unprivileged account, and runs only
`/usr/bin/python3 -I -m unittest discover -s .` with `no_new_privs`, dropped uid/gid, and resource
limits. Action output is captured and base64 encoded by the trusted wrapper;
PID 1 emits exactly one `KITSUNE1:<nonce>:<status>:<base64 output>` frame
to the ordinary `ttyS0` console. The host accepts only the frame carrying its
per-run nonce. PID 1 uses the reboot syscall for clean shutdown; never expose `/proc`
to the action process.

Run the worker as a dedicated non-root account with KVM access. This example is
mandatory host baseline, not a production jailer; Firecracker without jailer
has not been validated as a production security boundary. Prefer the upstream
jailer with an equivalent dedicated unprivileged worker interface for
production. Never run the gateway as root to obtain KVM access.

Example `/etc/systemd/system/kitsune-worker.service` (adapt paths and group):

```ini
[Unit]
Description=Kitsune Firecracker test worker
After=network.target

[Service]
Type=simple
User=kitsune-worker
Group=kvm
WorkingDirectory=/opt/kitsune
Environment=FIRECRACKER_BIN=/opt/firecracker/firecracker
Environment=FIRECRACKER_KERNEL=/var/lib/kitsune/guest/vmlinux
Environment=FIRECRACKER_ROOTFS=/var/lib/kitsune/guest/rootfs.ext4
Environment=FIRECRACKER_INITRD=/var/lib/kitsune/guest/initrd.img
Environment=KITSUNE_MANAGED_WORKER=1
Environment=POSTGRES_URL=postgresql://kitsune_worker:CHANGE_ME@127.0.0.1/kitsune
ExecStart=/opt/kitsune/.venv/bin/python -m worker
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=no
ProtectSystem=strict
ProtectHome=yes
ReadOnlyPaths=/opt/firecracker /var/lib/kitsune/guest
ReadWritePaths=/var/lib/kitsune/runs
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
RestrictSUIDSGID=yes
LockPersonality=yes
MemoryMax=2G
TasksMax=128
LimitNOFILE=256
UMask=0077
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

The service starts the integration-provided `worker` module using `python -m worker`; migrate managed storage first with `python -m managed_store`.
Set `KITSUNE_MANAGED_WORKER=1` and the deployment's `POSTGRES_URL`; the example
uses TCP Postgres and its placeholder credential must be supplied securely.
It needs Postgres connectivity, so the service permits `AF_INET` and
`AF_INET6`; for a Postgres Unix socket, configure that socket path instead. The
worker requires read/write `/dev/kvm`, while gateway processes must not. Do not
grant the worker access to host credentials or writable host-backed disks. The
runner currently uses a temporary aligned workspace image and a temporary
Firecracker config, bounds guest runtime to 120 seconds and console data to 64
KiB. Validate guest boot/init and host controls before enabling untrusted
submissions; this implementation does not itself provision KVM or execute a
guest as part of installation.

"""One persistent, user-owned application environment per tunnel.

Only the root launcher can receive the namespace handle. No application paths
or commands cross this protocol. The caller retains its terminal and starts
the program itself, after entering the namespaces and dropping privileges.
"""
import contextlib
import ctypes
import json
import os
from pathlib import Path
import pwd
import re
import signal
import socket
import stat
import struct
import subprocess
import time

from profiles import current
from network import CONFIG, NS, RUNTIME, ROOT_PATH, Error, command

# Linux UAPI values from linux/sched.h. Python added the wrappers and
# constants in 3.12. Ubuntu 22.04 ships Python 3.10 and glibc with both calls.
NEWNS = 0x00020000
NEWIPC = 0x08000000
NEWPID = 0x20000000
NEWNET = 0x40000000


def setns(fd, flags):
    if hasattr(os, "setns"):
        return os.setns(fd, flags)
    if ctypes.CDLL(None, use_errno=True).setns(fd, flags):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def unshare(flags):
    if hasattr(os, "unshare"):
        return os.unshare(flags)
    if ctypes.CDLL(None, use_errno=True).unshare(flags):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


VIEW = RUNTIME / "view"
CONTROL = RUNTIME / "session.sock"
OWNER = CONFIG / "session.uid"
UNIT = current.unit("session")
BINDFS = "/usr/bin/bindfs"
LAUNCHERS = ".local/share/yapt/bin"
MOUNT = "/usr/bin/mount"
# Only these paths can be exposed from the original filesystem. Every tree
# containing ordinary application files gets its own FUSE inode namespace.
TREES = ("bin", "etc", "home", "lib", "lib32", "lib64", "libx32", "media",
         "mnt", "opt", "sbin", "srv", "usr", "var", "workspace", "workspaces")
WORKSPACES = Path("/etc/yapt/workspaces.json")
RESERVED = {*TREES, "boot", "dev", "proc", "root", "run", "sys", "tmp", "lost+found"}


def workspace_name(path):
    """Only additional top-level directories can extend the private view."""
    if not isinstance(path, str) or not re.fullmatch(r"/[A-Za-z0-9_][A-Za-z0-9_.+-]{0,254}", path):
        raise Error("Use one top-level project directory such as /data.")
    if path[1:] in RESERVED:
        raise Error(f"{path} is reserved or already handled by the shared environment.")
    return path[1:]


def workspaces():
    try:
        values = json.loads(WORKSPACES.read_text())
    except FileNotFoundError:
        return []
    except ValueError as exc:
        raise Error(f"Invalid workspace configuration in {WORKSPACES}.") from exc
    if not isinstance(values, list):
        raise Error(f"Expected a list of directories in {WORKSPACES}.")
    for path in values:
        workspace_name(path)
    return sorted(set(values))


def check_workspace(source):
    try:
        directory = stat.S_ISDIR(source.lstat().st_mode)
    except FileNotFoundError:
        directory = False
    if not directory:
        raise Error(f"Expected a real directory at {source}. Restore it or run yapt workspace remove {source}.")


def check_dependencies():
    if not os.access(BINDFS, os.X_OK) or not os.access("/dev/fuse", os.R_OK | os.W_OK):
        raise Error("Shared mode requires bindfs and /dev/fuse. Install bindfs and enable FUSE.")
    if not any(os.access("/usr/bin/" + name, os.X_OK) for name in ("fusermount3", "fusermount")):
        raise Error("Shared mode requires the FUSE mount helper.")


def mount_private_files(user):
    """Construct an empty root. Never bind an arbitrary host tree into it."""
    VIEW.mkdir(mode=0o755, exist_ok=True)
    command(MOUNT, "-t", "tmpfs", "-o", "mode=755,nosuid", "tmpfs", str(VIEW))
    for directory in ("dev", "dev/pts", "dev/shm", "proc", "sys", "run", "run/user", "tmp"):
        (VIEW / directory).mkdir(mode=0o755)
    for directory in ("tmp", "dev/shm"):
        (VIEW / directory).chmod(0o1777)
    runtime = VIEW / f"run/user/{user.pw_uid}"
    runtime.mkdir(mode=0o700)
    os.chown(runtime, user.pw_uid, user.pw_gid)
    for name in ("null", "zero", "full", "random", "urandom", "tty"):
        source = Path("/dev") / name
        if not stat.S_ISCHR(source.stat().st_mode):
            raise Error(f"Expected {source} to be a character device.")
        target = VIEW / "dev" / name
        target.touch()
        command(MOUNT, "--bind", str(source), str(target))
    command(MOUNT, "--bind", "/dev/pts", str(VIEW / "dev/pts"))
    for name, target in (("ptmx", "pts/ptmx"), ("fd", "/proc/self/fd"), ("stdin", "fd/0"),
                         ("stdout", "fd/1"), ("stderr", "fd/2")):
        (VIEW / "dev" / name).symlink_to(target)
    command(MOUNT, "-t", "sysfs", "-o", "ro,nosuid,nodev,noexec", "sysfs", str(VIEW / "sys"))
    # Resolve NSS files before starting the unprivileged mirrors. On systems
    # with systemd-resolved, resolv.conf is a symlink into the private /run.
    for name in ("resolv.conf", "nsswitch.conf"):
        target = Path("/etc", name).resolve(strict=True)
        if target.is_relative_to("/run"):
            private = VIEW / target.relative_to("/")
            private.parent.mkdir(parents=True, exist_ok=True)
            private.write_bytes((CONFIG / name).read_bytes())
        else:
            command(MOUNT, "--bind", str(CONFIG / name), str(target))
    protect_launchers(user)


def protect_launchers(user):
    for directory in (LAUNCHERS, ".local/bin"):
        launchers = Path(user.pw_dir) / directory
        if launchers.is_dir():
            command(MOUNT, "--bind", str(launchers), str(launchers))
            command(MOUNT, "-o", "remount,bind,ro", str(launchers))


SYSTEM_OPTIONS = "nosuid,nodev,exec"
WORK_OPTIONS = SYSTEM_OPTIONS + ",entry_timeout=0,attr_timeout=0,negative_timeout=0"


def start_mirrors(user, children):
    """A bind mount would retain host socket inodes. Use distinct FUSE
    superblocks instead, with no access beyond the installation user's DAC.
    The mirrors run outside the application PID namespace.
    """
    pending = set()
    extra = [workspace_name(path) for path in workspaces()]
    for name in (*TREES, *extra):
        source, target = Path("/") / name, VIEW / name
        if name in extra:
            check_workspace(source)
        elif source.is_symlink():
            target.symlink_to(source.readlink())
            continue
        elif not source.is_dir():
            continue
        target.mkdir(mode=0o755)
        os.chown(target, user.pw_uid, user.pw_gid)
        options = SYSTEM_OPTIONS
        if name in extra or name in {"home", "media", "mnt", "opt", "srv", "var", "workspace", "workspaces"}:
            # Host editors, package managers and other sessions can replace a
            # file immediately after a lookup through this mirror.
            options = WORK_OPTIONS
        child = subprocess.Popen(
            [BINDFS, "-f", "--no-allow-other", "-o", options, str(source), str(target)],
            cwd="/", stdin=subprocess.DEVNULL, user=user.pw_uid, group=user.pw_gid,
            extra_groups=os.getgrouplist(user.pw_name, user.pw_gid),
            env={"PATH": ROOT_PATH, "LANG": "C.UTF-8", "HOME": user.pw_dir},
        )
        children.append(child)
        pending.add(str(target))
    deadline = time.monotonic() + 10
    while pending:
        if any(child.poll() is not None for child in children):
            raise Error("A private filesystem mirror failed. Check bindfs and fusermount permissions.")
        for row in Path("/proc/self/mountinfo").read_text().splitlines():
            mount, info = row.split(" - ", 1)
            if info.split()[0] in ("fuse", "fuse.bindfs"):
                pending.discard(mount.split()[4])
        if time.monotonic() >= deadline:
            raise Error(f"Timed out waiting for private mounts: {sorted(pending)}")
        time.sleep(0.02)


def run_init(ready):
    """Reap orphans. Applications run as ordinary processes with normal signals."""
    command(MOUNT, "-t", "proc", "-o", "nosuid,nodev,noexec", "proc", str(VIEW / "proc"))
    os.chroot(VIEW)
    os.chdir("/")
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGCHLD, signal.SIGTERM})
    signal.signal(signal.SIGTERM, lambda *_: None)
    os.write(ready, b"1")
    os.close(ready)
    while signal.sigwait({signal.SIGCHLD, signal.SIGTERM}) != signal.SIGTERM:
        with contextlib.suppress(ChildProcessError):
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass


def verify_network():
    """Refuse to create or join a session in the host or a stale network."""
    if not os.path.samefile("/proc/self/ns/net", f"/run/netns/{NS}"):
        raise Error("Expected the active YAPT network namespace. Refusing to launch.")


def serve():
    verify_network()
    check_dependencies()
    uid = int(OWNER.read_text())
    if uid <= 0:
        raise Error("Shared mode requires a regular installation user.")
    user = pwd.getpwuid(uid)
    unshare(NEWNS | NEWIPC)
    command(MOUNT, "--make-rprivate", "/")
    mount_private_files(user)
    children = []
    init = None
    try:
        start_mirrors(user, children)
        unshare(NEWPID)
        read, write = os.pipe()
        init = os.fork()
        if init == 0:
            os.close(read)
            try:
                run_init(write)
            except BaseException as error:
                os.write(2, f"yapt-session: {error}\n".encode())
                os._exit(1)
            os._exit(0)
        os.close(write)
        with os.fdopen(read, "rb") as pipe:
            if pipe.read(1) != b"1":
                raise Error("Could not start the application PID namespace.")
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
            CONTROL.unlink(missing_ok=True)
            server.bind(str(CONTROL))
            CONTROL.chmod(0o600)
            server.listen(32)
            server.settimeout(0.5)
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
                notify.sendto(b"READY=1", os.environ["NOTIFY_SOCKET"])
            while not os.waitpid(init, os.WNOHANG)[0]:
                if any(child.poll() is not None for child in children):
                    raise Error("Lost a private filesystem mirror.")
                try:
                    conn, _ = server.accept()
                except TimeoutError:
                    continue
                with conn, contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    if peer_uid(conn) == 0:
                        fd = os.pidfd_open(init)
                        try:
                            socket.send_fds(conn, [str(uid).encode()], [fd])
                        finally:
                            os.close(fd)
            init = None
            raise Error("Shared environment stopped.")
    finally:
        CONTROL.unlink(missing_ok=True)
        if init:
            with contextlib.suppress(ProcessLookupError):
                os.kill(init, signal.SIGKILL)
        for child in children:
            child.terminate()


def peer_uid(conn):
    return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]


def join(user):
    """Join all four namespaces atomically using a live PID handle."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
        conn.settimeout(5)
        conn.connect(str(CONTROL))
        if peer_uid(conn) != 0:
            raise Error("Untrusted session manager.")
        data, fds, flags, _ = socket.recv_fds(conn, 32, 1)
        try:
            if (data != str(user.pw_uid).encode() or len(fds) != 1
                    or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC)):
                raise Error("Session does not belong to the invoking user.")
            setns(fds[0], NEWNET | NEWNS | NEWPID | NEWIPC)
            verify_network()
        finally:
            for fd in fds:
                os.close(fd)


def wait_for_command(pid):
    def forward(signum, _frame):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signum)

    for signum in (signal.SIGINT, signal.SIGQUIT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, forward)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    return code if code >= 0 else 128 - code

#!/usr/bin/python3 -I
"""Installation, application registry, and fail-closed launcher."""
import argparse
from contextlib import contextmanager
import ctypes
from dataclasses import replace
import errno
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time

# Python isolated mode ignores the script directory; the installed copy is root-owned.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import profiles  # noqa: E402

if __name__ == "__main__":
    profiles.initialize(sys.argv)

from network import (  # noqa: E402
    CONFIG, ENGINE, HOST4, HOST6, NS, PORT, RULESET, RUNTIME, STUB,
    Endpoint, Error, Settings, command, configure_network, delete_owned, probe, relay_transaction, render_engine,
)

import session  # noqa: E402

LIB = Path("/usr/local/lib/yapt")
MAIN = LIB / "yapt.py"
ENTRY = Path("/usr/local/libexec/yapt-enter")
SYSTEMCTL = "/usr/bin/systemctl"
RELAY_USER = profiles.current.account
RELAY = profiles.current.unit("relay")
NETWORK = profiles.current.unit("network")
APP_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*\Z")


def atomic_write(path, contents, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            os.fchmod(out.fileno(), mode)
            out.write(contents.encode() if isinstance(contents, str) else contents)
            out.flush()
            os.fsync(out.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


class Registry:
    def __init__(self, directory, *, dedicated=False):
        self.directory = directory
        self.dedicated = dedicated

    def files(self, name):
        if not APP_NAME.fullmatch(name) or name in {"yapt", ".", ".."}:
            raise Error(f"Invalid app name: {name!r}")
        return (
            self.directory / name,
            self.directory / f".yapt-original-{name}",
            self.directory / f".yapt-entry-{name}.json",
        )

    @contextmanager
    def locked(self):
        self.directory.mkdir(mode=0o755, parents=True, exist_ok=True)
        with (self.directory / ".yapt.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def launch_script(self, executable):
        return (
            "#!/bin/sh\n"
            f'exec /usr/bin/sudo -n -- {shlex.quote(str(ENTRY))} "$PATH" '
            f'{shlex.quote(str(executable))} "$@"\n'
        )

    def is_launcher(self, path, original):
        if not path.is_file() or path.is_symlink():
            return False
        expected = self.launch_script(original).encode()
        with path.open("rb") as stream:
            return stream.read(len(expected) + 1) == expected

    def ready(self, target, original):
        return (self.is_launcher(target, original) and os.access(target, os.X_OK)
                and original.is_file() and os.access(original, os.X_OK))

    def add(self, name, executable=None):
        target, original, entry = self.files(name)
        with self.locked():
            if entry.exists():
                if self.ready(target, original):
                    if shutil.which(name) != str(target):
                        raise Error(f"Existing launcher is shadowed. Put {self.directory} first in PATH.")
                    return
                raise Error(f"Launcher {target} changed. Run yapt repair {name} first.")
            if os.path.lexists(original):
                raise Error(f"Backup {original} already exists. Inspect it before continuing.")
            first = shutil.which(name)
            executable = Path(os.path.abspath(executable or first or ""))
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise Error(f"Executable {name} was not found.")
            if self.dedicated and (os.path.lexists(target) or executable.parent == self.directory):
                raise Error(f"Keep application binaries outside {self.directory}.")
            replace = target.is_file()
            if os.path.lexists(target) and (not replace or executable != target):
                raise Error(f"Launcher path {target} is already in use.")
            if first and Path(os.path.abspath(first)) != target:
                search_path = [Path(os.path.abspath(item)) for item in os.get_exec_path()]
                if self.directory not in search_path or search_path.index(self.directory) >= search_path.index(Path(os.path.abspath(first)).parent):
                    raise Error(f"Put {self.directory} at the start of PATH and open a new terminal.")
            elif not first and self.directory not in [Path(os.path.abspath(item)) for item in os.get_exec_path()]:
                raise Error(f"Put {self.directory} at the start of PATH and open a new terminal.")
            try:
                if replace:
                    os.link(target, original, follow_symlinks=False)
                else:
                    original.symlink_to(executable)
                atomic_write(entry, json.dumps({"restore_original": replace}) + "\n", 0o600)
                atomic_write(target, self.launch_script(original), 0o755)
            except BaseException:
                entry.unlink(missing_ok=True)
                original.unlink(missing_ok=True)
                raise

    def remove(self, name, *, migrate_to=None):
        target, original, entry = self.files(name)
        with self.locked():
            if not entry.exists():
                if migrate_to is not None:
                    raise Error(f"No legacy registration for {name}.")
                return
            restore_original = json.loads(entry.read_text())["restore_original"]
            if migrate_to is not None:
                if migrate_to.files(name)[2].exists():
                    raise Error(f"Both launcher directories have a registration for {name}. Check yapt list.")
                # Publish the new launcher before releasing the old path. An
                # in-place install will return to its normal location. Aliases
                # keep the exact configured path, including version symlinks.
                if restore_original:
                    if not target.is_file() or (self.is_launcher(target, original)
                                                and not self.ready(target, original)):
                        raise Error(f"Repair {name} before migrating it.")
                    executable = target
                else:
                    executable = original.parent / original.readlink()
                migrate_to.add(name, executable)
            if os.path.lexists(target) and not self.is_launcher(target, original):
                # An external installer replaced our launcher. Keep the new entry point.
                if restore_original and os.path.lexists(original):
                    backup = target.with_name(f".yapt-saved-{name}-{time.time_ns()}")
                    os.replace(original, backup)
                    print(f"Saved the original executable at {backup}.")
                else:
                    original.unlink(missing_ok=True)
            elif restore_original:
                if not os.path.lexists(original):
                    raise Error(f"Cannot restore {target}: backup {original} is missing.")
                os.replace(original, target)
            else:
                target.unlink(missing_ok=True)
                original.unlink(missing_ok=True)
            entry.unlink()

    def repair(self, name):
        target, original, entry = self.files(name)
        with self.locked():
            if not entry.exists() or not original.is_file() or not os.access(original, os.X_OK):
                raise Error(f"Check the registration and executable at {original}.")
            if self.ready(target, original):
                return
            if os.path.lexists(target):
                previous = target.with_name(f".yapt-replaced-{name}-{time.time_ns()}")
                os.replace(target, previous)
                print(f"Moved the replaced file to {previous}.")
                print(f"The launcher will keep using {original}.")
            atomic_write(target, self.launch_script(original), 0o755)

    def inspect(self):
        for entry in sorted(self.directory.glob(".yapt-entry-*.json")):
            name = entry.name.removeprefix(".yapt-entry-").removesuffix(".json")
            target, original, _ = self.files(name)
            try:
                if not target.is_file():
                    reason = "launcher-missing"
                elif not self.is_launcher(target, original) or not os.access(target, os.X_OK):
                    reason = "launcher-changed"
                elif not original.is_file():
                    reason = "program-missing"
                elif not os.access(original, os.X_OK):
                    reason = "program-not-executable"
                elif shutil.which(name) != str(target):
                    reason = "path-shadowed"
                else:
                    reason = "active"
            except OSError:
                reason = "unreadable"
            yield {"name": name, "legacy": not self.dedicated, "state": reason}

    def list(self):
        for row in self.inspect():
            yield row["name"], row["state"] == "active"


def registries(home):
    return Registry(home / session.LAUNCHERS, dedicated=True), Registry(home / ".local/bin")


def require_root():
    if os.geteuid() != 0:
        raise Error("Use sudo to configure the system.")


def invoking_user():
    value = os.environ.get("SUDO_UID", "")
    if not value.isdecimal() or int(value) == 0:
        raise Error("Run this command from a regular user account.")
    return pwd.getpwuid(int(value))


@contextmanager
def admin_lock():
    require_root()
    with open("/run/yapt-admin.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def workspace_command(args):
    if args.operation == "list":
        for path in session.workspaces():
            print(path)
        return
    session.workspace_name(args.path)
    if os.geteuid() != 0:
        os.execv("/usr/bin/sudo", ["sudo", "--", "/usr/bin/python3", "-I", str(MAIN),
                                  "workspace", args.operation, args.path])
    with admin_lock():
        user = invoking_user()
        if not session.OWNER.is_file() or session.OWNER.read_text().strip() != str(user.pw_uid):
            raise Error("Use workspace management as the installation user with --shared enabled.")
        roots = set(session.workspaces())
        if args.operation == "add":
            session.check_workspace(Path(args.path))
            roots.add(args.path)
        else:
            roots.discard(args.path)
        atomic_write(session.WORKSPACES, json.dumps(sorted(roots), indent=2) + "\n", 0o644)
    print("Workspace list saved. Changes apply to new shared sessions. Running sessions are unchanged.")


def configured_settings(args, previous):
    proxy = Endpoint.parse(args.proxy)
    settings = previous.with_proxy(proxy) if previous else Settings(proxy, proxy)
    if args.tcp_only:
        settings = replace(settings, udp=None)
    elif args.udp:
        settings = replace(settings, udp=proxy)
    elif args.udp_relay:
        settings = replace(settings, udp=Endpoint.parse(args.udp_relay))
    # DNS options configure one TLS identity. A new resolver must not silently
    # inherit a custom trust anchor from a different resolver.
    if args.dns is not None or args.dns_name is not None or args.dns_ca:
        dns_name = args.dns_name if args.dns_name is not None else "cloudflare-dns.com"
        dns = Endpoint.parse(args.dns) if args.dns is not None else Endpoint("1.1.1.1", 443)
        settings = replace(settings, dns=dns, dns_name=dns_name,
                           dns_ca=str(CONFIG / "dns-ca.pem") if args.dns_ca else None)
    return settings


def relay_active():
    return command(SYSTEMCTL, "is-active", "--quiet", RELAY, check=False).returncode == 0


def switch_proxy(current, endpoint, *, recover=False):
    """Change the upstream or explicitly restore a stopped relay under admin_lock."""
    if not (RUNTIME / "owned").is_file():
        if profiles.current.name:
            raise Error(f"Start the profile with yapt profile start {profiles.current.name}.")
        raise Error("The tunnel is inactive. Use ./enable.sh --proxy IP:PORT to enable it.")
    command(SYSTEMCTL, "is-active", "--quiet", NETWORK)
    cli = " ".join(["yapt", *profiles.current.options])
    active = relay_active()
    if recover and active:
        raise Error(f"Relay already active. Use {cli} proxy set IP:PORT.")
    if not recover and not active:
        raise Error(f"Relay inactive. Use {cli} proxy recover IP:PORT after checking the endpoint.")
    candidate = current.with_proxy(endpoint)
    probe(candidate)
    if candidate == current and not recover:
        print(f"SOCKS5 already configured at {endpoint}.")
        return
    engine = json.dumps(render_engine(candidate), indent=2) + "\n"
    with tempfile.NamedTemporaryFile(mode="w", dir=RUNTIME, suffix=".json") as staged:
        staged.write(engine)
        staged.flush()
        command(str(ENGINE), "check", "-c", staged.name, capture=True)
    rules = relay_transaction(candidate, pwd.getpwnam(RELAY_USER).pw_uid)
    command("/usr/sbin/nft", "--check", "-f", "-", input=rules, capture=True)

    # The new endpoint is committed before the relay can use it. If activation
    # fails, leave the relay down. Never silently resume on the old exit.
    command(SYSTEMCTL, "stop", RELAY)
    try:
        atomic_write(CONFIG / "settings.json", json.dumps(candidate.encode(), indent=2) + "\n", 0o644)
        atomic_write(RUNTIME / "sing-box.json", engine, 0o644)
        command("/usr/sbin/nft", "-f", "-", input=rules, capture=True)
        command(SYSTEMCTL, "start", RELAY)
    except BaseException as exc:
        command(SYSTEMCTL, "stop", RELAY)
        raise Error("Switch failed. Relay stopped. Check the proxy status and use "
                    f"{cli} proxy recover IP:PORT to restore it. {exc}") from exc
    print(f"SOCKS5 switched to {endpoint}. Existing network connections were interrupted.")


def proxy_command(args):
    if args.operation in ("set", "recover"):
        endpoint = Endpoint.parse(args.endpoint)
        if os.geteuid() != 0:
            os.execv("/usr/bin/sudo", ["sudo", "--", "/usr/bin/python3", "-I", str(MAIN),
                                      *profiles.current.options, "proxy", args.operation, str(endpoint)])
        with admin_lock():
            switch_proxy(Settings.load(), endpoint, recover=args.operation == "recover")
        return
    settings = Settings.load()
    if args.operation == "test":
        if args.endpoint:
            settings = settings.with_proxy(Endpoint.parse(args.endpoint))
        probe(settings)
        print(f"SOCKS5 negotiation succeeded at {settings.proxy}.")
    else:
        mode = "shared" if session.OWNER.exists() else "per-launch"
        print(f"SOCKS5: {settings.proxy} | UDP: {settings.udp or 'blocked'} | DNS: {settings.dns}")
        print(f"Mode: {mode} | Relay: {'active' if relay_active() else 'inactive'}")


def check_engine(settings, binary, certificate):
    """Check the exact bytes to be installed while the old tunnel is still live."""
    import ssl

    with tempfile.TemporaryDirectory(dir=LIB, prefix=".preflight-") as directory:
        stage = Path(directory)
        executable = ENGINE
        if binary is not None:
            executable = stage / "sing-box"
            atomic_write(executable, binary, 0o700)
        if certificate is not None:
            path = stage / "dns-ca.pem"
            atomic_write(path, certificate, 0o600)
            settings = replace(settings, dns_ca=str(path))
        if settings.dns_ca:
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cafile=settings.dns_ca)
        config = stage / "sing-box.json"
        atomic_write(config, json.dumps(render_engine(settings)), 0o600)
        command(str(executable), "check", "-c", str(config), capture=True)


def read_resources(args):
    sources, units = {}, {}
    for name in ("yapt.py", "network.py", "session.py", "diagnostics.py", "profiles.py",
                 "projects.py", "traffic.py", "preview.py"):
        source = Path(__file__).with_name(name).read_bytes()
        try:
            compile(source, name, "exec")
        except SyntaxError as exc:
            raise Error(f"Cannot install {name}: {exc}") from exc
        sources[name] = source
    for name in (NETWORK, RELAY, session.UNIT, "yapt-network@.service",
                 "yapt-relay@.service", "yapt-session@.service"):
        unit = (Path(args.units) / name).read_bytes()
        if b"[Service]" not in unit or b"ExecStart=" not in unit:
            raise Error(f"Incomplete systemd unit: {name}")
        units[name] = unit
    return sources, units


def root_install(args):
    require_root()
    user = invoking_user()
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9-]*", user.pw_name):
        raise Error("The current username cannot be used in the launcher sudo rule.")
    if sys.version_info < (3, 10):
        raise Error("YAPT requires Python 3.10 or newer.")
    if session.OWNER.exists() and int(session.OWNER.read_text()) != user.pw_uid:
        raise Error("Configure shared mode as the installation user.")
    if args.update:
        if not all(path.is_file() for path in (MAIN, ENGINE, CONFIG / "settings.json")):
            raise Error("No existing installation to update. Run ./enable.sh --proxy IP:PORT first.")
        settings = Settings.load()
        if session.OWNER.exists():
            session.check_dependencies()
        certificate = None
        restart_relay = relay_active()
    else:
        previous = Settings.load() if (CONFIG / "settings.json").is_file() else None
        shared = session.OWNER.exists() if args.shared is None else args.shared
        if shared:
            session.check_dependencies()
        settings = configured_settings(args, previous)
        if (previous and MAIN.is_file() and args.engine == str(ENGINE) and not args.dns_ca
                and settings == previous.with_proxy(settings.proxy)
                and shared == session.OWNER.exists() and relay_active()):
            switch_proxy(previous, settings.proxy)
            return
        if previous:
            probe(settings)
        certificate = Path(args.dns_ca).read_bytes() if args.dns_ca else None
        restart_relay = False
    for executable in ("/usr/sbin/ip", "/usr/sbin/nft", SYSTEMCTL, "/usr/bin/unshare", "/usr/sbin/visudo",
                       "/usr/bin/flock", "/usr/bin/ss"):
        if not os.access(executable, os.X_OK):
            raise Error(f"Missing {executable}. See Requirements in the README.")
    manual = args.manual.read_bytes() if args.manual else None
    sources, units = read_resources(args)
    binary = None if args.update or args.engine == str(ENGINE) else Path(args.engine).read_bytes()
    LIB.mkdir(mode=0o755, parents=True, exist_ok=True)
    check_engine(settings, binary, certificate)
    rule = (
        f'Defaults!{ENTRY} env_keep += "COLORTERM LC_*"\n'
        f"{user.pw_name} ALL=(root) NOPASSWD: NOSETENV: {ENTRY} *\n"
    )
    sudoers = Path("/etc/sudoers.d/yapt")
    with tempfile.NamedTemporaryFile(mode="w", dir=sudoers.parent, prefix=".yapt-") as candidate:
        candidate.write(rule)
        candidate.flush()
        command("/usr/sbin/visudo", "-cf", candidate.name, capture=True)
    # Stop an existing instance with its own code before updating installed files.
    if MAIN.exists():
        command(SYSTEMCTL, "stop", "yapt-relay.service", "yapt-network.service")
    CONFIG.mkdir(mode=0o755, parents=True, exist_ok=True)
    ENTRY.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    for name, source in sources.items():
        atomic_write(LIB / name, source, 0o755 if name == "yapt.py" else 0o644)
    if not args.update:
        if shared:
            atomic_write(session.OWNER, f"{user.pw_uid}\n", 0o644)
        else:
            session.OWNER.unlink(missing_ok=True)
        if binary is not None:
            atomic_write(ENGINE, binary, 0o755)
        if certificate is not None:
            atomic_write(CONFIG / "dns-ca.pem", certificate, 0o644)
        atomic_write(CONFIG / "settings.json", json.dumps(settings.encode(), indent=2) + "\n", 0o644)
    atomic_write(CONFIG / "resolv.conf", f"nameserver {STUB}\noptions timeout:2 attempts:2\n", 0o644)
    nss = Path("/etc/nsswitch.conf").read_text().splitlines()
    nss = [line for line in nss if not re.match(r"^\s*hosts\s*:", line)]
    nss.append("hosts: files dns")
    atomic_write(CONFIG / "nsswitch.conf", "\n".join(nss) + "\n", 0o644)
    try:
        pwd.getpwnam(RELAY_USER)
    except KeyError:
        command("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
                "--shell", "/usr/sbin/nologin", RELAY_USER)
    for unit, contents in units.items():
        target = Path("/etc/systemd/system") / unit
        atomic_write(target, contents, 0o644)
    atomic_write(ENTRY, f'#!/bin/sh\nexec /usr/bin/python3 -I {MAIN} _enter "$@"\n', 0o755)
    atomic_write(sudoers, rule, 0o440)
    if manual is not None:
        man_page = Path("/usr/local/share/man/man1/yapt.1")
        man_page.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        atomic_write(man_page, manual, 0o644)
    atomic_write(Path("/usr/local/bin/yapt"), f'#!/bin/sh\nexec /usr/bin/python3 -I {MAIN} "$@"\n', 0o755)
    command(SYSTEMCTL, "daemon-reload")
    if restart_relay:
        command(SYSTEMCTL, "start", "yapt-relay.service")


def root_up():
    require_root()
    settings = Settings.load()
    uid = pwd.getpwnam(RELAY_USER).pw_uid
    RUNTIME.mkdir(mode=0o755, exist_ok=True)
    atomic_write(RUNTIME / "sing-box.json", json.dumps(render_engine(settings), indent=2) + "\n", 0o644)
    command(str(ENGINE), "check", "-c", str(RUNTIME / "sing-box.json"), capture=True)
    configure_network(settings, uid)


def restrict_unix_sockets(resolve_syscall):
    """Allow only UNIX sockets created in this Landlock domain or its children."""
    create_ruleset = resolve_syscall(b"landlock_create_ruleset")
    restrict_self = resolve_syscall(b"landlock_restrict_self")
    add_rule = resolve_syscall(b"landlock_add_rule")
    if min(create_ruleset, restrict_self, add_rule) < 0:
        return False

    syscall = ctypes.CDLL(None).syscall
    syscall.argtypes = [ctypes.c_long]
    syscall.restype = ctypes.c_long
    landlock_create_ruleset_version = 1
    abi = syscall(create_ruleset, ctypes.c_void_p(), ctypes.c_size_t(0),
                  ctypes.c_uint(landlock_create_ruleset_version))
    if abi < 9:  # Required for pathname UNIX socket resolution.
        return False

    class Ruleset(ctypes.Structure):
        _fields_ = [
            ("handled_access_fs", ctypes.c_uint64),
            ("handled_access_net", ctypes.c_uint64),
            ("scoped", ctypes.c_uint64),
        ]

    class PathBeneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]

    # Landlock denies cross-directory rename/link by default even for a
    # socket-only ruleset. Restore just REFER, subject to any parent policy.
    refer = 1 << 13
    rules = Ruleset(
        handled_access_fs=(1 << 16) | refer,  # LANDLOCK_ACCESS_FS_RESOLVE_UNIX
        scoped=1 << 0,  # LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET
    )
    fd = syscall(create_ruleset, ctypes.byref(rules), ctypes.c_size_t(ctypes.sizeof(rules)), ctypes.c_uint(0))
    if fd < 0:
        return False
    try:
        root = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            rule = PathBeneath(refer, root)
            if syscall(add_rule, ctypes.c_int(fd), ctypes.c_int(1), ctypes.byref(rule), ctypes.c_uint(0)):
                return False
        finally:
            os.close(root)
        return syscall(restrict_self, ctypes.c_int(fd), ctypes.c_uint(0)) == 0
    finally:
        os.close(fd)


def install_socket_filter(*, private_view=False):
    """Allow IP sockets, routing queries and UNIX sockets isolated by the filesystem or Landlock."""
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS before Landlock
        raise Error("Could not prevent privilege escalation.")
    sec = ctypes.CDLL("libseccomp.so.2")
    sec.seccomp_init.argtypes = [ctypes.c_uint32]
    sec.seccomp_init.restype = ctypes.c_void_p
    sec.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    sec.seccomp_syscall_resolve_name.restype = ctypes.c_int
    sec.seccomp_load.argtypes = [ctypes.c_void_p]
    sec.seccomp_release.argtypes = [ctypes.c_void_p]

    class Comparison(ctypes.Structure):
        _fields_ = [("arg", ctypes.c_uint), ("operator", ctypes.c_uint),
                    ("datum_a", ctypes.c_uint64), ("datum_b", ctypes.c_uint64)]

    sec.seccomp_rule_add_array.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint, ctypes.POINTER(Comparison),
    ]
    ctx = sec.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise Error("Could not create the seccomp filter.")
    allow_families = {socket.AF_INET, socket.AF_INET6, socket.AF_NETLINK}
    fail = 0x00050000 | errno.EAFNOSUPPORT  # SCMP_ACT_ERRNO
    try:
        if private_view or restrict_unix_sockets(sec.seccomp_syscall_resolve_name):
            allow_families.add(socket.AF_UNIX)
        sock = sec.seccomp_syscall_resolve_name(b"socket")
        for family in range(64):
            if family not in allow_families:
                comparison = Comparison(0, 4, family, 0)  # SCMP_CMP_EQ
                if sec.seccomp_rule_add_array(ctx, fail, sock, 1, ctypes.byref(comparison)):
                    raise Error("Could not restrict socket address families.")
        # Bubblewrap needs NETLINK_ROUTE to configure loopback in its own new
        # network namespace. Deny the other netlink protocols.
        routing_only = (Comparison * 2)(
            Comparison(0, 4, socket.AF_NETLINK, 0),  # SCMP_CMP_EQ
            Comparison(2, 1, socket.NETLINK_ROUTE, 0),  # SCMP_CMP_NE
        )
        if sec.seccomp_rule_add_array(ctx, fail, sock, len(routing_only), routing_only):
            raise Error("Could not restrict netlink protocols.")
        high = Comparison(0, 5, 64, 0)  # SCMP_CMP_GE
        if sec.seccomp_rule_add_array(ctx, fail, sock, 1, ctypes.byref(high)):
            raise Error("Could not restrict socket address families.")
        for name in (b"io_uring_setup", b"io_uring_enter", b"io_uring_register", b"socketcall"):
            number = sec.seccomp_syscall_resolve_name(name)
            if number >= 0 and sec.seccomp_rule_add_array(ctx, fail, number, 0, None):
                raise Error(f"Could not restrict {name.decode()}.")
        if sec.seccomp_load(ctx):
            raise Error("Could not apply the seccomp filter.")
    finally:
        sec.seccomp_release(ctx)


def worker(args):
    require_root()
    user = invoking_user()
    # This runs only after unshare has made mounts private and installed a private /proc.
    mount = "/usr/bin/mount"
    for name in ("resolv.conf", "nsswitch.conf"):
        command(mount, "--bind", str(CONFIG / name), f"/etc/{name}")
    session.protect_launchers(user)
    if Path("/init").is_file() and "microsoft" in os.uname().release.lower():
        command(mount, "--bind", "/dev/null", "/init")
    os.initgroups(user.pw_name, user.pw_gid)
    launch(args, user)


def launch(args, user, *, shared_cwd=None):
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    install_socket_filter(private_view=shared_cwd is not None)
    env = {key: value for key, value in os.environ.items()
           if key.lower() not in {"http_proxy", "https_proxy", "all_proxy", "no_proxy", "ftp_proxy"}
           and not key.startswith(("SUDO_", "WSL_INTEROP"))}
    env.update(HOME=user.pw_dir, USER=user.pw_name, LOGNAME=user.pw_name, PATH=args[0])
    if shared_cwd is not None:
        try:
            os.chdir(shared_cwd)
        except FileNotFoundError as exc:
            raise Error(f"Working directory {shared_cwd} is outside the shared view.") from exc
        runtime = Path("/run/user") / str(user.pw_uid)
        host = Path(user.pw_dir)
        # Keep configuration, PID files and locks separate from host services.
        # This is a persistent settings directory, not a private file vault.
        home = profiles.current.home(host)
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        if home.is_symlink() or home.stat().st_uid != user.pw_uid or home.stat().st_mode & 0o077:
            raise Error(f"Expected a private, user-owned directory at {home}.")
        env.update(HOME=str(home), XDG_RUNTIME_DIR=str(runtime), TMPDIR="/tmp",
                   XDG_CONFIG_HOME=str(home / ".config"), XDG_CACHE_HOME=str(home / ".cache"),
                   XDG_DATA_HOME=str(home / ".local/share"), XDG_STATE_HOME=str(home / ".local/state"))
        search = nested_path(host / ".local/bin", runtime, args[0])
        env["PATH"] = nested_path(host / session.LAUNCHERS, runtime, search, shadow_name="launchers")
    executable = program_path(Path(args[1]), Path(user.pw_dir))
    os.execve(str(executable), [str(executable), *args[2:]], env)


def program_path(executable, home):
    """Undo just the registry link, after entering the view and dropping privileges."""
    directory = home / session.LAUNCHERS
    prefix = ".yapt-original-"
    if executable.parent != directory or not executable.name.startswith(prefix):
        return executable
    name = executable.name[len(prefix):]
    if not APP_NAME.fullmatch(name):
        return executable
    try:
        target = executable.readlink()
    except OSError as exc:
        raise Error(f"Cannot read the executable for {name}. Check yapt list.") from exc
    if not target.is_absolute() or target.parent == directory:
        raise Error(f"Invalid executable link for {name}. Check yapt list.")
    return target


def nested_script(original):
    # Resolve the registry pointer on each invocation. Keep user symlinks,
    # including shims whose behavior depends on the invoked filename.
    # A final sentinel prevents command substitution stripping newlines.
    return ("#!/bin/sh\n"
            f'program=$(/usr/bin/readlink -n -- {shlex.quote(str(original))} && printf .) || exit 126\n'
            'program=${program%.}\n'
            'case "$program" in /*) exec "$program" "$@" ;; *) exit 126 ;; esac\n').encode()


def same_nested(item, script):
    try:
        if item.is_symlink() or not item.is_file():
            return False
        with item.open("rb") as stream:
            return stream.read(len(script) + 1) == script
    except FileNotFoundError:
        return False


def refresh_nested(shadow, directory, ready):
    """Only maintain exact copies of our own private wrappers."""
    for item in shadow.iterdir():
        if item.name in ready or not APP_NAME.fullmatch(item.name):
            continue
        source = directory / f".yapt-original-{item.name}"
        if same_nested(item, nested_script(source)):
            item.unlink(missing_ok=True)
    for name, original in ready.items():
        item = shadow / name
        script = nested_script(original)
        if os.path.lexists(item):
            if not same_nested(item, script):
                raise Error(f"Conflicting nested command: {name}.")
            if os.access(item, os.X_OK):
                continue
        atomic_write(item, script, 0o700)


def nested_path(directory, runtime, search, *, shadow_name="bin"):
    """Resolve registered names directly inside the already protected tree."""
    paths = search.split(os.pathsep)
    index = next((i for i, path in enumerate(paths) if os.path.abspath(path) == str(directory)), None)
    if index is None:
        return search
    registry = Registry(directory)
    shadow = runtime / shadow_name
    shadow.mkdir(mode=0o700, exist_ok=True)
    if shadow.is_symlink():
        raise Error("Invalid private command directory.")
    ready = {}
    for entry in directory.glob(".yapt-entry-*.json"):
        name = entry.name.removeprefix(".yapt-entry-").removesuffix(".json")
        launcher, original, _ = registry.files(name)
        if registry.ready(launcher, original):
            if shadow_name == "launchers":
                ready[name] = original
                continue
            link = shadow / name
            try:
                link.symlink_to(original)
            except FileExistsError:
                if not link.is_symlink() or link.readlink() != original:
                    raise Error(f"Conflicting nested command: {name}.")
    if shadow_name == "launchers":
        refresh_nested(shadow, directory, ready)
    paths.insert(index, str(shadow))
    return os.pathsep.join(paths)


def enter_session(args, user, *, running=False):
    for fd in (0, 1, 2):
        mode = os.fstat(fd).st_mode
        if stat.S_ISSOCK(mode) or stat.S_ISDIR(mode):
            raise Error("Shared mode cannot import sockets or directories as standard streams.")
    cwd = os.getcwd()
    os.initgroups(user.pw_name, user.pw_gid)
    if not running:
        command(SYSTEMCTL, "start", session.UNIT)
    session.join(user)
    pid = os.fork()
    if pid:
        sys.exit(session.wait_for_command(pid))
    os.chroot(session.VIEW)
    os.chdir("/")
    launch(args, user, shared_cwd=cwd)


def check_launch_units(shared):
    """Check every required unit. is-active alone succeeds if *any* one is active."""
    units = (NETWORK, RELAY, session.UNIT) if shared else (NETWORK, RELAY)
    result = command(SYSTEMCTL, "is-active", *units, check=False, capture=True)
    states = result.stdout.splitlines()
    if result.returncode or len(states) != len(units) or states[:2] != ["active", "active"]:
        raise Error("Isolation is down. Check the services with yapt doctor.")
    return shared and states[2] == "active"


def enter(args):
    require_root()
    user = invoking_user()
    if len(args) < 2 or not Path(args[1]).is_absolute():
        raise Error("Launching an app requires an absolute executable path.")
    if not (RUNTIME / "owned").exists():
        raise Error("Isolation is down. Check the services with yapt doctor.")
    shared = session.OWNER.exists()
    if profiles.current.name and (not shared or int(session.OWNER.read_text()) != user.pw_uid):
        raise Error("This profile is not available to the invoking user.")
    running = check_launch_units(shared)
    command("/usr/sbin/nft", "list", "table", "inet", RULESET, capture=True)
    settings = Settings.load()
    probe(settings, verify_udp=False)
    if shared:
        enter_session(args, user, running=running)
        return
    descriptor = os.open(f"/run/netns/{NS}", os.O_RDONLY | os.O_CLOEXEC)
    try:
        session.setns(descriptor, session.NEWNET)
    finally:
        os.close(descriptor)
    os.execv("/usr/bin/unshare", [
        "unshare", "--mount", "--pid", "--fork", "--kill-child", "--mount-proc",
        "/usr/bin/python3", "-I", str(MAIN), "_worker", *args,
    ])


def relay_ready():
    expected = {(proto, address) for proto in ("tcp", "udp")
                for address in (f"{HOST4}:{PORT}", f"[{HOST6}]:{PORT}")}
    for _ in range(50):
        rows = command("/usr/bin/ss", "-H", "-lntu", capture=True).stdout.splitlines()
        bound = {(fields[0], fields[4]) for fields in (line.split() for line in rows) if len(fields) >= 5}
        if expected <= bound:
            return
        time.sleep(0.1)
    raise Error("sing-box did not open the expected IPv4 and IPv6 TCP and UDP sockets.")


def launcher_report(primary, legacy):
    return sorted([*primary.inspect(), *legacy.inspect()], key=lambda row: row["name"])


def print_launchers(rows):
    advice = {
        "active": "launcher active",
        "launcher-missing": "launcher missing, run yapt repair",
        "launcher-changed": "launcher changed, inspect the replacement before repair",
        "program-missing": "program missing, check the installation",
        "program-not-executable": "program is not executable",
        "path-shadowed": "put the launcher directory first in PATH and clear the shell cache",
        "unreadable": "check file permissions",
    }
    for row in rows:
        message = advice[row["state"]]
        if row["legacy"] and row["state"] == "launcher-changed":
            message = "inspect the replacement before running yapt migrate"
        print(f"{row['name']}\t{message}")


def local_status(rows, as_json):
    """Read-only snapshot. Never start a daemon or contact an external service."""
    settings = Settings.load()
    shared = session.OWNER.exists()
    services = {}
    for unit in (NETWORK, RELAY, session.UNIT):
        output = command(SYSTEMCTL, "is-active", unit, check=False, capture=True)
        services[unit] = output.stdout.strip() or "unknown"
    owned = (RUNTIME / "owned").is_file()
    owner_ok = not shared or session.OWNER.read_text().strip() == str(os.getuid())
    ok = (owned and owner_ok and services[NETWORK] == services[RELAY] == "active"
          and (not shared or services[session.UNIT] in ("active", "inactive"))
          and all(row["state"] == "active" for row in rows))
    summary = {"profile": profiles.current.name or "default",
               "mode": "shared" if shared else "per-launch", "services": services,
               "proxy": str(settings.proxy), "udp": str(settings.udp) if settings.udp else None,
               "dns": str(settings.dns), "owned": owned, "owner_ok": owner_ok,
               "local_checks_passed": ok, "launchers": rows}
    if as_json:
        print(json.dumps(summary, sort_keys=True))
    else:
        print(f"Profile: {summary['profile']}")
        print(f"Mode: {summary['mode']} | SOCKS5: {settings.proxy} | UDP: {settings.udp or 'blocked'}")
        for unit, state in services.items():
            print(f"{unit}\t{state}")
        if not owned:
            print("Network ownership marker missing.")
        if not owner_ok:
            print("The shared session belongs to a different user.")
        print_launchers(rows)
        print("Local checks only. Use yapt doctor --deep to test an isolated launch.")
    return int(not ok)


def manage_session(operation):
    if not session.OWNER.is_file() or session.OWNER.read_text().strip() != str(os.getuid()):
        raise Error("Run this as the installation user in shared mode.")
    if operation == "restart":
        if not relay_active():
            raise Error("Relay inactive. Enable the tunnel before restarting the session.")
        session.check_dependencies()
    print("Terminating all processes in the shared session.", flush=True)
    # Use normal administrator authorization. No change to launcher sudoers.
    os.execv("/usr/bin/sudo", ["sudo", "--", "/usr/bin/flock", "/run/yapt-admin.lock",
                              SYSTEMCTL, operation, session.UNIT])


def check_status():
    settings = Settings.load()
    print(f"SOCKS5: {settings.proxy} | UDP: {settings.udp or 'blocked, DNS uses DoH'}")
    for unit in (NETWORK, RELAY):
        command(SYSTEMCTL, "is-active", "--quiet", unit)
    probe(settings)
    print("Services are running and SOCKS5 responded.")
    if session.OWNER.exists():
        status = command(SYSTEMCTL, "is-active", session.UNIT, check=False, capture=True)
        state = status.stdout.strip()
        if state not in {"active", "inactive", "activating"}:
            raise Error(f"Shared environment is {state or 'unavailable'}. Check journalctl -u {session.UNIT}.")
        session.check_dependencies()
        print(f"Shared environment: {state} (starts on demand). UNIX sockets use private mounts.")
    else:
        print("Per-launch environment. Testing UNIX sockets in a child process...", flush=True)
        pid = os.fork()
        if not pid:
            install_socket_filter()
            try:
                with socket.socket(socket.AF_UNIX):
                    print("Private UNIX sockets enabled by Landlock.", flush=True)
            except OSError as error:
                if error.errno != errno.EAFNOSUPPORT:
                    raise
                print("UNIX socket creation blocked. Use --shared with bindfs for local daemons.", flush=True)
            os._exit(0)
        if os.waitpid(pid, 0)[1]:
            raise Error("Could not check the UNIX socket policy.")


def main(argv):
    if argv and argv[0] in {"_enter", "_worker", "_network_up", "_network_down", "_relay_ready", "_session"}:
        if argv[0] == "_enter":
            enter(argv[1:])
        elif argv[0] == "_session":
            require_root()
            session.serve()
        elif argv[0] == "_worker":
            worker(argv[1:])
        elif argv[0] == "_network_up":
            root_up()
        elif argv[0] == "_relay_ready":
            relay_ready()
        else:
            require_root()
            delete_owned()
        return
    parser = argparse.ArgumentParser(
        prog="yapt", description="Run Linux applications in an isolated network through SOCKS5.",
        epilog="Examples: yapt run -- COMMAND [ARGS...]  |  yapt --profile work doctor --deep")
    commands = parser.add_subparsers(dest="action", required=True)
    import projects
    projects.add_commands(commands)
    profiles.add_commands(commands)
    workspace = commands.add_parser("workspace", help="Manage extra shared project directories")
    operations = workspace.add_subparsers(dest="operation", required=True)
    operations.add_parser("list")
    for operation in ("add", "remove"):
        operations.add_parser(operation).add_argument("path")
    install = commands.add_parser("install", help="Internal installer used by enable.sh")
    install_mode = install.add_mutually_exclusive_group(required=True)
    install_mode.add_argument("--proxy")
    install_mode.add_argument("--update", action="store_true")
    udp_mode = install.add_mutually_exclusive_group()
    udp_mode.add_argument("--udp-relay")
    udp_mode.add_argument("--tcp-only", action="store_true")
    udp_mode.add_argument("--udp", action="store_true")
    shared_mode = install.add_mutually_exclusive_group()
    shared_mode.add_argument("--shared", action="store_true", default=None)
    shared_mode.add_argument("--per-launch", dest="shared", action="store_false")
    install.add_argument("--engine")
    install.add_argument("--units", required=True)
    install.add_argument("--manual", type=Path)
    install.add_argument("--dns")
    install.add_argument("--dns-name")
    install.add_argument("--dns-ca")
    proxy = commands.add_parser("proxy", help="Check, switch or restore SOCKS5").add_subparsers(
        dest="operation", required=True)
    proxy.add_parser("status", help="Show saved SOCKS5 and DNS settings and relay status")
    proxy.add_parser("test", help="Check negotiation with a candidate or the saved proxy").add_argument(
        "endpoint", nargs="?", metavar="IP:PORT")
    proxy.add_parser("set", help="Change the active proxy and interrupt open connections").add_argument(
        "endpoint", metavar="IP:PORT")
    proxy.add_parser("recover", help="Restore a stopped relay on an active network").add_argument(
        "endpoint", metavar="IP:PORT")
    add = commands.add_parser("add", help="Register an application launcher")
    add.add_argument("name")
    add.add_argument("executable", nargs="?")
    for action, help_text in (("remove", "Unregister a launcher"), ("repair", "Restore a launcher"),
                              ("migrate", "Move a legacy launcher to the dedicated directory")):
        commands.add_parser(action, help=help_text).add_argument("name")
    commands.add_parser("list", help="Check registered launchers on PATH").add_argument("--json", action="store_true")
    stats = commands.add_parser("stats", help="Read traffic counters for the selected tunnel")
    stats.add_argument("--json", action="store_true")
    stats.add_argument("--seconds", type=int, default=0, help="Measure average transfer rates over 1–60 seconds")
    commands.add_parser("status", help="Show local state without contacting the proxy").add_argument(
        "--json", action="store_true")
    commands.add_parser("session", help="Terminate all programs in a shared session").add_argument(
        "operation", choices=["stop", "restart"])
    preview = commands.add_parser("preview", help="Temporarily expose a shared development port on host loopback")
    preview.add_argument("port", type=int, help="IPv4 loopback port in the running shared session")
    preview.add_argument("--listen", type=int, default=0, help="Local host port (default: automatic)")
    preview.add_argument("--seconds", type=int, default=300, help="Lifetime in seconds, up to 3600")
    doctor = commands.add_parser("doctor", help="Test services, SOCKS5 and optional isolation checks")
    doctor.add_argument("--deep", action="store_true", help="Test a real isolated launch and local socket policy")
    doctor.add_argument("--resolve", metavar="NAME", help="Also resolve NAME in the isolated environment")
    commands.add_parser("run", help="Run a command and its children through the tunnel").add_argument(
        "command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if profiles.current.name and args.action not in {"run", "proxy", "doctor", "status", "session", "stats", "preview"}:
        raise Error("Use --profile with run, doctor, proxy, status, stats, preview or session. Registrations are global.")
    if args.action == "profile":
        if args.operation == "list":
            for profile in profiles.configured():
                state = command(SYSTEMCTL, "is-active", profile.unit("relay"), check=False,
                                capture=True).stdout.strip()
                print(f"{profile.name}\t{state or 'unknown'}")
            return
        profiles.validate(args.name)
        if os.geteuid() != 0:
            os.execv("/usr/bin/sudo", ["sudo", "--", "/usr/bin/python3", "-I", str(MAIN), *argv])
        with admin_lock():
            user = invoking_user()
            if not session.OWNER.exists() or user.pw_uid != int(session.OWNER.read_text()):
                raise Error("Enable --shared as the installation user before managing profiles.")
            profiles.manage(args, user.pw_uid)
        return
    if args.action == "workspace":
        return workspace_command(args)
    if args.action == "proxy":
        return proxy_command(args)
    if args.action == "install":
        if args.update and any((args.engine, args.shared is not None, args.udp, args.udp_relay,
                                args.tcp_only, args.dns, args.dns_name, args.dns_ca)):
            install.error("--update uses the installed engine and network settings")
        if not args.update and not args.engine:
            install.error("--engine is required with --proxy")
        with admin_lock():
            root_install(args)
        return
    if args.action == "doctor":
        if args.resolve is not None and not args.deep:
            doctor.error("--resolve requires --deep")
        if args.resolve is not None and not args.resolve.strip():
            doctor.error("--resolve requires a name")
        if args.deep and os.geteuid() == 0:
            raise Error("Run yapt doctor --deep as your regular user.")
        check_status()
        if args.deep:
            from diagnostics import deep_check
            deep_check(session.OWNER.exists(), args.resolve)
        return
    if os.geteuid() == 0:
        raise Error("Run this command as your regular user.")
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    if args.action == "project":
        return projects.manage(args, home, MAIN, atomic_write)
    primary, legacy = registries(home)
    if args.action == "run":
        arguments = args.command
        if arguments and arguments[0] == "--":
            arguments = arguments[1:]
        if not arguments:
            raise Error("Specify a command, for example yapt run -- curl https://example.com.")
        executable = shutil.which(arguments[0])
        if executable is None:
            raise Error(f"Command {arguments[0]} was not found.")
        candidate = Path(executable).name
        if APP_NAME.fullmatch(candidate) and candidate != "yapt":
            for registry in (primary, legacy):
                registered, original, entry = registry.files(candidate)
                if registered == Path(executable).absolute() and entry.exists():
                    if not registry.ready(registered, original):
                        raise Error(f"Check {candidate} with yapt list before launching it.")
                    executable = str(original)
                    break
        os.execv("/usr/bin/sudo", [
            "sudo", "-n", "--", str(ENTRY), *profiles.current.options, os.environ.get("PATH", os.defpath),
            os.path.abspath(executable), *arguments[1:],
        ])
    if args.action == "stats":
        from traffic import show
        return show(args)
    if args.action == "session":
        return manage_session(args.operation)
    if args.action == "preview":
        import asyncio
        from preview import serve
        return asyncio.run(serve(args.port, args.listen, args.seconds))
    if args.action in ("status", "list"):
        rows = [] if profiles.current.name else launcher_report(primary, legacy)
        if args.action == "status":
            return local_status(rows, args.json)
        if args.json:
            print(json.dumps(rows, sort_keys=True))
        else:
            print_launchers(rows)
        return int(any(row["state"] != "active" for row in rows))
    if args.action == "migrate":
        legacy.remove(args.name, migrate_to=primary)
        print(f"Migrated {args.name}. Run hash -r or open a new terminal, then check yapt list.")
        return
    registry = legacy if legacy.files(args.name)[2].exists() else primary
    if args.action == "add":
        registry.add(args.name, args.executable)
        print(f"Registered {args.name}. Check the command in a new terminal.")
    elif args.action == "remove":
        registry.remove(args.name)
        resolved = shutil.which(args.name)
        if resolved:
            print(f"{args.name}: normal launch resolves to {resolved}.")
        else:
            print(f"{args.name}: no executable on PATH after removal.")
        print("Run hash -r or open a new terminal to refresh your shell's command lookup.")
    else:
        registry.repair(args.name)
        print(f"{args.name}: launcher repaired.")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (Error, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"yapt: {error}", file=sys.stderr)
        sys.exit(1)

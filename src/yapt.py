#!/usr/bin/python3 -I
"""Installation, application registry, and fail-closed launcher."""
import argparse
from contextlib import contextmanager
import ctypes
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
import subprocess
import sys
import tempfile
import time

# Python isolated mode ignores the script directory; the installed copy is root-owned.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from network import (  # noqa: E402
    CONFIG, ENGINE, HOST4, HOST6, NS, PORT, RULESET, RUNTIME, STUB,
    Endpoint, Error, Settings, command, configure_network, delete_owned, probe, render_engine,
)

LIB = Path("/usr/local/lib/yapt")
MAIN = LIB / "yapt.py"
ENTRY = Path("/usr/local/libexec/yapt-enter")
SYSTEMCTL = "/usr/bin/systemctl"
RELAY_USER = "yapt-relay"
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
    def __init__(self, directory):
        self.directory = directory

    def files(self, name):
        if not APP_NAME.fullmatch(name) or name in {"yapt", ".", ".."}:
            raise Error(f"Недопустимое имя приложения: {name!r}")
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

    def add(self, name, executable=None):
        target, original, entry = self.files(name)
        with self.locked():
            if entry.exists():
                if self.is_launcher(target, original):
                    return
                raise Error(f"Точка входа {target} изменилась. Сначала выполни yapt repair {name}.")
            if os.path.lexists(original):
                raise Error(f"Резервный файл {original} уже существует. Проверь его вручную.")
            first = shutil.which(name)
            executable = Path(os.path.abspath(executable or first or ""))
            if not executable.is_file() or not os.access(executable, os.X_OK):
                raise Error(f"Исполняемый файл {name} не найден.")
            replace = target.is_file()
            if os.path.lexists(target) and (not replace or executable != target):
                raise Error(f"Точка входа {target} занята пользователем.")
            if first and Path(os.path.abspath(first)) != target:
                search_path = [Path(os.path.abspath(item)) for item in os.get_exec_path()]
                if self.directory not in search_path or search_path.index(self.directory) >= search_path.index(Path(os.path.abspath(first)).parent):
                    raise Error(f"Добавь {self.directory} в начало PATH и открой новый терминал.")
            elif not first and self.directory not in [Path(os.path.abspath(item)) for item in os.get_exec_path()]:
                raise Error(f"Добавь {self.directory} в начало PATH и открой новый терминал.")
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

    def remove(self, name):
        target, original, entry = self.files(name)
        with self.locked():
            if not entry.exists():
                return
            if not self.is_launcher(target, original):
                raise Error(f"Точка входа {target} изменилась. Сначала выполни yapt repair {name}.")
            if json.loads(entry.read_text())["restore_original"]:
                os.replace(original, target)
            else:
                target.unlink()
                original.unlink()
            entry.unlink()

    def repair(self, name):
        target, original, entry = self.files(name)
        with self.locked():
            if not entry.exists() or not original.is_file():
                raise Error(f"Нет записи или резервного файла для {name}.")
            if self.is_launcher(target, original):
                return
            if os.path.lexists(target):
                previous = target.with_name(f".yapt-replaced-{name}-{time.time_ns()}")
                os.replace(target, previous)
                print(f"Заменённый файл сохранён в {previous}.")
            atomic_write(target, self.launch_script(original), 0o755)

    def list(self):
        for entry in sorted(self.directory.glob(".yapt-entry-*.json")):
            name = entry.name.removeprefix(".yapt-entry-").removesuffix(".json")
            target, original, _ = self.files(name)
            protected = (self.is_launcher(target, original)
                         and shutil.which(name) == str(target) and original.is_file())
            yield name, protected


def require_root():
    if os.geteuid() != 0:
        raise Error("Для настройки системы нужны права sudo.")


def invoking_user():
    value = os.environ.get("SUDO_UID", "")
    if not value.isdecimal() or int(value) == 0:
        raise Error("Запусти команду из учётной записи обычного пользователя.")
    return pwd.getpwuid(int(value))


def root_install(args):
    require_root()
    user = invoking_user()
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9-]*", user.pw_name):
        raise Error("Имя пользователя не подходит для правила sudo.")
    proxy = Endpoint.parse(args.proxy)
    udp = None if args.tcp_only else Endpoint.parse(args.udp_relay) if args.udp_relay else proxy
    settings = Settings(proxy, udp, Endpoint.parse(args.dns), args.dns_name,
                        str(CONFIG / "dns-ca.pem") if args.dns_ca else None)
    if not args.dns_name or any(char.isspace() for char in args.dns_name):
        raise Error("Укажи TLS-имя DNS-сервера.")
    for executable in ("/usr/sbin/ip", "/usr/sbin/nft", SYSTEMCTL, "/usr/bin/unshare", "/usr/sbin/visudo"):
        if not os.access(executable, os.X_OK):
            raise Error(f"Не установлен {executable}. См. зависимости в README.")
    # Stop an existing instance with its own code before updating installed files.
    if MAIN.exists():
        command(SYSTEMCTL, "stop", "yapt-relay.service", "yapt-network.service")
    LIB.mkdir(mode=0o755, parents=True, exist_ok=True)
    CONFIG.mkdir(mode=0o755, parents=True, exist_ok=True)
    ENTRY.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    for name in ("yapt.py", "network.py"):
        atomic_write(LIB / name, Path(__file__).with_name(name).read_bytes(), 0o755 if name == "yapt.py" else 0o644)
    atomic_write(ENGINE, Path(args.engine).read_bytes(), 0o755)
    if args.dns_ca:
        atomic_write(CONFIG / "dns-ca.pem", Path(args.dns_ca).read_bytes(), 0o644)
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
    for unit in ("yapt-network.service", "yapt-relay.service"):
        target = Path("/etc/systemd/system") / unit
        atomic_write(target, (Path(args.units) / unit).read_bytes(), 0o644)
    atomic_write(ENTRY, f'#!/bin/sh\nexec /usr/bin/python3 -I {MAIN} _enter "$@"\n', 0o755)
    rule = (
        f'Defaults!{ENTRY} env_keep += "COLORTERM LC_*"\n'
        f"{user.pw_name} ALL=(root) NOPASSWD: NOSETENV: {ENTRY} *\n"
    )
    sudoers = Path("/etc/sudoers.d/yapt")
    with tempfile.NamedTemporaryFile(mode="w", dir="/etc/sudoers.d", prefix=".yapt-") as candidate:
        candidate.write(rule)
        candidate.flush()
        command("/usr/sbin/visudo", "-cf", candidate.name, capture=True)
        atomic_write(sudoers, rule, 0o440)
    atomic_write(Path("/usr/local/bin/yapt"), f'#!/bin/sh\nexec /usr/bin/python3 -I {MAIN} "$@"\n', 0o755)
    command(SYSTEMCTL, "daemon-reload")


def root_up():
    require_root()
    settings = Settings.load()
    uid = pwd.getpwnam(RELAY_USER).pw_uid
    RUNTIME.mkdir(mode=0o755, exist_ok=True)
    atomic_write(RUNTIME / "sing-box.json", json.dumps(render_engine(settings), indent=2) + "\n", 0o644)
    command(str(ENGINE), "check", "-c", str(RUNTIME / "sing-box.json"), capture=True)
    configure_network(settings, uid)


def install_socket_filter():
    """Limit application sockets to IP, including programs using direct syscalls."""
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
        raise Error("Не удалось создать фильтр seccomp.")
    allow_families = {socket.AF_INET, socket.AF_INET6}
    fail = 0x00050000 | errno.EAFNOSUPPORT  # SCMP_ACT_ERRNO
    try:
        sock = sec.seccomp_syscall_resolve_name(b"socket")
        for family in range(64):
            if family not in allow_families:
                comparison = Comparison(0, 4, family, 0)  # SCMP_CMP_EQ
                if sec.seccomp_rule_add_array(ctx, fail, sock, 1, ctypes.byref(comparison)):
                    raise Error("Не удалось ограничить семейства сокетов.")
        high = Comparison(0, 5, 64, 0)  # SCMP_CMP_GE
        if sec.seccomp_rule_add_array(ctx, fail, sock, 1, ctypes.byref(high)):
            raise Error("Не удалось ограничить семейства сокетов.")
        for name in (b"io_uring_setup", b"io_uring_enter", b"io_uring_register", b"socketcall"):
            number = sec.seccomp_syscall_resolve_name(name)
            if number >= 0 and sec.seccomp_rule_add_array(ctx, fail, number, 0, None):
                raise Error(f"Не удалось ограничить {name.decode()}.")
        if sec.seccomp_load(ctx):
            raise Error("Не удалось применить фильтр seccomp.")
    finally:
        sec.seccomp_release(ctx)


def worker(args):
    require_root()
    user = invoking_user()
    # This runs only after unshare has made mounts private and installed a private /proc.
    mount = "/usr/bin/mount"
    for name in ("resolv.conf", "nsswitch.conf"):
        command(mount, "--bind", str(CONFIG / name), f"/etc/{name}")
    launcher_dir = Path(user.pw_dir) / ".local/bin"
    if launcher_dir.is_dir():
        command(mount, "--bind", str(launcher_dir), str(launcher_dir))
        command(mount, "-o", "remount,bind,ro", str(launcher_dir))
    if Path("/init").is_file() and "microsoft" in os.uname().release.lower():
        command(mount, "--bind", "/dev/null", "/init")
    # Keep terminal job control in the caller's shell. The unshare parent forwards
    # termination to its namespace init and the application takes normal signals.
    os.initgroups(user.pw_name, user.pw_gid)
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
        raise Error("Не удалось запретить повышение привилегий.")
    install_socket_filter()
    env = {key: value for key, value in os.environ.items()
           if key.lower() not in {"http_proxy", "https_proxy", "all_proxy", "no_proxy", "ftp_proxy"}
           and not key.startswith(("SUDO_", "WSL_INTEROP"))}
    env.update(HOME=user.pw_dir, USER=user.pw_name, LOGNAME=user.pw_name, PATH=args[0])
    os.execve(args[1], args[1:], env)


def enter(args):
    require_root()
    invoking_user()
    if len(args) < 2 or not Path(args[1]).is_absolute():
        raise Error("Для запуска требуется абсолютный путь к приложению.")
    if not (RUNTIME / "owned").exists() or any(
        command(SYSTEMCTL, "is-active", "--quiet", unit, check=False).returncode
        for unit in ("yapt-network.service", "yapt-relay.service")
    ):
        raise Error("Изоляция не запущена. Проверь службы командой ./check.sh.")
    command("/usr/sbin/nft", "list", "table", "inet", RULESET, capture=True)
    settings = Settings.load()
    probe(settings, verify_udp=False)
    descriptor = os.open(f"/run/netns/{NS}", os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.setns(descriptor, os.CLONE_NEWNET)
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
    raise Error("sing-box не открыл ожидаемые TCP- и UDP-сокеты IPv4 и IPv6.")


def check_status():
    settings = Settings.load()
    print(f"SOCKS5: {settings.proxy} | UDP: {settings.udp or 'заблокирован, кроме DNS через DoH'}")
    for unit in ("yapt-network.service", "yapt-relay.service"):
        command(SYSTEMCTL, "is-active", "--quiet", unit)
    probe(settings)
    print("Службы запущены. SOCKS5 ответил на проверку.")


def main(argv):
    if argv and argv[0] in {"_enter", "_worker", "_network_up", "_network_down", "_relay_ready"}:
        if argv[0] == "_enter":
            enter(argv[1:])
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
    parser = argparse.ArgumentParser(prog="yapt", description="Запуск Linux-приложений в отдельной сети через SOCKS5.")
    commands = parser.add_subparsers(dest="action", required=True)
    install = commands.add_parser("install")
    install.add_argument("--proxy", default="127.0.0.1:10808")
    install.add_argument("--udp-relay")
    install.add_argument("--tcp-only", action="store_true")
    install.add_argument("--engine", required=True)
    install.add_argument("--units", required=True)
    install.add_argument("--dns", default="1.1.1.1:443")
    install.add_argument("--dns-name", default="cloudflare-dns.com")
    install.add_argument("--dns-ca")
    add = commands.add_parser("add")
    add.add_argument("name")
    add.add_argument("executable", nargs="?")
    for action in ("remove", "repair"):
        commands.add_parser(action).add_argument("name")
    commands.add_parser("list")
    commands.add_parser("doctor")
    commands.add_parser("run").add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.action == "install":
        if args.tcp_only and args.udp_relay:
            raise Error("--tcp-only и --udp-relay исключают друг друга.")
        root_install(args)
        return
    if args.action == "doctor":
        check_status()
        return
    if os.geteuid() == 0:
        raise Error("Запусти эту команду от обычного пользователя.")
    registry = Registry(Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/bin")
    if args.action == "run":
        arguments = args.command
        if arguments and arguments[0] == "--":
            arguments = arguments[1:]
        if not arguments:
            raise Error("Укажи команду, например yapt run -- curl https://example.com.")
        executable = shutil.which(arguments[0])
        if executable is None:
            raise Error(f"Команда {arguments[0]} не найдена.")
        candidate = Path(executable).name
        if APP_NAME.fullmatch(candidate) and candidate != "yapt":
            registered, original, entry = registry.files(candidate)
            if registered == Path(executable).absolute() and entry.exists():
                executable = str(original)
        os.execv("/usr/bin/sudo", [
            "sudo", "-n", "--", str(ENTRY), os.environ.get("PATH", os.defpath),
            os.path.abspath(executable), *arguments[1:],
        ])
    if args.action == "list":
        results = list(registry.list())
        for name, protected in results:
            print(f"{name}\t{'лаунчер активен' if protected else 'проверь путь или выполни yapt repair'}")
        return int(any(not protected for _, protected in results))
    if args.action == "add":
        registry.add(args.name, args.executable)
        print(f"{args.name} зарегистрировано. Проверь команду из нового терминала.")
    else:
        getattr(registry, args.action)(args.name)
        print(f"{args.name}: {args.action} выполнено.")


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (Error, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"yapt: {error}", file=sys.stderr)
        sys.exit(1)

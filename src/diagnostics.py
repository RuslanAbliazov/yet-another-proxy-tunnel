"""On-demand checks through the installed, unprivileged launch path."""
from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import pwd
import secrets
import select
import socket
import subprocess
import sys
import tempfile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import profiles

if __name__ == "__main__":
    profiles.initialize(sys.argv)

from network import APP4, APP6, NS, PEER, STUB, Error

YAPT = "/usr/local/bin/yapt"


def run_check(label, *args):
    print(f"Checking {label}...", flush=True)
    try:
        result = subprocess.run([YAPT, *profiles.current.options, *args], stdin=subprocess.DEVNULL, timeout=40)
    except subprocess.TimeoutExpired as exc:
        raise Error(f"Timed out checking {label}.") from exc
    if result.returncode:
        raise Error(f"Failed checking {label} (exit {result.returncode}).")


def deep_check(shared, resolve):
    # Host launchers always select the default tunnel. A named profile
    # has no registrations and must be tested through its own run command.
    if not profiles.current.name:
        run_check("registered launchers", "list")
    home = pwd.getpwuid(os.getuid()).pw_dir
    launch = ("run", "--", "/usr/bin/python3", "-I", str(Path(__file__).resolve()), *profiles.current.options)
    with tempfile.TemporaryDirectory(dir=home, prefix=".yapt-check-") as directory, ExitStack() as stack:
        host = str(Path(directory) / "host.sock")
        token = "yapt-" + secrets.token_hex(12)
        traps = []
        for address in (host, "\0" + token):
            listener = stack.enter_context(socket.socket(socket.AF_UNIX))
            listener.bind(address)
            listener.listen()
            traps.append(listener)
        mode = "shared" if shared else "per-launch"
        net = os.stat(f"/run/netns/{NS}").st_ino
        if net == os.stat("/proc/self/ns/net").st_ino:
            raise Error("The named network is the host network.")
        pid_ns = os.stat("/proc/self/ns/pid").st_ino
        run_check("isolated launch", *launch, mode, token, host, str(net), str(pid_ns), resolve or "")
        if select.select(traps, [], [], 0)[0]:
            raise Error("A diagnostic connection reached the host.")
        if shared:
            run_check("detached server reuse", *launch, "connect", token)
    print("Deep checks passed.")


def check_network(net, host_pid_ns):
    if os.geteuid() == 0 or os.stat("/proc/self/ns/net").st_ino != int(net):
        raise Error("Expected an unprivileged process in the YAPT network.")
    if os.stat("/proc/self/ns/pid").st_ino == int(host_pid_ns):
        raise Error("Application still sees the host PID namespace.")
    # Query the kernel from child processes without transmitting any packets.
    for family, address, source in (("-4", "192.0.2.1", APP4), ("-6", "2001:db8::1", APP6)):
        routes = subprocess.run(["/usr/sbin/ip", family, "-j", "route", "get", address],
                                capture_output=True, text=True, timeout=5, check=True)
        route = json.loads(routes.stdout)
        if not route or route[0].get("dev") != PEER or route[0].get("prefsrc") != source:
            raise Error(f"Unexpected isolated route for {address}.")
    servers = [line.split()[1:] for line in Path("/etc/resolv.conf").read_text().splitlines()
               if line.split()[:1] == ["nameserver"]]
    if servers != [[STUB]]:
        raise Error("The isolated DNS stub is missing or another resolver is exposed.")
    print("Network and PID namespaces, child IPv4/IPv6 routes and DNS stub passed.", flush=True)


def check_host_sockets(host, token, shared):
    for address in (host, "\0" + token):
        try:
            client = socket.socket(socket.AF_UNIX)
        except OSError as exc:
            if not shared and exc.errno == errno.EAFNOSUPPORT:
                print("UNIX sockets are blocked for per-launch commands.", flush=True)
                return
            raise
        with client:
            client.settimeout(2)
            result = client.connect_ex(address)
            if result == 0:
                raise Error("A host UNIX socket was reachable.")
            if result not in (errno.ENOENT, errno.ECONNREFUSED, errno.EPERM, errno.EACCES):
                raise Error(f"Unexpected UNIX socket error: {os.strerror(result)}")
    print("Host pathname and abstract UNIX sockets were unreachable.", flush=True)


def serve_once(path, token):
    # Bind and listen before the launcher exits. The second invocation must
    # reach this same detached process. Nothing survives a failed test for long.
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(path)
        try:
            listener.listen(1)
            listener.settimeout(20)
            pid = os.fork()
        except BaseException:
            os.unlink(path)
            raise
        if pid:
            return
        try:
            os.setsid()
            with open("/dev/null", "rb+") as sink:
                for fd in (0, 1, 2):
                    os.dup2(sink.fileno(), fd)
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(2)
                conn.sendall(token.encode())
        finally:
            os.unlink(path)
            os._exit(0)


def isolated(mode, token, *args):
    if mode != "connect":
        host, net, pid_ns, resolve = args
        check_network(net, pid_ns)
        check_host_sockets(host, token, mode == "shared")
        if resolve:
            socket.getaddrinfo(resolve, 443, type=socket.SOCK_STREAM)
            print("Requested name resolved in the isolated environment.", flush=True)
    if mode == "per-launch":
        return
    path = str(Path(os.environ["XDG_RUNTIME_DIR"]) / (token + ".sock"))
    if mode == "shared":
        serve_once(path, token)
    elif mode == "connect":
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(3)
            client.connect(path)
            with client.makefile("rb") as stream:
                if stream.read(len(token)) != token.encode():
                    raise Error("The detached diagnostic server returned an unexpected reply.")
        print("A second isolated launch reached the detached server.")


if __name__ == "__main__":
    try:
        isolated(*sys.argv[1:])
    except (Error, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"yapt diagnostic: {error}", file=sys.stderr)
        sys.exit(1)

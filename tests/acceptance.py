#!/usr/bin/env python3
"""Privileged integration suite. Run as the normal user on a disposable Linux host."""
import argparse
from contextlib import contextmanager
import ipaddress
import json
import os
from pathlib import Path
import select
import shutil
import socket
import socketserver
import ssl
import struct
import subprocess
import tempfile
import threading
import time

from shared import exercise_shared
from cli_smoke import MODEL_PORT, serve_model

ROOT = Path(__file__).resolve().parents[1]
APP = "yapt-test-client"
V4, V6, DNS = "192.0.2.77", "2001:db8::77", "192.0.2.53"
HOST = "10.245.237.1"
PAYLOAD = b"yapt-tcp-marker"


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def run(*args, check=True, **kwargs):
    result = subprocess.run(args, check=False, text=True, timeout=100, **kwargs)
    if check and result.returncode:
        raise AssertionError(f"Command {args!r} exited {result.returncode}\n{result.stdout or ''}{result.stderr or ''}")
    return result


def exact(sock, length):
    data = b""
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise EOFError
        data += chunk
    return data


def decode_target(packet):
    family = packet[0]
    size = {1: 4, 4: 16}[family]
    return str(ipaddress.ip_address(packet[1:1 + size])), struct.unpack("!H", packet[1 + size:3 + size])[0]


class SocksFixture(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, tls):
        super().__init__(("127.0.0.1", 0), Handler)
        self.tls = tls
        self.events = []
        self.offline = threading.Event()
        self.stopped = threading.Event()
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(self.server_address)
        self.udp.settimeout(0.1)
        self.tasks = [
            threading.Thread(target=self.serve_forever, daemon=True),
            threading.Thread(target=self.serve_udp, daemon=True),
        ]

    def __enter__(self):
        for task in self.tasks:
            task.start()
        return self

    def __exit__(self, *exc):
        self.stopped.set()
        self.shutdown()
        self.server_close()
        for task in self.tasks:
            task.join(timeout=3)
        self.udp.close()

    def serve_udp(self):
        while not self.stopped.is_set():
            try:
                packet, source = self.udp.recvfrom(65535)
            except TimeoutError:
                continue
            if self.offline.is_set():
                continue
            try:
                host, port = decode_target(packet[3:])
            except (KeyError, ValueError, struct.error):
                continue
            start = 10 if ":" not in host else 22
            if host in (V4, V6) and port in (443, 43911):
                self.events.append(("udp", host, port))
                self.udp.sendto(packet[:start] + b"echo:" + packet[start:], source)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        sock.settimeout(5)
        try:
            self.dialog(sock)
        except (EOFError, OSError, KeyError, ValueError, struct.error):
            return

    def dialog(self, sock):
        if self.server.offline.is_set() or exact(sock, 1) != b"\x05":
            return
        exact(sock, exact(sock, 1)[0])
        sock.sendall(b"\x05\x00")
        version, action, reserved, family = exact(sock, 4)
        if (version, reserved) != (5, 0):
            return
        if family not in (1, 4):
            return
        host, port = decode_target(bytes([family]) + exact(sock, {1: 6, 4: 18}[family]))
        reply = b"\x05\x00\x00\x01\x7f\x00\x00\x01" + struct.pack("!H", self.server.server_address[1])
        if action == 3:
            sock.sendall(reply)
            while not self.server.offline.is_set() and not self.server.stopped.is_set():
                try:
                    if not sock.recv(1):
                        break
                except TimeoutError:
                    continue
        elif action == 1 and host in (V4, V6) and port == 43910:
            self.server.events.append(("tcp", host))
            sock.sendall(reply)
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = sock.recv(4096)
                if not chunk:
                    return
                request += chunk
            sock.sendall(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
                + str(len(PAYLOAD)).encode() + b"\r\n\r\n" + PAYLOAD
            )
        elif action == 1 and host == V4 and port == MODEL_PORT and (
                os.environ.get("YAPT_TEST_CLI") or os.environ.get("YAPT_TEST_OPENCODE")):
            # This endpoint exists only inside the SOCKS fixture. There is
            # no listening HTTP port or upstream service to fall back to.
            sock.sendall(reply)
            serve_model(sock, self.server.events)
        elif action == 1 and host == DNS and port == 443:
            self.server.events.append(("doh-connect", host))
            sock.sendall(reply)
            try:
                self.doh(sock)
            except (OSError, EOFError) as err:
                self.server.events.append(("doh-error", str(err)))
                raise
        else:
            sock.sendall(b"\x05\x02" + reply[2:])

    def doh(self, sock):
        with self.server.tls.wrap_socket(sock, server_side=True) as secure, secure.makefile("rb") as stream:
            headers = {}
            request = stream.readline()
            if not request.startswith(b"POST /dns-query "):
                return
            while line := stream.readline().strip():
                key, value = line.split(b":", 1)
                headers[key.lower()] = value.strip()
            data = stream.read(int(headers[b"content-length"]))
            offset = 12
            while data[offset]:
                offset += data[offset] + 1
            qend = offset + 5
            question = data[12:qend]
            answer = b""
            if question[-4:-2] == b"\x00\x01":
                answer = b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x1e\x00\x04" + socket.inet_aton(V4)
                self.server.events.append(("doh", host_from_query(question[:-4])))
            response = data[:2] + struct.pack("!HHHHH", 0x8180, 1, bool(answer), 0, 0) + question + answer
            secure.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/dns-message\r\nConnection: close\r\n"
                b"Content-Length: " + str(len(response)).encode() + b"\r\n\r\n" + response
            )


def host_from_query(data):
    labels = []
    position = 0
    while data[position]:
        size = data[position]
        labels.append(data[position + 1:position + 1 + size].decode())
        position += size + 1
    return ".".join(labels)


CLIENT = '''#!/usr/bin/python3
import errno
import socket
import sys
from pathlib import Path
if sys.argv[1] == "marker":
    Path(sys.argv[2]).touch()
elif sys.argv[1] == "unix":
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(3)
            client.connect(sys.argv[2])
    except OSError as err:
        assert err.errno in (errno.EAFNOSUPPORT, errno.EACCES, errno.EPERM), err
    else:
        raise RuntimeError("Host UNIX socket was reachable")
elif sys.argv[1] == "netlink":
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE):
        pass
    try:
        socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_USERSOCK)
    except OSError as err:
        assert err.errno == errno.EAFNOSUPPORT, err
    else:
        raise RuntimeError("Unexpected netlink protocol was available")
elif sys.argv[1] == "dns":
    print(socket.getaddrinfo(sys.argv[2], 443, socket.AF_INET)[0][4][0])
elif sys.argv[1] == "udp":
    family = socket.AF_INET6 if ":" in sys.argv[2] else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as client:
        client.settimeout(4)
        client.connect((sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 43911))
        client.send(b"yapt-udp")
        print(client.recv(1024).decode())
elif sys.argv[1] == "hold":
    print("ready", flush=True)
    for line in sys.stdin:
        host, port, proto = line.split()
        try:
            kind = socket.SOCK_STREAM if proto == "tcp" else socket.SOCK_DGRAM
            with socket.socket(socket.AF_INET, kind) as client:
                client.settimeout(1.5)
                client.connect((host, int(port)))
                if proto == "udp":
                    client.send(b"yapt-bypass")
                elif host != "10.245.237.1":
                    client.sendall(b"GET / HTTP/1.1\\r\\nHost: fixture\\r\\n\\r\\n")
                data = client.recv(256)
                print("data" if data else "blocked", flush=True)
        except OSError:
            print("blocked", flush=True)
'''


def line_from(process):
    require(select.select([process.stdout], [], [], 12)[0], "No response from the existing isolated session")
    return process.stdout.readline().strip()


def ask_client(process, address, port, proto="tcp"):
    process.stdin.write(f"{address} {port} {proto}\n")
    process.stdin.flush()
    return line_from(process)


@contextmanager
def host_traps():
    """Catch the same egress if the guarded veth lets packets reach the host."""
    tcp = socket.socket()
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    with tcp, udp:
        tcp.bind((HOST, 0))
        tcp.listen()
        udp.bind((HOST, 0))
        yield tcp, udp
        require(not select.select([tcp, udp], [], [], 0.1)[0], "Direct TCP or UDP reached the host")


def fixture_context(directory):
    cert, key = directory / "cert.pem", directory / "key.pem"
    run("openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
        "-subj", "/CN=resolver.test", "-addext", "subjectAltName=DNS:resolver.test",
        "-keyout", str(key), "-out", str(cert), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    tls.set_alpn_protocols(["http/1.1"])
    return SocksFixture(tls), cert


def exercise(directory, engine):
    binary = directory / APP
    binary.write_text(CLIENT)
    binary.chmod(0o755)
    launcher = Path.home() / ".local/share/yapt/bin" / APP
    manual = Path("/usr/local/share/man/man1/yapt.1")
    require(not launcher.exists(), f"{launcher} already exists")
    os.environ["PATH"] = f"{launcher.parent}:{directory}:/usr/local/bin:/usr/bin:/bin"
    fixture, cert = fixture_context(directory)
    with fixture:
        proxy = f"{fixture.server_address[0]}:{fixture.server_address[1]}"
        enable = [str(ROOT / "enable.sh"),
                  "--dns", f"{DNS}:443", "--dns-name", "resolver.test", "--dns-ca", str(cert)]
        if engine:
            enable += ["--sing-box", engine]
        try:
            run(*enable, "--proxy", proxy, "--app", APP)
            # Simulate an updater that atomically replaces its own binary.
            wrapper = launcher.read_bytes()
            updated = directory / "updated"
            updated.write_text(CLIENT + '\nif sys.argv[1] == "version": print("v2")\n')
            updated.chmod(0o755)
            updated.replace(binary)
            require(launcher.read_bytes() == wrapper, "Installer overwrote the launcher")
            require(run(APP, "version", capture_output=True).stdout.strip() == "v2", "Stale binary")
            require(run("yapt", "run", "--", APP, "version", capture_output=True).stdout.strip() == "v2",
                    "Explicit run selected a stale binary")
            run("systemctl", "is-enabled", "yapt-relay.service")
            page = run("man", "-w", "yapt", capture_output=True)
            require(Path(page.stdout.strip()) == manual, "man did not find the installed yapt page")
            for destination in (V4, f"[{V6}]"):
                output = run("yapt", "run", "--", "/usr/bin/curl", "-q", "--proxy", "",
                             "--noproxy", "*", "--fail", "--silent", "--max-time", "8",
                             f"http://{destination}:43910", capture_output=True)
                require(output.stdout.encode() == PAYLOAD, "Curl response did not come through the fixture")
            for destination in (V4, V6):
                output = run(str(launcher), "udp", destination, capture_output=True)
                require(output.stdout.strip() == "echo:yapt-udp", f"UDP echo failed for {destination}")
            try:
                output = run(str(launcher), "dns", "nonce.acceptance.test", capture_output=True)
            except AssertionError:
                print(f"SOCKS fixture events before DNS failure: {fixture.events}", flush=True)
                run("yapt", "run", "--", "/usr/bin/cat", "/etc/resolv.conf", "/etc/nsswitch.conf", check=False)
                run("sudo", "-n", "/usr/sbin/nft", "list", "table", "inet", "yapt_guard", check=False)
                raise
            require(output.stdout.strip() == V4, "DNS failed")
            require(("doh", "nonce.acceptance.test") in fixture.events, "DNS did not go through the SOCKS-controlled DoH endpoint")
            for destination in (V4, V6):
                output = run(str(launcher), "udp", destination, "443", capture_output=True)
                require(output.stdout.strip() == "echo:yapt-udp", f"Low-port UDP echo failed for {destination}")
            require(all(("tcp", address) in fixture.events and
                        all(("udp", address, port) in fixture.events for port in (443, 43911))
                        for address in (V4, V6)), "Fixture did not observe both IP families and protocols")
            host_socket = directory / "host.sock"
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(str(host_socket))
                listener.listen()
                run(str(launcher), "unix", str(host_socket))
            run(str(launcher), "netlink")
            run("yapt", "doctor", "--deep", "--resolve", "doctor.acceptance.test")
            require(("doh", "doctor.acceptance.test") in fixture.events, "Doctor missed isolated DoH")
            run("yapt", "run", "--", "/usr/sbin/ip", "link", "show", "dev", "lo")
            with host_traps() as (tcp, udp):
                with subprocess.Popen([str(launcher), "hold"], text=True, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE) as held:
                    try:
                        require(line_from(held) == "ready", "Application did not launch in isolation")
                        require(ask_client(held, V4, 43910) == "data", "Existing session cannot use SOCKS")
                        fixture.offline.set()
                        require(ask_client(held, V4, 43910) == "blocked", "SOCKS failure did not fail closed")
                        require(ask_client(held, HOST, tcp.getsockname()[1]) == "blocked", "Direct TCP bypass")
                        require(ask_client(held, HOST, udp.getsockname()[1], "udp") == "blocked", "Direct UDP bypass")
                        run("sudo", "-n", "systemctl", "stop", "yapt-relay.service")
                        require(run("yapt", "doctor", "--deep", check=False).returncode != 0,
                                "Doctor accepted a stopped relay")
                        require(ask_client(held, HOST, tcp.getsockname()[1]) == "blocked", "Relay stop opened direct access")
                        marker = directory / "must-not-execute"
                        status = run(str(launcher), "marker", str(marker), check=False, capture_output=True)
                        require(status.returncode != 0 and not marker.exists(), "Application ran with relay stopped")
                    finally:
                        held.stdin.close()
                        held.wait(timeout=12)
            fixture.offline.clear()
            run(str(ROOT / "disable.sh"))
            require(launcher.exists(), "Disabling must leave the fail-closed launcher in place")
            # Simulate updating an older installation that had no manual.
            run("sudo", "-n", "rm", "--", str(manual))
            run(str(ROOT / "enable.sh"), "--update")
            page = run("man", "-P", "cat", "yapt", capture_output=True)
            require("SOCKS5" in page.stdout and "EXIT STATUS" in page.stdout,
                    "Updating did not install a readable yapt manual")
            for check in ("is-active", "is-enabled"):
                status = run("systemctl", check, "yapt-relay.service", check=False, capture_output=True)
                require(status.returncode != 0, "Updating unexpectedly enabled the disabled relay")
            run(*enable, "--proxy", proxy)
            run(str(launcher), "udp", V4)
            with SocksFixture(fixture.tls) as replacement:
                fixture.offline.set()
                address, port = replacement.server_address
                run(*enable, "--proxy", f"{address}:{port}", "--tcp-only")
                saved = Path("/etc/yapt/settings.json").read_bytes()
                run(str(ROOT / "enable.sh"), "--update")
                require(Path("/etc/yapt/settings.json").read_bytes() == saved,
                        "Updating altered the saved network settings")
                run("systemctl", "is-enabled", "yapt-relay.service")
                result = run("yapt", "list", capture_output=True)
                require(result.stdout.strip() == f"{APP}\tlauncher active",
                        "App registration or the English launcher status was lost")
                run("yapt", "run", "--", "/usr/bin/curl", "-q", "--proxy", "", "--noproxy", "*",
                    "--fail", "--silent", "--max-time", "8", f"http://{V4}:43910")
                require(("tcp", V4) in replacement.events, "TCP did not switch to the new proxy")
                result = run(str(launcher), "dns", "switched.acceptance.test", capture_output=True)
                require(result.stdout.strip() == V4 and ("doh", "switched.acceptance.test") in replacement.events,
                        "DNS did not switch to the new proxy in TCP-only mode")
                result = run(str(launcher), "udp", V4, check=False, capture_output=True)
                require(result.returncode != 0 and ("udp", V4, 43911) not in replacement.events,
                        "TCP-only mode let UDP through")
                fixture.offline.clear()
                run(str(ROOT / "enable.sh"), "--proxy", proxy)
                require(json.loads(Path("/etc/yapt/settings.json").read_bytes()) ==
                        {**json.loads(saved), "proxy": proxy}, "Address change reset TCP-only or custom DoH")
                require(run(str(launcher), "udp", V4, check=False, capture_output=True).returncode != 0,
                        "Switch enabled UDP on a TCP-only tunnel")
            run(str(ROOT / "disable.sh"), APP)
            require(not launcher.exists(), "Explicit removal did not remove the test launcher")
            require(binary.exists(), "Explicit removal altered the original test application")
            fixture.offline.clear()
            exercise_shared(run, enable, fixture, V4, PAYLOAD)
            print("Acceptance passed: TCP, UDP, IPv6, DNS, host socket isolation, app registration, "
                  "proxy switching, updating and fail-closed.")
        finally:
            run("sudo", "-n", "systemctl", "disable", "--now", "yapt-relay.service", check=False)
            run("sudo", "-n", "systemctl", "stop", "yapt-network.service", check=False)
            if launcher.exists() and shutil.which("yapt"):
                run("yapt", "remove", APP, check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sing-box", help="Path to a trusted sing-box binary")
    parser.add_argument("--disposable-host", action="store_true", required=True,
                        help="Acknowledge this suite installs and stops the application services")
    args = parser.parse_args()
    require(os.geteuid() != 0, "Run this suite as the regular user with sudo")
    require(not Path("/etc/yapt/settings.json").exists(), "Acceptance requires a disposable host without a prior installation")
    run("sudo", "-n", "true")
    with tempfile.TemporaryDirectory(prefix="yapt-acceptance-") as temp:
        exercise(Path(temp), args.sing_box)


if __name__ == "__main__":
    main()

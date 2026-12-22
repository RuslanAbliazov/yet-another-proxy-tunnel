"""Generic client/server exercises for the disposable-host acceptance suite."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile

# This is also the test program copied into the user's home. Its server
# detaches completely, so the first launcher must exit before the second runs.
def app():
    mode, *args = sys.argv[1:]
    endpoint = os.path.join(os.environ["XDG_RUNTIME_DIR"], "background.sock")
    if mode == "start":
        if os.getpid() == 1:
            raise AssertionError("Foreground app unexpectedly became init")
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(endpoint)
            listener.listen(4)
            if os.fork():
                return
            os.setsid()
            with open("/dev/null", "rb+") as sink:
                for fd in range(3):
                    os.dup2(sink.fileno(), fd)
            listener.settimeout(45)
            while True:
                conn, _ = listener.accept()
                with conn:
                    request = conn.recv(512)
                    if request == b"pid":
                        conn.sendall(str(os.getpid()).encode())
                    elif request == b"get":
                        try:
                            with socket.create_connection((args[0], 43910), timeout=3) as tcp:
                                tcp.sendall(b"GET / HTTP/1.1\r\nHost: fixture\r\n\r\n")
                                response = tcp.makefile("rb").read()
                            conn.sendall(response.split(b"\r\n\r\n")[-1] or b"blocked")
                        except OSError:
                            conn.sendall(b"blocked")
    elif mode == "ask":
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(endpoint)
            client.sendall(args[0].encode())
            print(client.recv(512).decode())
    elif mode == "probe":
        for address in args:
            for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
                with socket.socket(socket.AF_UNIX, kind) as client:
                    client.settimeout(2)
                    target = address.replace("@", "\0", 1) if address.startswith("@") else address
                    try:
                        if kind == socket.SOCK_STREAM:
                            client.connect(target + "-stream")
                        else:
                            client.sendto(b"probe", target + "-dgram")
                    except (FileNotFoundError, ConnectionRefusedError, PermissionError):
                        continue
                    raise AssertionError("host endpoint reachable")
        root = Path.cwd()
        (root / "staging").mkdir()
        (root / "staging/current").symlink_to("version")
        os.replace(root / "staging/current", root / "current")
        os.link(root / "current", root / "staging/link", follow_symlinks=False)
        assert Path("/tmp").is_dir() and not Path("/tmp", args[-1].split("/")[-1] + "-stream").exists()
        assert Path(endpoint).parent.stat().st_mode & 0o777 == 0o700
        subprocess.run(["yapt-nested-test", "from child"], check=True)
    elif mode == "signal":
        os.kill(os.getpid(), signal.SIGTERM)
    elif mode == "absent":
        assert not Path(endpoint).exists(), "Old daemon state was reused"
    else:
        raise ValueError(mode)


def exercise_shared(run, enable, fixture, v4, payload):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import ExitStack
    import select

    home = Path.home()
    with tempfile.TemporaryDirectory(prefix="yapt-ipc-", dir=home) as temp, ExitStack() as stack:
        work = Path(temp)
        client = work / "client"
        client.write_text("#!/usr/bin/python3\n" + Path(__file__).read_text())
        client.chmod(0o755)
        nested = work / "nested"
        (work / "resource").write_text("next to the program")
        nested.write_text('#!/bin/sh\nset -eu\ntest "${0##*/}" = nested\n'
                          'test "$(cat "$(dirname "$0")/resource")" = "next to the program"\n'
                          'test "$1" = "from child" && touch child-ok\n')
        nested.chmod(0o755)
        names = ["yapt-session-test", "yapt-nested-test"]
        proxy = f"{fixture.server_address[0]}:{fixture.server_address[1]}"
        run(*enable, "--proxy", proxy, "--shared", "--udp")
        run("yapt", "add", names[0], str(client))
        stack.callback(run, "yapt", "remove", names[0], check=False)
        run("yapt", "add", names[1], str(nested))
        stack.callback(run, "yapt", "remove", names[1], check=False)
        addresses = [str(work / "host"), "@" + work.name, "/tmp/" + work.name]
        traps = []
        for name in addresses:
            for kind, suffix in [(socket.SOCK_STREAM, "-stream"), (socket.SOCK_DGRAM, "-dgram")]:
                address = name.replace("@", "\0", 1) + suffix
                if address.startswith("/tmp/"):
                    stack.callback(Path(address).unlink, missing_ok=True)
                listener = stack.enter_context(socket.socket(socket.AF_UNIX, kind))
                listener.bind(address)
                if kind == socket.SOCK_STREAM:
                    listener.listen()
                traps.append(listener)

        def invoke(*args, launcher=False, check=True):
            cmd = [names[0]] if launcher else ["yapt", "run", "--", str(client)]
            result = run(*cmd, *args, cwd=work, check=check, stdout=subprocess.PIPE)
            return result.stdout.strip() if check else result.returncode

        snapshot = json.loads(run("yapt", "status", "--json", capture_output=True).stdout)
        assert snapshot["mode"] == "shared" and snapshot["local_checks_passed"]
        assert snapshot["services"]["yapt-session.service"] == "inactive"
        assert all(app["state"] == "active" for app in json.loads(
            run("yapt", "list", "--json", capture_output=True).stdout))
        rate = json.loads(run("yapt", "stats", "--seconds", "1", "--json", capture_output=True).stdout)
        assert rate["seconds"] >= 1 and set(rate["bytes_per_second"]) == {"sent", "received"}
        assert run("systemctl", "is-active", "--quiet", "yapt-session", check=False).returncode
        # A cold diagnostic starts the real session, then must remove its
        # private server without stopping other programs in the session.
        before_doh = [event for event in fixture.events if event[0] == "doh"]
        result = run("yapt", "doctor", "--deep", cwd=work, capture_output=True)
        assert "second isolated launch reached" in result.stdout
        assert [event for event in fixture.events if event[0] == "doh"] == before_doh
        for command in ([names[1]], ["yapt", "run", "--", names[1]]):
            run(*command, "from child", cwd=work)
            # Deleting on the host and immediately recreating from a mirror
            # used to fail with ENOENT on the second launch.
            (work / "child-ok").unlink()
        with subprocess.Popen(["yapt", "run", "--", "/usr/bin/python3", "-I", "-u", "-c",
                               "from pathlib import Path\np = Path('resource')\n"
                               "for line in __import__('sys').stdin:\n"
                               " print(p.stat().st_size if p.exists() else -1)"],
                              text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=work) as reader:
            def observed_size():
                reader.stdin.write("check\n")
                reader.stdin.flush()
                assert select.select([reader.stdout], [], [], 10)[0]
                return int(reader.stdout.readline())
            try:
                assert observed_size() == (work / "resource").stat().st_size
                (work / "edited").write_text("new")
                (work / "edited").replace(work / "resource")
                assert observed_size() == 3
                (work / "resource").unlink()
                assert observed_size() == -1
                (work / "resource").write_text("next to the program")
                assert observed_size() == (work / "resource").stat().st_size
            finally:
                reader.stdin.close()
                reader.wait(timeout=8)
        print("Running application observed host replacement, deletion and recreation without sleeps.")
        print("Launcher and explicit run preserved the installed script path and resource.")
        invoke("probe", *addresses, launcher=True)
        assert (work / "child-ok").is_file()
        assert not select.select(traps, [], [], 0.1)[0], "Host socket received app traffic"
        assert invoke("signal", check=False) in (-signal.SIGTERM, 128 + signal.SIGTERM)
        invoke("start", v4, launcher=True)
        first = invoke("ask", "pid")
        assert int(first) > 1 and invoke("ask", "pid", launcher=True) == first
        with ThreadPoolExecutor(max_workers=3) as clients:
            replies = list(clients.map(lambda _: invoke("ask", "pid"), range(3)))
        assert replies == [first] * 3, replies
        run("yapt", "doctor", "--deep", "--resolve", "diagnostic-shared.acceptance.test", cwd=work)
        assert ("doh", "diagnostic-shared.acceptance.test") in fixture.events
        assert invoke("ask", "pid") == first
        answer = run("yapt", "run", "--", "/usr/bin/getent", "ahostsv4", "shared.acceptance.test",
                     cwd=work, stdout=subprocess.PIPE)
        assert v4 in answer.stdout and ("doh", "shared.acceptance.test") in fixture.events
        before = fixture.events.count(("tcp", v4))
        assert invoke("ask", "get").encode() == payload
        assert fixture.events.count(("tcp", v4)) > before, "Daemon did not use SOCKS"
        settings = Path("/etc/yapt/settings.json")
        original = settings.read_bytes()
        def service_pid(unit):
            return run("systemctl", "show", "-p", "MainPID", "--value", unit,
                       capture_output=True).stdout.strip()

        session_pid = service_pid("yapt-session")
        relay_pid = service_pid("yapt-relay")
        # Invalid upgrade inputs must not take down a working session.
        for flags in (("--sing-box", "/usr/bin/false"), ("--dns-ca", "/dev/null")):
            result = run(enable[0], "--proxy", proxy, *flags, check=False, capture_output=True)
            assert result.returncode != 0 and settings.read_bytes() == original
            assert service_pid("yapt-session") == session_pid and service_pid("yapt-relay") == relay_pid
            assert invoke("ask", "pid") == first
        run("sudo", "-n", "systemctl", "stop", "yapt-relay")
        assert invoke("ask", "get", check=False) != 0
        run("yapt", "proxy", "recover", proxy)
        assert service_pid("yapt-session") == session_pid and invoke("ask", "pid") == first
        assert invoke("ask", "get").encode() == payload
        relay_pid = service_pid("yapt-relay")
        print("Preflight and recovery passed: invalid binary and CA rejected, daemon retained.")
        with type(fixture)(fixture.tls) as other:
            address = f"{other.server_address[0]}:{other.server_address[1]}"
            other.offline.set()
            for operation in ("test", "set"):
                assert run("yapt", "proxy", operation, address, check=False).returncode != 0
            assert run(enable[0], "--proxy", address, check=False).returncode != 0
            assert settings.read_bytes() == original and service_pid("yapt-relay") == relay_pid
            assert invoke("ask", "get").encode() == payload
            other.offline.clear()
            run("yapt", "proxy", "test", address)
            assert settings.read_bytes() == original
            run("yapt", "proxy", "set", address)
            assert address in run("yapt", "proxy", "status", capture_output=True).stdout
            assert json.loads(settings.read_bytes()) == {**json.loads(original), "proxy": address, "udp": address}
            assert service_pid("yapt-session") == session_pid and invoke("ask", "pid") == first
            assert invoke("ask", "get").encode() == payload and ("tcp", v4) in other.events
            run("yapt", "run", "--", "/usr/bin/getent", "ahostsv4", "live.acceptance.test", cwd=work)
            assert ("doh", "live.acceptance.test") in other.events
            run("yapt", "run", "--", "/usr/bin/python3", "-I", "-c",
                "import socket,sys; s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.settimeout(4); "
                "s.sendto(b'probe',(sys.argv[1],43911)); assert s.recv(32)==b'echo:probe'", v4, cwd=work)
            assert ("udp", v4, 43911) in other.events
            run(enable[0], "--proxy", proxy)
            assert settings.read_bytes() == original and service_pid("yapt-session") == session_pid
            assert invoke("ask", "pid") == first and invoke("ask", "get").encode() == payload
            print("Live switch passed: bad proxy rejected, daemon retained, TCP/UDP/DoH moved.")
        # Use an already admitted process to exercise the application data
        # path while the launcher would refuse a fresh admission.
        with subprocess.Popen(["yapt", "run", "--", "/bin/sh"], cwd=work, text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as held:
            try:
                held.stdin.write("echo ready\n")
                held.stdin.flush()
                assert select.select([held.stdout], [], [], 12)[0] and held.stdout.readline() == "ready\n"
                fixture.offline.set()
                held.stdin.write("./client ask get\n")
                held.stdin.flush()
                assert select.select([held.stdout], [], [], 12)[0] and held.stdout.readline() == "blocked\n"
                assert invoke("ask", "pid", check=False) != 0
            finally:
                fixture.offline.clear()
                held.stdin.close()
                held.wait(timeout=12)
        if os.environ.get("YAPT_TEST_CLI"):
            from cli_smoke import check_cli
            check_cli(run, work, fixture.events, v4)
        if os.environ.get("YAPT_TEST_OPENCODE"):
            from cli_smoke import check_opencode
            check_opencode(run, work, fixture.events, v4)
        run(str(Path(enable[0]).with_name("disable.sh")))
        assert run("systemctl", "is-active", "--quiet", "yapt-session", check=False).returncode != 0
        run(*enable, "--proxy", proxy, "--shared")
        invoke("absent")
        from benchmark import measure
        print("YAPT_BENCHMARK", json.dumps(measure(), sort_keys=True), flush=True)
        run(enable[0], "--update")
        assert Path("/etc/yapt/session.uid").read_text().strip() == str(os.getuid())
        invoke("absent", launcher=True)
        invoke("start", v4)
        run("yapt", "session", "restart")
        invoke("absent")
        run("yapt", "session", "stop")
        assert run("systemctl", "is-active", "--quiet", "yapt-session", check=False).returncode != 0
        run("yapt", "status")
        invoke("absent")
        print("Read-only status, restart, explicit stop and on-demand restart passed.")
        from preview_check import check_preview
        check_preview(run, work)
        invoke("absent")
        from workspace_check import test_extra_project
        test_extra_project(run)
        from parallel_profiles import test_parallel
        test_parallel(run, Path(enable[0]).parent, fixture, work, v4, payload)
        print("Shared environment passed: concurrent daemon reuse, SOCKS, DoH, fail-closed, nested command, "
              "signals, private sockets, rename, link and restart.")


if __name__ == "__main__":
    app()

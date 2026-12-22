"""Two simultaneous SOCKS fixtures, two equal loopback ports, independent lifetimes."""
from contextlib import ExitStack
import json
from pathlib import Path
import select
import subprocess


SERVER = """
import json, os, socket, sys
from pathlib import Path
s = socket.socket()
s.bind(('127.0.0.1', 34567))
s.listen()
home = Path.home()
(home / 'profile-proof').write_text(sys.argv[1])
print(json.dumps([str(home)] + [os.stat('/proc/self/ns/'+n).st_ino for n in ('pid','ipc','mnt','net')]), flush=True)
for line in sys.stdin:
    conn, _ = s.accept()
    with conn:
        conn.sendall(sys.argv[1].encode())
    print('done', flush=True)
"""
CLIENT = """
import socket
with socket.create_connection(('127.0.0.1',34567),timeout=3) as s:
    print(s.recv(128).decode())
"""


def test_parallel(run, root, fixture, work, ip, payload):
    def control(*args, **kwargs):
        return run("yapt", "profile", *args, **kwargs)

    def use(name, *args, **kwargs):
        return run("yapt", "--profile", name, *args, cwd=work, **kwargs)

    def status(name, *, healthy=True):
        result = use(name, "status", "--json", capture_output=True, check=False)
        snapshot = json.loads(result.stdout)
        assert result.returncode == int(not healthy) and snapshot["local_checks_passed"] == healthy
        assert snapshot["profile"] == name and snapshot["mode"] == "shared"
        assert set(snapshot["services"]) == {f"yapt-{kind}@{name}.service"
                                             for kind in ("network", "relay", "session")}
        return snapshot

    def counters(name):
        result = json.loads(use(name, "stats", "--json", capture_output=True).stdout)
        assert result["profile"] == name
        return result["total"]

    def read(proc):
        assert select.select([proc.stdout], [], [], 15)[0], "profile server timed out"
        return proc.stdout.readline().strip()

    def close(proc):
        proc.stdin.close()
        proc.wait(timeout=8)

    assert use("missing", "run", "--", "/bin/true", check=False).returncode
    with type(fixture)(fixture.tls) as other:
        owners = {"team": fixture, "personal": other}
        servers, ids = {}, {}
        with ExitStack() as stack:
            for name, proxy in owners.items():
                endpoint = "%s:%d" % proxy.server_address
                control("create", name, "--proxy", endpoint)
                assert control("create", name, "--proxy", endpoint, check=False).returncode
                assert use(name, "run", "--", "/bin/true", check=False).returncode
                control("start", name)
                assert status(name)["services"][f"yapt-session@{name}.service"] == "inactive"
                assert control("remove", name, check=False).returncode
                use(name, "doctor", "--deep", "--resolve", f"{name}.acceptance.test")
                assert ("doh", f"{name}.acceptance.test") in proxy.events
                proc = subprocess.Popen(["yapt", "--profile", name, "run", "--", "/usr/bin/python3",
                                         "-I", "-c", SERVER, name], cwd=work, text=True,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                stack.callback(close, proc)
                servers[name] = proc
                ids[name] = json.loads(read(proc))
            assert len(ids["team"]) == 5
            assert all(x != y for x, y in zip(ids["team"], ids["personal"])), ids
            from preview_check import check_selected
            check_selected(work, "personal", servers["personal"])
            before = status("personal")
            target = "%s:%d" % other.server_address
            original = "%s:%d" % fixture.server_address
            use("team", "proxy", "set", target)
            assert status("team")["proxy"] == target
            assert json.loads(run("yapt", "status", "--json", capture_output=True).stdout)["proxy"] == original
            run("sudo", "systemctl", "stop", "yapt-relay@team")
            assert status("team", healthy=False)["services"]["yapt-relay@team.service"] == "inactive"
            assert use("team", "run", "--", "/bin/true", check=False).returncode
            use("personal", "run", "--", "/bin/true")
            use("team", "proxy", "recover", original)
            assert status("team")["proxy"] == original and status("personal") == before
            for name, proxy in owners.items():
                proc = servers[name]
                proc.stdin.write("ready\n")
                proc.stdin.flush()
                assert use(name, "run", "--", "/usr/bin/python3", "-I", "-c", CLIENT,
                           capture_output=True).stdout.strip() == name
                assert read(proc) == "done"
                old = {n: f.events.count(("tcp", ip)) for n, f in owners.items()}
                previous = counters(name)
                actual = use(name, "run", "--", "/usr/bin/curl", "-q", "--proxy", "", "--max-time", "5",
                             "-fsS", f"http://{ip}:43910", capture_output=True)
                assert actual.stdout.encode() == payload
                latest = counters(name)
                assert all(latest[key] > value for key, value in previous.items()), (previous, latest)
                for key, server in owners.items():
                    assert server.events.count(("tcp", ip)) == old[key] + (key == name)
            other.offline.set()
            assert use("personal", "run", "--", "/bin/true", check=False).returncode
            use("team", "run", "--", "/bin/true")
            other.offline.clear()
        parent = work / "Team checkout"
        child = parent / "subpackage"
        child.mkdir(parents=True)
        def project(directory, *args, **kwargs):
            return run("yapt", "project", *args, cwd=directory, capture_output=True, **kwargs)
        def current_home():
            return project(child, "run", "--", "/usr/bin/printenv", "HOME").stdout.strip()

        (child / ".yapt.json").write_text('{"profile":"personal"}')
        assert project(child, "run", "--", "/bin/true", check=False).returncode
        project(parent, "bind", "team")
        assert current_home() == ids["team"][0]
        project(child, "bind", "personal")
        assert current_home() == ids["personal"][0]
        assert "personal" in control("list", capture_output=True).stdout
        use("team", "session", "stop")
        assert status("team")["services"]["yapt-session@team.service"] == "inactive"
        assert status("personal")["services"]["yapt-session@personal.service"] == "active"
        use("team", "session", "restart")
        assert status("team")["services"]["yapt-session@team.service"] == "active"
        print("Independent profile status, relay recovery and session control passed.")
        control("stop", "personal")
        assert project(child, "run", "--", "/bin/true", check=False).returncode
        project(child, "unbind")
        assert current_home() == ids["team"][0]
        project(parent, "unbind")
        assert project(child, "show", check=False).returncode
        print("Project selection passed for nested paths, host-only settings and a stopped profile.")
        assert use("personal", "stats", check=False).returncode
        assert counters("team")["sent_packets"] > 0
        print("Traffic totals increased in both directions and stopped profiles refused stale counters.")
        assert use("personal", "run", "--", "/bin/true", check=False).returncode
        use("team", "run", "--", "/bin/true")
        control("start", "personal")
        assert use("personal", "run", "--", "/bin/cat", str(Path(ids["personal"][0]) / "profile-proof"),
                   capture_output=True).stdout.strip() == "personal"
        run(str(root / "disable.sh"))
        for name in owners:
            for kind in ("network", "relay", "session"):
                assert run("systemctl", "is-active", "--quiet", f"yapt-{kind}@{name}", check=False).returncode
            assert use(name, "run", "--", "/bin/true", check=False).returncode
            control("remove", name)
        assert not control("list", capture_output=True).stdout.strip()
        print("Concurrent profiles passed: equal ports, different daemons, networks, homes, routes and shutdown.")

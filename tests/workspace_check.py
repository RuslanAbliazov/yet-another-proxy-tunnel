"""Exercise a genuine extra top-level project directory on a disposable host."""
import os
from pathlib import Path
import select
import socket
import sqlite3
import tempfile

WRITE_PROJECT = """
import socket, sqlite3, subprocess
from pathlib import Path

with socket.socket(socket.AF_UNIX) as sock:
    sock.settimeout(2)
    try:
        sock.connect("host.sock")
    except (FileNotFoundError, ConnectionRefusedError, PermissionError):
        pass
    else:
        raise AssertionError("Host socket reached through extra mirror")

with sqlite3.connect("demo.db") as connection:
    assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    connection.execute("CREATE TABLE runs (result TEXT)")
    connection.execute("INSERT INTO runs VALUES ('saved')")
connection.close()
Path("data 01.txt").write_text("one")
subprocess.run(["/usr/bin/git", "init", "-q"], check=True)
subprocess.run(["/usr/bin/git", "add", "--", "data 01.txt"], check=True)
"""


def test_extra_project(run):
    root = run("sudo", "mktemp", "-d", "/yapt-project-XXXXXXXX", capture_output=True).stdout.strip()
    assert root.startswith("/yapt-project-") and Path(root).parent == Path("/")
    try:
        run("sudo", "chown", str(os.getuid()), root)
        with tempfile.TemporaryDirectory(prefix="project with spaces ", dir=root) as directory:
            work = Path(directory)
            def inside(*command, check=True):
                return run("yapt", "run", "--", *command, cwd=work, check=check, capture_output=True)

            assert inside("/bin/true", check=False).returncode
            run("yapt", "workspace", "add", root)
            assert root in run("yapt", "workspace", "list", capture_output=True).stdout.splitlines()
            assert inside("/bin/true", check=False).returncode, "Existing session changed"
            run("sudo", "systemctl", "stop", "yapt-session")
            with socket.socket(socket.AF_UNIX) as trap:
                trap.bind(str(work / "host.sock"))
                trap.listen()
                inside("/usr/bin/python3", "-I", "-c", WRITE_PROJECT)
                assert not select.select([trap], [], [], 0)[0]
            assert inside("/usr/bin/git", "diff", "--cached", "--name-only").stdout.strip() == "data 01.txt"
            assert (work / "data 01.txt").read_text() == "one"
            run("yapt", "workspace", "remove", root)
            assert inside("/bin/true").returncode == 0
            run("sudo", "systemctl", "stop", "yapt-session")
            assert inside("/bin/true", check=False).returncode, "Removed workspace remained visible"
            connection = sqlite3.connect(work / "demo.db")
            try:
                assert connection.execute("SELECT result FROM runs").fetchall() == [("saved",)]
                assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            finally:
                connection.close()
            print("Custom workspace passed: isolated socket, Git index, SQLite WAL, restart and removal.")
    finally:
        run("yapt", "workspace", "remove", root, check=False)
        run("sudo", "rmdir", "--", root)

"""Use trusted loopback test servers on a disposable CI machine."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import select
import signal
import socket
import subprocess


def receive_line(process):
    assert select.select([process.stdout], [], [], 12)[0], "Timed out waiting for a local server"
    line = process.stdout.readline().strip()
    assert line, "Local server exited before announcing its address"
    return line


@contextmanager
def running_preview(work, port, *options, profile=None):
    prefix = ["--profile", profile] if profile else []
    with subprocess.Popen(["yapt", *prefix, "preview", str(port), *options], cwd=work, text=True,
                          stdout=subprocess.PIPE) as process:
        try:
            address, number = receive_line(process).rsplit(":", 1)
            assert address == "127.0.0.1"
            endpoint = (address, int(number))
            yield process, endpoint
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
            process.wait(timeout=10)
    with socket.socket() as probe:
        probe.settimeout(2)
        assert probe.connect_ex(endpoint) != 0, "Preview listener survived shutdown"


ECHO = """
import socket, threading

def reply(conn):
    with conn:
        conn.settimeout(10)
        data = conn.makefile('rb').read()
        conn.sendall(b'isolated-reply-' + data)

with socket.socket() as listener:
    listener.bind(('127.0.0.1', 0))
    listener.listen()
    listener.settimeout(15)
    print(listener.getsockname()[1], flush=True)
    clients = []
    for _ in range(3):
        conn, _ = listener.accept()
        thread = threading.Thread(target=reply, args=(conn,))
        thread.start()
        clients.append(thread)
    for thread in clients:
        thread.join()
"""


def check_preview(run, work):
    def exchange(_):
        payload = os.urandom(200000)
        with socket.create_connection(endpoint, timeout=12) as conn:
            conn.sendall(payload)
            conn.shutdown(socket.SHUT_WR)
            with conn.makefile("rb") as response:
                assert response.read() == b"isolated-reply-" + payload
    with subprocess.Popen(["yapt", "run", "--", "/usr/bin/python3", "-I", "-c", ECHO],
                          cwd=work, text=True, stdout=subprocess.PIPE) as server:
        port = int(receive_line(server))
        with running_preview(work, port) as (process, endpoint):
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(exchange, range(3)))
            assert process.poll() is None
        assert server.wait(timeout=8) == 0 and process.returncode == 0
    with running_preview(work, port, "--seconds", "1") as (process, endpoint):
        assert process.wait(timeout=6) == 0
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        result = run("yapt", "preview", str(port), "--listen", str(occupied.getsockname()[1]),
                     "--seconds", "1", cwd=work, check=False, capture_output=True)
        assert result.returncode and not result.stdout
    with running_preview(work, port) as (process, endpoint):
        run("yapt", "session", "restart")
        assert process.wait(timeout=8) != 0, "Preview survived a session replacement"
    with running_preview(work, port) as (process, endpoint):
        run("yapt", "session", "stop")
        assert process.wait(timeout=8) != 0
    assert run("yapt", "preview", str(port), "--seconds", "1", cwd=work, check=False).returncode
    assert run("systemctl", "is-active", "--quiet", "yapt-session", check=False).returncode
    print("Local preview passed: three binary streams, port conflict, Ctrl+C, expiry, restart and session stop.")


def check_selected(work, name, server):
    with running_preview(work, 34567, profile=name) as (_, endpoint):
        server.stdin.write("test\n")
        server.stdin.flush()
        with socket.create_connection(endpoint, timeout=8) as conn:
            assert conn.makefile("rb").read() == name.encode()
        assert receive_line(server) == "done"
    print("Local preview reached only the selected profile's loopback server.")

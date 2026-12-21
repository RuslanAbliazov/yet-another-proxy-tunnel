"""Check the socket policy with listeners on both sides of the launch boundary."""
from contextlib import ExitStack
import ctypes
import errno
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from yapt import install_socket_filter


def host_addresses(directory):
    root = Path(directory)
    abstract = "\0yapt-" + root.name
    return [
        (socket.SOCK_STREAM, str(root / "host.sock")),
        (socket.SOCK_STREAM, abstract),
        (socket.SOCK_DGRAM, str(root / "host-dgram.sock")),
        (socket.SOCK_DGRAM, abstract + "-dgram"),
    ]


def check_socket_policy(directory, force_seccomp):
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "prctl")
    if force_seccomp:
        with patch("yapt.restrict_unix_sockets", return_value=False):
            install_socket_filter()
    else:
        install_socket_filter()

    try:
        with socket.socket(socket.AF_UNIX):
            pass
    except OSError as error:
        if error.errno != errno.EAFNOSUPPORT:
            raise
        print("UNIX socket creation blocked by seccomp")
        return

    # Socket confinement must not change ordinary filesystem semantics.
    staging = Path(directory) / "staging"
    staging.mkdir()
    current = Path(directory) / "current"
    (staging / "current").symlink_to("release")
    os.replace(staging / "current", current)
    os.link(current, staging / "copy", follow_symlinks=False)
    for kind, address in host_addresses(directory):
        with socket.socket(socket.AF_UNIX, kind) as client:
            client.settimeout(2)
            try:
                if kind == socket.SOCK_DGRAM:
                    client.sendto(b"test", address)
                else:
                    client.connect(address)
            except PermissionError:
                continue
            raise AssertionError(f"Opened a host UNIX endpoint: {address!r}")

    address = str(Path(directory) / "private.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(address)
        listener.listen()
        listener.settimeout(3)
        child = os.fork()
        if child == 0:
            listener.close()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(address)
                client.sendall(b"private")
            os._exit(0)

        try:
            conn, _ = listener.accept()
            with conn:
                conn.settimeout(2)
                if conn.recv(128) != b"private":
                    raise AssertionError("Private UNIX reply did not arrive")
        finally:
            _, status = os.waitpid(child, 0)
            if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
                raise AssertionError(f"Private child exited with wait status {status}")
    print("Private UNIX socket worked; host pathname and abstract sockets were blocked")


class UnixSocketTests(unittest.TestCase):
    def run_policy(self, mode):
        with tempfile.TemporaryDirectory(prefix="yapt-unix-") as directory, ExitStack() as sockets:
            for kind, address in host_addresses(directory):
                listener = sockets.enter_context(socket.socket(socket.AF_UNIX, kind))
                listener.bind(address)
                if kind == socket.SOCK_STREAM:
                    listener.listen()

            result = subprocess.run(
                [sys.executable, "-B", __file__, "--check", directory, mode],
                check=False, text=True, capture_output=True, timeout=12,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result.stdout.strip()

    def test_kernel_policy(self):
        result = self.run_policy("native")
        if os.environ.get("YAPT_TEST_REQUIRE_PRIVATE_UNIX") == "1":
            self.assertTrue(result.startswith("Private UNIX socket worked"), result)
        else:
            self.assertTrue(result.startswith(("Private UNIX socket worked", "UNIX socket creation blocked")), result)
        print(result)

    def test_fallback_denies_socket_creation(self):
        self.assertEqual(self.run_policy("seccomp"), "UNIX socket creation blocked by seccomp")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--check"]:
        check_socket_policy(sys.argv[2], sys.argv[3] == "seccomp")
    else:
        unittest.main()

"""Unprivileged checks for the session launch path and the fail-closed gate."""
import os
from pathlib import Path
import pwd
import shutil
import signal
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

import session
import yapt


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.directory = self.home / ".local/bin"
        self.runtime = self.home / "runtime"
        self.runtime.mkdir()
        self.registry = yapt.Registry(self.directory)
        self.search = f"{self.directory}:/usr/bin"

    def test_nested_command_uses_original_without_a_second_sudo(self):
        with patch.dict(os.environ, {"PATH": self.search}):
            self.registry.add("nested-test", "/usr/bin/true")
            inside = yapt.nested_path(self.directory, self.runtime, self.search)
            self.assertEqual(inside, yapt.nested_path(self.directory, self.runtime, self.search))
            target = Path(shutil.which("nested-test", path=inside))
            self.assertEqual(target.resolve(), Path("/usr/bin/true"))
            self.assertIn("sudo", Path(shutil.which("nested-test")).read_text())
            self.registry.remove("nested-test")
            self.assertIsNone(shutil.which("nested-test", path=inside))

    def test_shadow_keeps_existing_path_order(self):
        with patch.dict(os.environ, {"PATH": self.search}):
            self.registry.add("nested-test", "/usr/bin/true")
        search = f"/other:{self.search}"
        inside = yapt.nested_path(self.directory, self.runtime, search)
        self.assertEqual(inside, f"/other:{self.runtime}/bin:{self.search}")

    def test_manager_failure_never_uses_normal_launch(self):
        with patch("yapt.command"), patch("yapt.os.initgroups"), patch("yapt.os.fstat") as stat_fd, \
                patch("session.join", side_effect=OSError("manager offline")), \
                patch("yapt.os.fork") as fork:
            stat_fd.return_value.st_mode = 0o010600
            with self.assertRaisesRegex(OSError, "manager offline"):
                yapt.enter_session(["/bin", "/bin/true"], pwd.getpwuid(os.getuid()))
            fork.assert_not_called()

    def test_invalid_namespace_handle_is_closed_without_setns(self):
        user = pwd.getpwuid(os.getuid())
        for data, flags in ((b"other-user", 0), (str(user.pw_uid).encode(), socket.MSG_CTRUNC)):
            with self.subTest(data=data), patch("session.socket.socket"), \
                    patch("session.peer_uid", return_value=0), \
                    patch("session.socket.recv_fds", return_value=(data, [111], flags, None)), \
                    patch("session.os.close") as close, patch("session.setns") as join:
                with self.assertRaises(yapt.Error):
                    session.join(user)
                join.assert_not_called()
                close.assert_called_once_with(111)

    @patch("session.verify_network")
    def test_session_requires_all_namespaces(self, verify):
        user = pwd.getpwuid(os.getuid())
        with patch("session.socket.socket"), patch("session.peer_uid", return_value=0), \
                patch("session.socket.recv_fds", return_value=(str(user.pw_uid).encode(), [123], 0, None)), \
                patch("session.os.close") as close, patch("session.setns") as join:
            session.join(user)
        join.assert_called_once_with(123, session.NEWNET | session.NEWNS | session.NEWPID | session.NEWIPC)
        verify.assert_called_once_with()
        close.assert_called_once_with(123)

    def test_wrong_network_refuses_startup_before_mounts(self):
        with patch("session.os.path.samefile", return_value=False), patch("session.unshare") as create:
            with self.assertRaisesRegex(yapt.Error, "network namespace"):
                session.serve()
            create.assert_not_called()

    def test_invalid_fds_never_enter_the_session(self):
        for mode in (0o140600, 0o040700):
            with self.subTest(mode=mode), patch("yapt.os.fstat") as fd, patch("session.join") as join:
                fd.return_value.st_mode = mode
                with self.assertRaisesRegex(yapt.Error, "standard streams"):
                    yapt.enter_session(["/bin", "/bin/true"], pwd.getpwuid(os.getuid()))
                join.assert_not_called()

    def test_refuse_non_root_manager(self):
        with patch("session.socket.socket"), patch("session.peer_uid", return_value=1000), \
                patch("session.socket.recv_fds") as receive:
            with self.assertRaisesRegex(yapt.Error, "Untrusted"):
                session.join(Mock())
            receive.assert_not_called()

    def test_exit_code_and_signal_status(self):
        with patch("session.signal.signal"), patch("session.os.waitpid") as wait:
            wait.return_value = (42, 7 << 8)
            self.assertEqual(session.wait_for_command(42), 7)
            wait.return_value = (42, signal.SIGTERM)
            self.assertEqual(session.wait_for_command(42), 143)

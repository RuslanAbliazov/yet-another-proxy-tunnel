import asyncio
from pathlib import Path
import stat
import unittest
from unittest.mock import Mock, patch

import network
import preview
import profiles
import session


class PreviewTests(unittest.TestCase):
    def test_limits_apply_before_checking_sessions(self):
        for values in [(0, 0, 1), (70000, 0, 1), (443, 0, 2), (8000, -1, 3), (8000, 80, 3),
                       (8000, 8080, 3601), (8000, 8080, 0)]:
            with self.subTest(values=values), patch("preview.identity") as check, self.assertRaises(network.Error):
                asyncio.run(preview.serve(*values))
            check.assert_not_called()

    def test_worker_requires_the_expected_network_and_standard_pipes(self):
        with patch("preview.os.geteuid", return_value=1000), patch("preview.os.stat", return_value=Mock(st_ino=123)), \
                patch("preview.os.fstat", return_value=Mock(st_mode=stat.S_IFSOCK)), \
                patch("preview.socket.create_connection") as connect:
            self.assertEqual(preview.worker(1234, 456), 1)
            self.assertEqual(preview.worker(1234, 123), 1)
            connect.assert_not_called()

    def test_only_installed_launcher_and_explicit_profile(self):
        with patch("profiles.current", profiles.Profile("work", 5)):
            self.assertEqual(preview.arguments(9900, 7),
                             ["/usr/local/bin/yapt", "--profile", "work", "run", "--", "/usr/bin/python3",
                              "-I", "/usr/local/lib/yapt/preview.py", "9900", "7"])
        self.assertEqual(preview.LOCAL, "127.0.0.1")

    def test_no_automatic_start(self):
        with patch.object(session, "OWNER", Mock()), patch("preview.asyncio.start_server") as bind:
            session.OWNER.read_text.side_effect = FileNotFoundError
            with self.assertRaisesRegex(network.Error, "running shared session"):
                asyncio.run(preview.serve(8000, 0, 30))
            bind.assert_not_called()

    def test_foreign_manager_refused(self):
        with patch.object(session, "OWNER", Mock()), patch.object(session, "CONTROL", Mock()), \
                patch("preview.os.getuid", return_value=1000), patch.object(Path, "stat", return_value=Mock(st_ino=3)):
            session.OWNER.read_text.return_value = "1000"
            session.CONTROL.stat.return_value = Mock(st_uid=1000, st_mode=stat.S_IFSOCK)
            with self.assertRaisesRegex(network.Error, "unavailable"):
                preview.identity()

    def test_stale_socket_or_restarted_service_never_opens_a_listener(self):
        real_close = preview.os.close
        with patch("preview.identity", return_value=(1, 2, 3, 4)), patch("network.command") as command, \
                patch("preview.os.pidfd_open", return_value=1234), patch("preview.exited", return_value=False), \
                patch("preview.os.close", wraps=preview.os.close) as close, patch("preview.listen_until_exit") as bind:
            close.side_effect = lambda fd: None if fd == 1234 else real_close(fd)
            command.side_effect = [Mock(stdout="0"), Mock(stdout="42"), Mock(stdout="43")]
            for message in ("No active", "changed"):
                with self.assertRaisesRegex(network.Error, message):
                    asyncio.run(preview.serve(8000, 0, 30))
            close.assert_any_call(1234)
            bind.assert_not_called()

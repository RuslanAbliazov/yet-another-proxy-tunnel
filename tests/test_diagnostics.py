"""Negative checks without root, system services, sockets or DNS traffic."""
import errno
import json
import os
import subprocess
import unittest
from unittest.mock import Mock, patch

import diagnostics as diag
import yapt


class DiagnosticTests(unittest.TestCase):
    def test_only_default_diagnostics_query_global_launchers(self):
        for name in ("", "team"):
            with self.subTest(name=name), patch("diagnostics.profiles.current", diag.profiles.Profile(name)), \
                    patch("diagnostics.run_check") as check, \
                    patch("diagnostics.pwd.getpwuid", side_effect=OSError("end of preamble")):
                with self.assertRaisesRegex(OSError, "end of preamble"):
                    diag.deep_check(True, None)
                if name:
                    check.assert_not_called()
                else:
                    check.assert_called_once_with("registered launchers", "list")

    def test_default_command_does_not_enter_the_tunnel(self):
        with patch("yapt.check_status") as basic, patch("diagnostics.deep_check") as deep:
            yapt.main(["doctor"])
            basic.assert_called_once()
            deep.assert_not_called()

    def test_unprivileged_deep_mode(self):
        with patch("yapt.os.geteuid", return_value=1000), patch("yapt.check_status"), \
                patch("yapt.session.OWNER", Mock(**{"exists.return_value": True})), \
                patch("diagnostics.deep_check") as deep:
            yapt.main(["doctor", "--deep"])
            deep.assert_called_once_with(True, None)
            yapt.main(["doctor", "--deep", "--resolve", "example.test"])
            deep.assert_called_with(True, "example.test")
        with patch("yapt.os.geteuid", return_value=0), self.assertRaisesRegex(diag.Error, "regular user"):
            yapt.main(["doctor", "--deep"])

    def test_failed_launch_and_timeouts_are_errors(self):
        with patch("diagnostics.subprocess.run", return_value=Mock(returncode=7)) as run:
            with self.assertRaisesRegex(diag.Error, "launch.*exit 7"):
                diag.run_check("launch", "run")
            run.side_effect = subprocess.TimeoutExpired("test", 40)
            with self.assertRaisesRegex(diag.Error, "Timed out"):
                diag.run_check("launch", "run")

    def test_network_and_pid_namespace_validation(self):
        with patch("diagnostics.os.geteuid", return_value=1000), patch("diagnostics.os.stat") as stat:
            stat.return_value.st_ino = 42
            with self.assertRaisesRegex(diag.Error, "YAPT network"):
                diag.check_network("41", "12")
            with self.assertRaisesRegex(diag.Error, "PID namespace"):
                diag.check_network("42", "42")

    def test_wrong_route_or_extra_nameserver_is_rejected(self):
        def route(dev, source):
            return Mock(stdout=json.dumps([{"dev": dev, "prefsrc": source}]))
        with patch("diagnostics.os.geteuid", return_value=1000), \
                patch("diagnostics.os.stat", return_value=Mock(st_ino=42)), \
                patch("diagnostics.subprocess.run") as run, \
                patch("diagnostics.Path.read_text") as read:
            run.return_value = route("eth0", diag.APP4)
            with self.assertRaisesRegex(diag.Error, "route"):
                diag.check_network("42", "10")
            run.side_effect = [route(diag.PEER, diag.APP4), route(diag.PEER, diag.APP6)]
            read.return_value = f"nameserver {diag.STUB}\nnameserver 127.0.0.1"
            with self.assertRaisesRegex(diag.Error, "DNS stub"):
                diag.check_network("42", "10")

    def test_host_socket_reachability_and_inconclusive_results_fail(self):
        with patch("diagnostics.socket.socket") as sock:
            for result in (0, errno.ETIMEDOUT, errno.ENFILE):
                sock.return_value.__enter__.return_value.connect_ex.return_value = result
                with self.subTest(result=result), self.assertRaises(diag.Error):
                    diag.check_host_sockets("/home/test/socket", "token", True)

    def test_seccomp_fallback_valid_only_in_per_launch_mode(self):
        with patch("diagnostics.socket.socket", side_effect=OSError(errno.EAFNOSUPPORT, "blocked")):
            diag.check_host_sockets("/home/test/socket", "token", False)
            with self.assertRaises(OSError):
                diag.check_host_sockets("/home/test/socket", "token", True)

    def test_default_probe_never_resolves_names_and_only_shared_forks(self):
        with patch("diagnostics.check_network"), patch("diagnostics.check_host_sockets"), \
                patch("diagnostics.socket.getaddrinfo") as lookup, patch("diagnostics.serve_once") as server, \
                patch.dict(os.environ, XDG_RUNTIME_DIR="/run/user/123"):
            diag.isolated("per-launch", "tag", "host", "42", "10", "")
            lookup.assert_not_called()
            server.assert_not_called()
            diag.isolated("shared", "tag", "host", "42", "10", "resolver.test")
            lookup.assert_called_once_with("resolver.test", 443, type=diag.socket.SOCK_STREAM)
            server.assert_called_once_with("/run/user/123/tag.sock", "tag")

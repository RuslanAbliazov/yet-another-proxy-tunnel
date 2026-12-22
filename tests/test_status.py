"""Local status must not depend on a live proxy or start a session."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import yapt


class StatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.primary, self.legacy = yapt.registries(self.home)
        self.binary = self.home / "demo"
        self.binary.touch(mode=0o700)
        self.env = patch.dict(os.environ, PATH=f"{self.primary.directory}:{self.home}")
        self.env.start()
        self.addCleanup(self.env.stop)
        self.primary.add("demo")

    def test_path_priority_change_is_visible_even_on_repeated_add(self):
        with patch.dict(os.environ, PATH=str(self.home)):
            self.assertEqual(next(self.primary.inspect())["state"], "path-shadowed")
            with self.assertRaisesRegex(yapt.Error, "PATH"):
                self.primary.add("demo")
        self.binary.chmod(0o600)
        self.assertEqual(next(self.primary.inspect())["state"], "program-not-executable")
        self.binary.unlink()
        self.assertEqual(next(self.primary.inspect())["state"], "program-missing")
        target = self.primary.directory / "demo"
        target.write_text("changed")
        self.assertEqual(next(self.primary.inspect())["state"], "launcher-changed")
        target.unlink()
        self.assertEqual(next(self.primary.inspect())["state"], "launcher-missing")

    def snapshot(self, session_state="inactive"):
        owner = self.home / "session.uid"
        owner.write_text(str(os.getuid()))
        endpoint = yapt.Endpoint("127.0.0.1", 1080)
        output = io.StringIO()
        def service(tool, query, unit, **kwargs):
            self.assertEqual((tool, query), (yapt.SYSTEMCTL, "is-active"))
            return Mock(stdout=session_state if unit == yapt.session.UNIT else "active")
        with patch("yapt.Settings.load", return_value=yapt.Settings(endpoint, None)), \
                patch("yapt.RUNTIME", self.home), patch("session.OWNER", owner), \
                patch("yapt.command", side_effect=service), patch("yapt.probe") as probe, redirect_stdout(output):
            rc = yapt.local_status(yapt.launcher_report(self.primary, self.legacy), True)
            probe.assert_not_called()
        return rc, json.loads(output.getvalue())

    def test_on_demand_session_is_healthy_but_failed_session_is_not(self):
        (self.home / "owned").touch()
        code, status = self.snapshot()
        self.assertEqual(code, 0)
        self.assertTrue(status["local_checks_passed"])
        self.assertIsNone(status["udp"])
        self.assertNotIn(str(self.home), json.dumps(status))
        self.assertEqual(self.snapshot("failed")[0], 1)

    def test_marker_and_launchers_are_checked(self):
        self.assertEqual(self.snapshot()[0], 1)
        (self.home / "owned").touch()
        self.binary.unlink()
        code, status = self.snapshot()
        self.assertEqual(code, 1)
        self.assertEqual(status["launchers"][0]["state"], "program-missing")

    def test_session_operations_require_the_installation_user(self):
        with patch("session.OWNER", self.home / "missing"), patch("yapt.os.execv") as launch:
            with self.assertRaises(yapt.Error):
                yapt.manage_session("stop")
            launch.assert_not_called()

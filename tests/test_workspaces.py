import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import session
import yapt


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.config = self.root / "workspaces.json"
        owner = self.root / "owner"
        owner.write_text("1037\n")
        stack.enter_context(patch.multiple(session, WORKSPACES=self.config, OWNER=owner))

    def test_only_additional_top_level_names(self):
        self.assertEqual(session.workspace_name("/data2-projects"), "data2-projects")
        for path in ("/", "", ".", "/..", "/x/../tmp", "/data/dev", "/data/", "/data\n", "/data other",
                     "/sys", "/home", "/tmp", "/run", "/dev", "/proc", "/root", "/var", "/mnt", None):
            with self.subTest(path=path), self.assertRaises(yapt.Error):
                session.workspace_name(path)

    def test_missing_or_corrupt_settings(self):
        self.assertEqual(session.workspaces(), [])
        for raw in ("oops", '{}', '["/data", "/etc"]', '["/code", 7]'):
            self.config.write_text(raw)
            with self.assertRaises(yapt.Error):
                session.workspaces()

    def test_links_files_and_vanished_sources_are_rejected(self):
        real = self.root / "real"
        real.mkdir()
        session.check_workspace(real)
        alias = self.root / "alias"
        alias.symlink_to(real)
        plain = self.root / "file"
        plain.touch()
        for path in (alias, plain, self.root / "missing"):
            with self.subTest(path=path), self.assertRaises(yapt.Error):
                session.check_workspace(path)

    def test_persistent_list_without_automatic_restart(self):
        output = io.StringIO()
        with patch("yapt.invoking_user", return_value=Mock(pw_uid=1037)), \
                patch("yapt.admin_lock"), patch("yapt.os.geteuid", return_value=0), \
                patch("yapt.command") as ctl, patch("session.check_workspace") as check, \
                contextlib.redirect_stdout(output):
            for path in ("/projects", "/data", "/data"):
                yapt.main(["workspace", "add", path])
            self.assertEqual(json.loads(self.config.read_text()), ["/data", "/projects"])
            self.assertEqual(self.config.stat().st_mode & 0o777, 0o644)
            check.reset_mock()
            yapt.main(["workspace", "remove", "/projects"])
            check.assert_not_called()
            ctl.assert_not_called()
        with patch("yapt.os.execv") as sudo, contextlib.redirect_stdout(io.StringIO()) as listed:
            yapt.main(["workspace", "list"])
            sudo.assert_not_called()
            self.assertEqual(listed.getvalue(), "/data\n")

    def test_changes_require_shared_owner(self):
        with patch("yapt.invoking_user", return_value=Mock(pw_uid=1040)), \
                patch("yapt.admin_lock"), patch("yapt.os.geteuid", return_value=0), \
                self.assertRaisesRegex(yapt.Error, "installation user"):
            yapt.main(["workspace", "add", "/data"])
        self.assertFalse(self.config.exists())

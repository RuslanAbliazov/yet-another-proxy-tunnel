from contextlib import ExitStack, redirect_stdout
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import projects
import yapt


class ProjectTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.home = root / "home"
        self.folder = root / "an example"
        self.child = self.folder / "nested"
        self.child.mkdir(parents=True)
        self.path = self.home / ".local/share/yapt/projects.json"
        stack.enter_context(patch("projects.profiles.DIRECTORY", root))
        stack.enter_context(redirect_stdout(io.StringIO()))
        for i, name in enumerate(("one", "two"), 1):
            config = root / name
            config.mkdir()
            (config / "slot").write_text(str(i))
            (config / "session.uid").write_text("1001")

    def project(self, directory, *args):
        with patch("projects.Path.cwd", return_value=directory), patch("yapt.os.geteuid", return_value=1001), \
                patch("yapt.pwd.getpwuid") as user:
            user.return_value.pw_dir = str(self.home)
            return yapt.main(["project", *args])

    def test_nearest_physical_directory_wins(self):
        self.project(self.folder, "bind", "one")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        alias = self.folder.parent / "alias"
        alias.symlink_to(self.child)
        self.assertEqual(projects.select(projects.load(self.path), alias), (self.folder, "one"))
        self.project(self.child, "bind", "two")
        self.assertEqual(projects.select(projects.load(self.path), alias), (self.child, "two"))
        self.project(self.child, "unbind")
        self.assertEqual(projects.select(projects.load(self.path), self.child), (self.folder, "one"))
        with self.assertRaises(yapt.Error):
            self.project(self.child, "unbind")

    def test_repo_file_or_similar_path_never_selects_a_profile(self):
        self.project(self.folder, "bind", "one")
        other = self.folder.with_name("an example2")
        other.mkdir()
        (other / ".yapt.json").write_text('{"profile": "two"}')
        with patch("projects.os.execv") as execute, self.assertRaises(yapt.Error):
            self.project(other, "run", "--", "tool")
        execute.assert_not_called()

    def test_stale_closest_record_never_uses_parent(self):
        self.project(self.folder, "bind", "one")
        self.project(self.child, "bind", "two")
        self.child.rename(self.folder / "old")
        self.child.mkdir()
        with self.assertRaisesRegex(yapt.Error, "changed"):
            self.project(self.child, "show")
        self.project(self.child, "bind", "two")
        with patch("projects.stamp", return_value=-1), self.assertRaisesRegex(yapt.Error, "changed"):
            self.project(self.child, "show")
        (self.folder.parent / "two" / "slot").unlink()
        with self.assertRaises(OSError):
            self.project(self.child, "show")
        self.project(self.child, "unbind")

    def test_only_installed_program_receives_unmodified_arguments(self):
        self.project(self.folder, "bind", "two")
        args = ["tool", "two words", "--profile", "one", "a;b", ""]
        with patch("projects.os.execv") as execute:
            self.project(self.child, "run", "--", *args)
        execute.assert_called_once_with("/usr/bin/python3",
            ["/usr/bin/python3", "-I", str(yapt.MAIN), "--profile", "two", "run", "--", *args])

    def test_mapping_requires_private_regular_file_and_valid_data(self):
        self.project(self.folder, "bind", "one")
        self.path.chmod(0o644)
        with self.assertRaises(yapt.Error):
            projects.load(self.path)
        self.path.chmod(0o600)
        for data in ("null", "[]", "x", '{"relative": {}}'):
            self.path.write_text(data)
            with self.assertRaises(yapt.Error):
                projects.load(self.path)
        self.path.unlink()
        self.path.symlink_to(self.child)
        with self.assertRaises(yapt.Error):
            projects.load(self.path)

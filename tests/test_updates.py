"""Registration and migration without changing the user's real PATH or apps."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from yapt import Error, nested_path, program_path, registries


class UpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.new, self.old = registries(self.home)
        self.old.directory.mkdir(parents=True)
        self.name = "example"
        self.binary = self.old.directory / self.name
        self.wrapper, self.link, self.entry = self.new.files(self.name)
        self.path = f"{self.new.directory}:{self.old.directory}:/usr/bin"
        env = patch.dict(os.environ, PATH=self.path)
        env.start()
        self.addCleanup(env.stop)
        self.install("v1")

    def install(self, version):
        incoming = self.home / "incoming"
        incoming.write_text(f"#!/bin/sh\necho {version}\n")
        incoming.chmod(0o755)
        incoming.replace(self.binary)

    def test_upgrade_keeps_launcher_and_runs_current_path(self):
        self.new.add(self.name)
        before = self.wrapper.read_bytes()
        self.install("v2")
        self.assertEqual(self.wrapper.read_bytes(), before)
        self.assertEqual(shutil.which(self.name), str(self.wrapper))
        self.assertEqual(self.link.readlink(), self.binary)
        self.assertEqual(list(self.new.list()), [(self.name, True)])
        runtime = self.home / "runtime"
        runtime.mkdir()
        search = nested_path(self.new.directory, runtime, self.path, shadow_name="launchers")
        self.assertEqual(subprocess.check_output([shutil.which(self.name, path=search)], text=True), "v2\n")
        self.new.remove(self.name)
        self.assertEqual(shutil.which(self.name), str(self.binary))
        self.assertIn("v2", self.binary.read_text())

    def test_keep_invoked_name_and_sibling_for_alias_and_nested_script(self):
        folder = self.home / "a b's $dir"
        folder.mkdir()
        tool = folder / "name with spaces"
        tool.symlink_to(self.binary)
        (folder / "resource").write_text("from sibling\n")
        self.binary.write_text('#!/bin/sh\ncat "$(dirname "$0")/resource"\nprintf "%s\\n" "$0" "$@"\n')
        self.new.add("alias", str(tool))
        link = self.new.files("alias")[1]
        direct = program_path(link, self.home)
        self.assertEqual(direct, tool)
        inside = nested_path(self.new.directory, self.home, self.path, shadow_name="launchers")
        nested = shutil.which("alias", path=inside)
        for executable in (direct, nested):
            self.assertEqual(subprocess.check_output([executable, "one two", "--flag"], text=True).splitlines(),
                             ["from sibling", str(tool), "one two", "--flag"])
        self.new.remove("alias")
        self.assertNotEqual(subprocess.run([nested]).returncode, 0)
        nested_path(self.new.directory, self.home, self.path, shadow_name="launchers")
        self.assertFalse(Path(nested).exists())

    def test_leave_ordinary_symlinks_and_legacy_files_alone(self):
        alias = self.home / "tool"
        alias.symlink_to(self.binary)
        self.assertEqual(program_path(alias, self.home), alias)
        self.old.add(self.name)
        original = self.old.files(self.name)[1]
        self.assertEqual(program_path(original, self.home), original)

    def test_bad_registry_link_is_rejected(self):
        self.new.directory.mkdir(parents=True)
        self.link.symlink_to("relative-path")
        with self.assertRaises(Error):
            program_path(self.link, self.home)

    def test_no_registration_behind_binary_or_outside_path(self):
        for search in [str(self.old.directory), f"{self.old.directory}:{self.new.directory}"]:
            with self.subTest(search=search), patch.dict(os.environ, PATH=search), self.assertRaises(Error):
                self.new.add(self.name)
            self.assertFalse(self.entry.exists())
            self.assertIn("v1", self.binary.read_text())

    def test_missing_or_nonexecutable_target_never_reports_active(self):
        self.new.add(self.name)
        before = self.wrapper.read_bytes()
        self.binary.chmod(0o600)
        self.assertEqual(list(self.new.list()), [(self.name, False)])
        with self.assertRaises(Error):
            self.new.repair(self.name)
        self.binary.unlink()
        self.assertEqual(list(self.new.list()), [(self.name, False)])
        self.assertEqual(before, self.wrapper.read_bytes())

    def test_migration_of_intact_launcher(self):
        self.old.add(self.name)
        self.old.remove(self.name, migrate_to=self.new)
        self.assertEqual(list(self.old.list()), [])
        self.assertIn("v1", self.binary.read_text())
        self.install("v2")
        self.assertIn("v2", self.link.read_text())
        self.assertEqual(list(self.new.list()), [(self.name, True)])

    def test_migration_keeps_external_update_and_saves_old_version(self):
        self.old.add(self.name)
        self.install("v2")
        self.old.remove(self.name, migrate_to=self.new)
        self.assertIn("v2", self.link.read_text())
        saved, = self.old.directory.glob(".yapt-saved-*")
        self.assertIn("v1", saved.read_text())

    def test_alias_migration_preserves_version_symlink(self):
        self.old.add("alias", str(self.binary))
        self.old.remove("alias", migrate_to=self.new)
        self.install("v2")
        self.assertIn("v2", self.new.files("alias")[1].read_text())
        self.assertEqual(list(self.new.list()), [("alias", True)])

    def test_failed_migration_keeps_legacy_launcher(self):
        self.old.add(self.name)
        with patch.dict(os.environ, PATH=str(self.old.directory)), self.assertRaises(Error):
            self.old.remove(self.name, migrate_to=self.new)
        self.assertEqual(list(self.old.list()), [(self.name, True)])
        self.assertFalse(self.entry.exists())

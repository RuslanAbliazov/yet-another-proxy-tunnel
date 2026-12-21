"""Registration and migration without changing the user's real PATH or apps."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from yapt import Error, nested_path, registries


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
        self.assertIn("v2", Path(shutil.which(self.name, path=search)).read_text())
        self.new.remove(self.name)
        self.assertEqual(shutil.which(self.name), str(self.binary))
        self.assertIn("v2", self.binary.read_text())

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

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import profiles


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        override = patch("profiles.DIRECTORY", self.base)
        override.start()
        self.addCleanup(override.stop)

    def record(self, name, slot):
        folder = self.base / name
        folder.mkdir()
        (folder / "session.uid").write_text("1001")
        (folder / "slot").write_text(str(slot))

    def test_names_and_missing_profiles_fail_closed(self):
        for name in ("", "default", ".", "../work", "/etc", "-x", "a@b", "a b", "work\n", "a" * 17, "1a"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                profiles.validate(name)
        with self.assertRaisesRegex(ValueError, "Unknown"):
            profiles.select(["yapt", "--profile", "absent", "run", "--", "true"])
        self.record("broken", 0)
        with self.assertRaisesRegex(ValueError, "Invalid slot"):
            profiles.load("broken")

    def test_selector_is_exact_and_app_arguments_untouched(self):
        self.record("work", 2)
        for entry, command in [([], ["run", "--", "test"]), (["_enter"], ["/usr/bin", "/bin/test"])]:
            argv = ["yapt", *entry, "--profile", "work", *command, "--profile", "value"]
            self.assertEqual(profiles.select(argv).name, "work")
            self.assertEqual(argv, ["yapt", *entry, *command, "--profile", "value"])
        args = ["yapt", "run", "--", "tool", "--profile", "work"]
        self.assertFalse(profiles.select(args).name)

    def test_slot_allocation_and_home(self):
        self.record("one", 1)
        self.record("three", 3)
        self.assertEqual(profiles.allocate(), 2)
        self.assertNotEqual(profiles.load("one").home(self.base), profiles.load("three").home(self.base))
        self.assertEqual(profiles.Profile().home(self.base), self.base / ".local/share/yapt/home")
        with patch("profiles.MAX_SLOT", 3):
            self.record("two", 2)
            with self.assertRaisesRegex(ValueError, "No free"):
                profiles.allocate()

    def test_never_adopt_unrelated_account(self):
        account = Mock(pw_uid=123, pw_shell="/usr/sbin/nologin")
        with patch("profiles.pwd.getpwnam", return_value=account), self.assertRaises(ValueError):
            profiles.ensure_account(profiles.Profile("work", 1), Mock())

    def test_all_slots_have_distinct_system_resources(self):
        # Isolate the import-time configuration from the rest of the suite.
        result = subprocess.run([sys.executable, "-B", "-c", """
import importlib, profiles, network
seen = set()
for i in range(profiles.MAX_SLOT + 1):
    profiles.current = profiles.Profile('test' + str(i), i) if i else profiles.Profile()
    importlib.reload(network)
    for key in ('LINK','PEER','NS','MAC_HOST','MAC_PEER','HOST4','APP4','HOST6','APP6',
                'TABLE','PRIORITY','RULESET','PORT','MARK','RUNTIME','CONFIG'):
        value = (key, getattr(network, key))
        assert value not in seen, value
        seen.add(value)
"""], cwd=Path(__file__).resolve().parents[1] / "src", capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

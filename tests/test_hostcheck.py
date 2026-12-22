import contextlib
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch

import hostcheck


class HostCheckTests(unittest.TestCase):
    def test_no_machine_name_or_custom_suffix_and_no_kernel_cutoff(self):
        system = Mock(sysname="Linux", release="6.8.0-123-custom-host", machine="x86_64", nodename="test-user")
        with patch("hostcheck.os.uname", return_value=system), patch("hostcheck.os.geteuid", return_value=1000), \
                patch("hostcheck.executable", return_value=True), patch("hostcheck.os.access", return_value=True), \
                patch("hostcheck.os.path.exists", return_value=True), patch("hostcheck.systemd_ready", return_value=True), \
                patch("hostcheck.seccomp_available") as library, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(hostcheck.main(["--shared", "--json"]), 0)
            library.assert_not_called()
            report = json.loads(output.getvalue())
            self.assertEqual(report["kernel"], "6.8.0")
            self.assertNotIn("test-user", output.getvalue())
            self.assertNotIn("custom-host", output.getvalue())
            self.assertIn("actual FUSE mounts", report["untested"])

    def test_mode_specific_checks(self):
        with patch("hostcheck.systemd_ready", return_value=False), patch("hostcheck.seccomp_available", return_value=False):
            for shared in (True, False):
                result = hostcheck.report(shared)
                self.assertFalse(result["prerequisites_ok"])
                names = {row["name"] for row in result["checks"]}
                self.assertEqual("/dev/fuse" in names, shared)
                self.assertEqual("seccomp" in names, not shared)

    def test_systemd_is_queried_locally_and_errors_are_not_echoed(self):
        for err in (FileNotFoundError(), subprocess.TimeoutExpired("systemctl", 5)):
            with patch("hostcheck.subprocess.run", side_effect=err) as run:
                self.assertFalse(hostcheck.systemd_ready())
                self.assertEqual(run.call_args.args[0][:3], ["/usr/bin/systemctl", "--system", "show"])
                self.assertEqual(set(run.call_args.kwargs["env"]), {"LANG", "PATH"})

    def test_help_and_invalid_options_stay_offline(self):
        script = Path(__file__).resolve().parents[1] / "check.sh"
        for args, code in [(["--help"], 0), (["--shared"], 2), (["--host", "--unexpected"], 2)]:
            result = subprocess.run([str(script), *args], capture_output=True, timeout=5)
            self.assertEqual(result.returncode, code)
            self.assertIn(b"--host", result.stdout + result.stderr)

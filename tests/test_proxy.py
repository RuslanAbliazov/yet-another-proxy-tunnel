"""Isolated checks for settings inheritance and proxy switch failure points."""
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import network
import yapt
from network import Endpoint, Error, Settings


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.old = Endpoint("127.0.0.1", 1080)
        self.new = Endpoint("127.0.0.1", 1081)
        self.dns = Endpoint("192.0.2.77", 8443)
        self.previous = Settings(self.old, None, self.dns, "test.invalid", "/etc/yapt/dns-ca.pem")

    def args(self, *flags):
        with patch("yapt.root_install") as install, patch("yapt.admin_lock"):
            yapt.main(["install", "--proxy", str(self.new), "--units", "units", "--engine", "engine", *flags])
            return install.call_args.args[0]

    def test_address_change_preserves_tcp_only_and_resolver(self):
        args = self.args()
        self.assertIsNone(args.shared)
        self.assertEqual(yapt.configured_settings(args, self.previous),
                         Settings(self.new, None, self.dns, "test.invalid", "/etc/yapt/dns-ca.pem"))
        self.assertEqual(yapt.configured_settings(args, None), Settings(self.new, self.new))

    def test_explicit_reset_and_pinned_relay(self):
        fixed = Endpoint("192.0.2.2", 9000)
        old = Settings(self.old, fixed)
        self.assertEqual(yapt.configured_settings(self.args(), old).udp, fixed)
        self.assertEqual(yapt.configured_settings(self.args("--udp"), old).udp, self.new)
        self.assertIsNone(yapt.configured_settings(self.args("--tcp-only"), old).udp)
        self.assertIs(self.args("--per-launch").shared, False)
        self.assertIs(self.args("--shared").shared, True)
        self.assertIsNone(yapt.configured_settings(self.args("--dns-name", "new.invalid"), self.previous).dns_ca)

    def test_single_nft_batch_changes_only_relay_egress(self):
        for udp in (None, self.new):
            settings = Settings(self.new, udp)
            rules = network.relay_transaction(settings, 777).splitlines()
            self.assertEqual(rules[0], "flush chain inet yapt_guard relay_output")
            self.assertTrue(all(line.startswith("add rule inet yapt_guard relay_output ") for line in rules[1:]))
            self.assertTrue(rules[-1].endswith("meta skuid 777 counter drop"))
            self.assertEqual(any("udp dport" in line for line in rules), bool(udp))
            for rule in network.relay_rules(settings, 777):
                self.assertIn(rule, network.render_firewall(settings, 777))

    def fake_host(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        (self.root / "owned").touch()
        self.path = self.root / "settings.json"
        self.path.write_text(json.dumps(self.previous.encode()))
        stack.enter_context(patch.multiple(yapt, CONFIG=self.root, RUNTIME=self.root))
        stack.enter_context(patch("yapt.pwd.getpwnam")).return_value.pw_uid = 777
        self.probe = stack.enter_context(patch("yapt.probe"))
        self.command = stack.enter_context(patch("yapt.command"))
        self.command.return_value.returncode = 0

    def changes(self):
        return [c.args[1:] for c in self.command.call_args_list
                if c.args[0] == yapt.SYSTEMCTL and c.args[1] in ("stop", "start")]

    def test_failed_probe_leaves_active_relay_and_saved_config_untouched(self):
        self.fake_host()
        self.probe.side_effect = Error("offline")
        with self.assertRaisesRegex(Error, "offline"):
            yapt.switch_proxy(self.previous, self.new)
        self.assertEqual(self.changes(), [])
        self.assertEqual(json.loads(self.path.read_text()), self.previous.encode())

    def test_preflight_errors_occur_before_stopping_old_relay(self):
        for token in ("check", "--check"):
            self.fake_host()
            def reject(*args, **kwargs):
                if token in args:
                    raise Error("rejected")
                return self.command.return_value
            self.command.side_effect = reject
            with self.subTest(token=token), self.assertRaisesRegex(Error, "rejected"):
                yapt.switch_proxy(self.previous, self.new)
            self.assertEqual(self.changes(), [])
            self.assertEqual(json.loads(self.path.read_text()), self.previous.encode())

    def test_same_endpoint_is_a_noop(self):
        self.fake_host()
        yapt.switch_proxy(self.previous, self.old)
        self.assertEqual(self.changes(), [])

    def test_start_failure_stops_retries_without_old_exit_fallback(self):
        self.fake_host()
        def reject(*args, **kwargs):
            if "start" in args:
                raise Error("failed start")
            return self.command.return_value
        self.command.side_effect = reject
        with self.assertRaisesRegex(Error, "Relay stopped"):
            yapt.switch_proxy(self.previous, self.new)
        self.assertEqual(self.changes(), [("stop", yapt.RELAY), ("start", yapt.RELAY), ("stop", yapt.RELAY)])
        self.assertEqual(json.loads(self.path.read_text()), self.previous.with_proxy(self.new).encode())

    def test_admin_dispatch_is_limited_to_installed_script_and_numeric_endpoint(self):
        with patch("yapt.os.geteuid", return_value=1000), patch("yapt.os.execv", side_effect=SystemExit) as run:
            with self.assertRaises(Error):
                yapt.main(["proxy", "set", "invalid"])
            run.assert_not_called()
            with self.assertRaises(SystemExit):
                yapt.main(["proxy", "set", str(self.new)])
            run.assert_called_once_with("/usr/bin/sudo", ["sudo", "--", "/usr/bin/python3", "-I",
                                                         str(yapt.MAIN), "proxy", "set", str(self.new)])

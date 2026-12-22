import json
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import Mock, patch

import network
import yapt


class PreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.settings = network.Settings(network.Endpoint("127.0.0.1", 1000), None)

    def test_invalid_config_is_not_used_or_echoed(self):
        with patch("network.CONFIG", self.path):
            for obj in ([], {}, None, "secret", {"dns_name": []},
                        {**self.settings.encode(), "proxy": {"password": "secret"}},
                        {**self.settings.encode(), "udp": False},
                        {**self.settings.encode(), "dns_ca": "/wrong/path"}):
                (self.path / "settings.json").write_text(json.dumps(obj))
                with self.assertRaisesRegex(network.Error, "settings.json") as error:
                    network.Settings.load()
                self.assertNotIn("secret", str(error.exception))

    def test_reject_malformed_ports(self):
        for port in ("_10", "1_020", "3 ", "+10", "１２"):
            with self.assertRaises(network.Error):
                network.Endpoint.parse(f"127.0.0.1:{port}")

    def test_invalid_proxy_input_is_not_echoed(self):
        with self.assertRaises(network.Error) as error:
            network.Endpoint.parse("socks5://person:example-secret@127.0.0.1:1080")
        self.assertNotIn("example-secret", str(error.exception))
        self.assertIsNone(error.exception.__cause__)

    def test_new_dns_name_must_be_loadable_before_install(self):
        for name in ("", "two names", "bad\x1bname", "resolver\n", None, 1):
            with self.subTest(name=name), self.assertRaisesRegex(network.Error, "DNS server TLS name"):
                network.Settings(self.settings.proxy, None, dns_name=name)

    def test_exact_engine_bytes_are_checked_and_cleaned_up_on_error(self):
        def fail(exe, action, flag, config, **kwargs):
            self.assertEqual(Path(exe).read_bytes(), b"candidate")
            self.assertEqual(json.loads(Path(config).read_bytes()), network.render_engine(self.settings))
            raise network.Error("rejected")
        with patch("yapt.LIB", self.path), patch("yapt.command", side_effect=fail):
            with self.assertRaisesRegex(network.Error, "rejected"):
                yapt.check_engine(self.settings, b"candidate", None)
        self.assertEqual(list(self.path.iterdir()), [])

    def test_invalid_certificate_does_not_reach_engine(self):
        with patch("yapt.LIB", self.path), patch("yapt.command") as command, self.assertRaises(ssl.SSLError):
            yapt.check_engine(self.settings, None, b"not a certificate")
        command.assert_not_called()

    def test_incomplete_unit_rejected_before_replacing_any_files(self):
        (self.path / yapt.NETWORK).write_bytes(b"[Service]\n")
        with self.assertRaisesRegex(network.Error, "Incomplete"):
            yapt.read_resources(Mock(units=self.path))

    def test_recover_cannot_start_disabled_network_or_replace_active_relay(self):
        with patch("yapt.RUNTIME", self.path), patch("yapt.command") as command, \
                patch("yapt.relay_active", return_value=True), patch("yapt.probe") as probe:
            with self.assertRaisesRegex(network.Error, "tunnel is inactive"):
                yapt.switch_proxy(self.settings, self.settings.proxy, recover=True)
            command.assert_not_called()
            (self.path / "owned").touch()
            with self.assertRaisesRegex(network.Error, "already active"):
                yapt.switch_proxy(self.settings, self.settings.proxy, recover=True)
            probe.assert_not_called()

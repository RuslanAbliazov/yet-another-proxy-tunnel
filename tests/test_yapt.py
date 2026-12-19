import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from network import Endpoint, Error, Settings, probe, render_engine, render_firewall
from yapt import Registry, codex_arguments


class FakeSocket:
    def __init__(self, response):
        self.response = response
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def sendall(self, value):
        self.sent.append(value)

    def recv(self, count):
        # Real sockets can fragment a write arbitrarily.
        answer, self.response = self.response[:1], self.response[1:]
        return answer


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.proxy = Endpoint.parse("192.0.2.10:10808")

    def test_numeric_endpoint_validation(self):
        self.assertEqual(str(Endpoint.parse("[::1]:1000")), "[::1]:1000")
        for value in ("localhost:1000", "127.0.0.1:0", "0.0.0.0:80", "ff02::1:443", "127.0.0.1:1;drop"):
            with self.subTest(value=value), self.assertRaises(Error):
                Endpoint.parse(value)

    def test_only_one_outbound_and_dns_uses_it(self):
        engine = render_engine(Settings(self.proxy, self.proxy))
        self.assertEqual([out["type"] for out in engine["outbounds"]], ["socks"])
        self.assertEqual(engine["dns"]["servers"][0]["detour"], engine["route"]["final"])
        self.assertEqual(engine["route"]["rules"], [{"port": 53, "action": "hijack-dns"}])
        self.assertEqual(len(engine["inbounds"]), 2)

    def test_tcp_only_has_no_udp_relay_except_local_dns(self):
        settings = Settings(self.proxy, None)
        self.assertEqual(render_engine(settings)["outbounds"][0]["network"], "tcp")
        rules = render_firewall(settings, 700)
        self.assertNotIn("ip daddr 192.0.2.10 udp dport", rules)
        self.assertIn("udp dport 53 tproxy", rules)
        self.assertIn('iifname "yapt-host" counter drop', rules)

    def test_udp_guard_uses_the_configured_endpoint(self):
        relay = Endpoint.parse("192.0.2.11:10811")
        rules = render_firewall(Settings(self.proxy, relay), 700)
        self.assertIn("meta skuid 700 ip daddr 192.0.2.10 tcp dport 10808 accept", rules)
        self.assertIn("meta skuid 700 ip daddr 192.0.2.11 udp dport 10811 accept", rules)
        self.assertIn("meta skuid 700 counter drop", rules)
        self.assertIn("tproxy ip6 to [fd59:4150:5400:1::1]:41719", rules)

    def test_udp_associate_accepts_wildcard_as_proxy_address(self):
        socket = FakeSocket(b"\x05\x00\x05\x00\x00\x01" + b"\0" * 4 + b"\x2a\x38")
        with patch("network.socket.create_connection", return_value=socket):
            probe(Settings(self.proxy, self.proxy))
        self.assertEqual([item[1] for item in socket.sent], [1, 3])

    def test_udp_associate_fails_closed_for_changed_relay(self):
        socket = FakeSocket(b"\x05\x00\x05\x00\x00\x01" + b"\0" * 4 + b"\x2a\x39")
        with patch("network.socket.create_connection", return_value=socket), self.assertRaisesRegex(Error, "10809"):
            probe(Settings(self.proxy, self.proxy))

    def test_http_listener_is_not_accepted(self):
        with patch("network.socket.create_connection", return_value=FakeSocket(b"HT")), self.assertRaisesRegex(Error, "did not accept unauthenticated SOCKS5"):
            probe(Settings(self.proxy, None))


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.registry = Registry(self.bin)
        env = patch.dict(os.environ, {"PATH": f"{self.bin}:/usr/bin"})
        env.start()
        self.addCleanup(env.stop)

    def make_program(self, path, body="#!/bin/sh\nexit 9\n"):
        path.write_text(body)
        path.chmod(0o755)
        return path

    def test_existing_program_is_restored_and_add_is_idempotent(self):
        original = self.make_program(self.bin / "sample-client")
        content = original.read_bytes()
        inode = original.stat().st_ino
        self.registry.add("sample-client")
        self.registry.add("sample-client")
        self.assertEqual(list(self.registry.list()), [("sample-client", True)])
        self.assertIn("/usr/local/libexec/yapt-enter", original.read_text())
        self.registry.remove("sample-client")
        self.registry.remove("sample-client")
        self.assertEqual(original.read_bytes(), content)
        self.assertEqual(original.stat().st_ino, inode)
        self.assertEqual(list(self.registry.list()), [])

    def test_custom_path_and_collision(self):
        binary = self.make_program(self.root / "sample-client")
        self.registry.add("sample-client", str(binary))
        backup = self.bin / ".yapt-original-sample-client"
        self.assertTrue(backup.is_symlink())
        self.registry.remove("sample-client")
        self.assertFalse(backup.is_symlink())
        self.assertTrue(binary.exists())
        self.make_program(self.bin / "sample-client")
        with self.assertRaisesRegex(Error, "already in use"):
            self.registry.add("sample-client", str(binary))

    def test_repair_keeps_replaced_file(self):
        local = self.make_program(self.bin / "sample-client")
        self.registry.add("sample-client")
        self.make_program(local, "#!/bin/sh\nexit 42\n")
        self.assertEqual(list(self.registry.list()), [("sample-client", False)])
        self.registry.repair("sample-client")
        self.assertEqual(list(self.registry.list()), [("sample-client", True)])
        kept, = self.bin.glob(".yapt-replaced-sample-client-*")
        self.assertTrue(kept.read_text().endswith("42\n"))

    def test_relative_symlink_is_restored(self):
        original = self.make_program(self.bin / "actual")
        alias = self.bin / "sample-client"
        alias.symlink_to(original.name)
        self.registry.add("sample-client")
        self.assertEqual((self.bin / ".yapt-original-sample-client").readlink(), Path(original.name))
        self.registry.remove("sample-client")
        self.assertEqual(alias.readlink(), Path(original.name))

    def test_remove_keeps_externally_replaced_executable(self):
        local = self.make_program(self.bin / "sample-client")
        self.registry.add("sample-client")
        self.make_program(local, "#!/bin/sh\nexit 42\n")

        self.registry.remove("sample-client")

        self.assertTrue(local.read_text().endswith("42\n"))
        saved, = self.bin.glob(".yapt-saved-sample-client-*")
        self.assertTrue(saved.read_text().endswith("9\n"))
        self.assertEqual(list(self.registry.list()), [])
        self.registry.add("sample-client")

    def test_remove_restores_original_if_launcher_disappeared(self):
        local = self.make_program(self.bin / "sample-client")
        self.registry.add("sample-client")
        local.unlink()

        self.registry.remove("sample-client")

        self.assertTrue(local.read_text().endswith("9\n"))
        self.assertEqual(list(self.registry.list()), [])

    def test_path_shadow_is_rejected(self):
        first = self.root / "shadow"
        first.mkdir()
        self.make_program(first / "sample-client")
        with patch.dict(os.environ, {"PATH": f"{first}:{self.bin}:/usr/bin"}):
            with self.assertRaisesRegex(Error, "PATH"):
                self.registry.add("sample-client")
        self.assertFalse((self.bin / "sample-client").exists())


class CodexArgumentsTests(unittest.TestCase):
    def test_supported_launch_adds_flag_and_preserves_all_arguments(self):
        for executable in ("/bin/codex", "/home/user/.local/bin/.yapt-original-codex"):
            with self.subTest(executable=executable), patch("yapt.subprocess.run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, b"  --no-daemon  Use the embedded server\n")
                arguments = ["resume", "--last", "example with spaces"]
                self.assertEqual(codex_arguments(executable, arguments, {}),
                                 ["--no-daemon", *arguments])
                self.assertEqual(run.call_args.args[0], [executable, "--help"])

    def test_older_codex_keeps_its_arguments(self):
        with patch("yapt.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, b"Usage: codex\n")
            self.assertEqual(codex_arguments("/bin/codex", [], {}), [])

    def test_explicit_modes_and_other_programs_skip_detection(self):
        with patch("yapt.subprocess.run") as run:
            for executable, arguments in (
                ("/bin/codex", ["resume", "--no-daemon"]),
                ("/bin/codex", ["--remote=wss://example.com"]),
                ("/bin/codex", ["--remote", "ws://127.0.0.1:9000"]),
                ("/bin/codex", ["agents"]),
                ("/bin/codex", ["--help"]),
                ("/usr/bin/curl", ["https://example.com"]),
            ):
                self.assertEqual(codex_arguments(executable, arguments, {}), arguments)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()

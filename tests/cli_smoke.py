"""Optional real CLI compatibility check on a disposable CI machine only."""
import json
import os
from pathlib import Path
import re
import select
import subprocess
import time


def login_screen(name, work):
    # script supplies a controlling terminal like a regular interactive shell.
    # No credentials, prompts or model requests are sent by this test.
    command = ["script", "-qefc", f"stty rows 36 cols 110 && exec {name}", "/dev/null"]
    with subprocess.Popen(command, cwd=work, env={**os.environ, "TERM": "xterm-256color"},
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as cli:
        try:
            deadline = time.monotonic() + 45
            screen = b""
            while time.monotonic() < deadline and cli.poll() is None:
                if not select.select([cli.stdout], [], [], 0.5)[0]:
                    continue
                chunk = os.read(cli.stdout.fileno(), 65536)
                if not chunk:
                    break
                screen += chunk
                if b"\033[6n" in chunk:
                    cli.stdin.write(b"\033[1;1R")
                    cli.stdin.flush()
                text = re.sub(rb"\033\[[0-?]*[ -/]*[@-~]|\s+", b"", screen)
                if b"SigninwithChatGPT" in text or b"SigninwithDeviceCode" in text:
                    cli.stdin.write(b"\003")
                    cli.stdin.flush()
                    print("Interactive CLI reached sign-in without arguments")
                    return
            raise AssertionError(f"Interactive launch failed: {screen[-1000:]!r}")
        finally:
            try:
                cli.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                cli.terminate()
                cli.communicate(timeout=8)


def check_cli(run, work):
    binary = Path(os.environ["YAPT_TEST_CLI"]).resolve(strict=True)
    name = "yapt-test-cli"
    run("yapt", "add", name, str(binary))
    try:
        def daemon(action):
            result = run(name, "app-server", "daemon", action, cwd=work, capture_output=True)
            return json.loads(result.stdout)

        login_screen(name, work)
        # Onboarding can run embedded before the first sign-in. Exercise
        # daemon lifetime independently of that version-specific decision.
        first = daemon("start")
        assert first["status"] in ("started", "alreadyRunning"), first
        version = daemon("version")
        assert version.get("appServerVersion"), version
        login_screen(name, work)
        second = daemon("start")
        assert second["status"] == "alreadyRunning" and second["socketPath"] == version["socketPath"], second
        assert daemon("stop")["status"] == "stopped"
        restarted = daemon("start")
        assert restarted["status"] == "started" and restarted["pid"] > 1, restarted
        assert daemon("stop")["status"] == "stopped"
        print(f"Codex CLI {version['appServerVersion']} passed: start, query, reuse, restart and stop")
    finally:
        run("yapt", "remove", name)

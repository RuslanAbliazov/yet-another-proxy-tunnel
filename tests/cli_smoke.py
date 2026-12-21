"""Optional real CLI compatibility check on a disposable CI machine only."""
import json
import os
from pathlib import Path


def check_cli(run, work):
    binary = Path(os.environ["YAPT_TEST_CLI"]).resolve(strict=True)
    name = "yapt-test-cli"
    run("yapt", "add", name, str(binary))
    try:
        def daemon(action):
            result = run(name, "app-server", "daemon", action, cwd=work, capture_output=True)
            return json.loads(result.stdout)

        first = daemon("start")
        assert first["status"] == "started" and first["pid"] > 1, first
        version = daemon("version")
        assert version["appServerVersion"] == first["appServerVersion"], version
        second = daemon("start")
        assert second["status"] == "alreadyRunning" and second["socketPath"] == first["socketPath"], second
        assert daemon("stop")["status"] == "stopped"
        print(f"Codex CLI {version['appServerVersion']} passed: daemon start, query, reuse and stop")
    finally:
        run("yapt", "remove", name)

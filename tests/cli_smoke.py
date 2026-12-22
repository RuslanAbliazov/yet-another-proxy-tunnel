"""Optional real CLI with a synthetic Responses endpoint inside the SOCKS fixture."""
from http.client import parse_headers
import json
import os
from pathlib import Path
import re
import secrets
import select
import subprocess
import time

MODEL_PORT = 43912
PROMPT = "yapt-offline-routing-check"


def response_stream(marker):
    text = {"type": "output_text", "text": marker, "annotations": []}
    message = {"id": "msg_yapt", "type": "message", "role": "assistant",
               "status": "completed", "content": [text]}
    response = {"id": "resp_yapt", "object": "response", "status": "in_progress", "output": []}
    item = {"item_id": message["id"], "output_index": 0, "content_index": 0}
    events = [
        ("response.created", {"response": response}),
        ("response.output_item.added", {"output_index": 0,
                                       "item": dict(message, status="in_progress", content=[])}),
        ("response.content_part.added", {**item, "part": dict(text, text="")}),
        ("response.output_text.delta", {**item, "delta": marker}),
        ("response.output_text.done", {**item, "text": marker}),
        ("response.content_part.done", {**item, "part": text}),
        ("response.output_item.done", {"output_index": 0, "item": message}),
        ("response.completed", {"response": dict(response, status="completed", output=[message])}),
    ]
    for index, (kind, fields) in enumerate(events):
        data = json.dumps({"type": kind, "sequence_number": index, **fields})
        yield f"event: {kind}\ndata: {data}\n\n".encode()


def serve_model(sock, events):
    with sock.makefile("rb") as stream:
        request = stream.readline(4096)
        if not request.startswith(b"POST /v1/responses "):
            sock.sendall(b"HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            return
        headers = parse_headers(stream)
        size = int(headers.get("Content-Length", 0))
        if not 0 < size <= 4 * 1024 * 1024:
            raise ValueError("Unexpected request size")
        data = json.loads(stream.read(size))
        if not data.get("stream") or PROMPT not in json.dumps(data.get("input")):
            raise ValueError("Missing test prompt or streaming flag")
        # Never log the request body. Generate a fresh reply after receiving
        # the prompt so a cached answer cannot satisfy the assertion.
        marker = "yapt-response-" + secrets.token_hex(12)
        events.append(("model-response", marker))
        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
        for chunk in response_stream(marker):
            sock.sendall(chunk)


def check_model(run, name, work, events, address):
    answer = work / "last-answer.txt"
    before = len(events)
    result = run(name, "exec", "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only",
                 "-c", 'model_provider="fixture"', "-c", 'model_providers.fixture.name="Fixture"',
                 "-c", f'model_providers.fixture.base_url="http://{address}:{MODEL_PORT}/v1"',
                 "-c", 'model_providers.fixture.wire_api="responses"',
                 "-c", "model_providers.fixture.request_max_retries=0",
                 "-c", "model_providers.fixture.stream_max_retries=0",
                 "--output-last-message", str(answer), PROMPT, cwd=work, capture_output=True, check=False)
    if result.returncode:
        raise AssertionError(f"Offline CLI request failed ({result.returncode}): {result.stderr[-1800:]}")
    replies = [value for kind, value, *_ in events[before:] if kind == "model-response"]
    assert replies and answer.read_text().strip() == replies[-1], "Missing response from the SOCKS fixture"
    print("Codex exec received a fresh streaming response through SOCKS5 without an account.")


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


def check_cli(run, work, events, address):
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
        check_model(run, name, work, events, address)
        assert daemon("version")["socketPath"] == version["socketPath"]
        assert daemon("stop")["status"] == "stopped"
        restarted = daemon("start")
        assert restarted["status"] == "started" and restarted["pid"] > 1, restarted
        assert daemon("stop")["status"] == "stopped"
        print(f"Codex CLI {version['appServerVersion']} passed: start, query, reuse, restart and stop")
    finally:
        run("yapt", "remove", name)

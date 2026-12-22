"""Short-lived IPv4 loopback access to a development server in a running session."""
import asyncio
import contextlib
import os
from pathlib import Path
import select
import signal
import socket
import stat
import sys
import threading

LOCAL = "127.0.0.1"
MAX_CLIENTS = 8
READY = b"YAPT-READY\n"


def worker(port, network):
    """Run on the isolated side. Only pipes cross the boundary."""
    if (os.geteuid() == 0 or not 1024 <= port <= 65535
            or os.stat("/proc/self/ns/net").st_ino != network
            or not all(stat.S_ISFIFO(os.fstat(i).st_mode) for i in (0, 1))):
        return 1
    with socket.create_connection((LOCAL, port), timeout=3) as connection:
        connection.settimeout(60)

        def upload():
            with contextlib.suppress(OSError):
                while data := os.read(0, 65536):
                    connection.sendall(data)
                connection.shutdown(socket.SHUT_WR)

        os.write(1, READY)
        threading.Thread(target=upload, daemon=True).start()
        while data := connection.recv(65536):
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
    return 0


def identity():
    from network import Error, NS
    import session
    try:
        owner = int(session.OWNER.read_text())
        control = session.CONTROL.stat()
        net = (Path("/run/netns") / NS).stat().st_ino
    except (OSError, ValueError) as exc:
        raise Error("Start the development server in a running shared session first.") from exc
    if (owner != os.getuid() or owner == 0 or control.st_uid != 0 or not stat.S_ISSOCK(control.st_mode)
            or net == os.stat("/proc/self/ns/net").st_ino):
        raise Error("The selected shared session is unavailable.")
    return net, control.st_dev, control.st_ino, control.st_ctime_ns


def arguments(port, network):
    from profiles import current
    return ["/usr/local/bin/yapt", *current.options, "run", "--", "/usr/bin/python3", "-I",
            "/usr/local/lib/yapt/preview.py", str(port), str(network)]


async def copy_stream(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    finally:
        if writer.can_write_eof() and not writer.is_closing():
            writer.write_eof()


def manager_pid():
    from network import command, Error
    import session
    value = command("/usr/bin/systemctl", "show", "--property=MainPID", "--value", session.UNIT,
                    capture=True, timeout=5).stdout.strip()
    if not value.isdecimal() or int(value) < 2:
        raise Error("No active shared session. Start the development server first.")
    return int(value)


def exited(handle):
    return bool(select.select([handle], [], [], 0)[0])


async def serve_client(reader, writer, port, expected, handle):
    from network import Error
    process = upload = None
    try:
        if exited(handle) or identity() != expected:
            return
        process = await asyncio.create_subprocess_exec(
            *arguments(port, expected[0]), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        response = await asyncio.wait_for(process.stdout.readexactly(len(READY)), timeout=12)
        if response != READY or exited(handle) or identity() != expected:
            return
        upload = asyncio.create_task(copy_stream(reader, process.stdin))
        await copy_stream(process.stdout, writer)
    except (Error, OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        print("Preview connection closed. Check the port and selected session.", file=sys.stderr)
    finally:
        writer.close()
        if upload is not None:
            upload.cancel()
            await asyncio.gather(upload, return_exceptions=True)
        if process is not None:
            process.stdin.close()
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()
            try:
                await asyncio.wait_for(process.communicate(), timeout=4)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()


async def serve(port, listen, seconds):
    from network import Error
    if not (1024 <= port <= 65535 and (listen == 0 or 1024 <= listen <= 65535)):
        raise Error("Use ports 1024–65535. Omit --listen to allocate a free port.")
    if not 1 <= seconds <= 3600:
        raise Error("Preview lifetime must be 1–3600 seconds.")
    expected = identity()
    # A control socket on disk can outlive its owner after systemd sends
    # SIGTERM. Pin the live service, even if it restarts under the same name.
    pid = manager_pid()
    handle = os.pidfd_open(pid)
    try:
        if exited(handle) or manager_pid() != pid or identity() != expected:
            raise Error("Session changed during preview setup.")
        await listen_until_exit(port, listen, seconds, expected, handle)
    finally:
        os.close(handle)


async def listen_until_exit(port, listen, seconds, expected, handle):
    from network import Error
    tasks = set()

    def accept(reader, writer):
        if stop.is_set() or len(tasks) >= MAX_CLIENTS or exited(handle):
            writer.close()
            return
        task = asyncio.create_task(serve_client(reader, writer, port, expected, handle))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    async with await asyncio.start_server(accept, LOCAL, listen, family=socket.AF_INET,
                                          backlog=MAX_CLIENTS) as server:
        actual = server.sockets[0].getsockname()[1]
        print(f"Other local users can access this port for up to {seconds} s. Press Ctrl+C to close.",
              file=sys.stderr, flush=True)
        print(f"{LOCAL}:{actual}", flush=True)
        loop.add_reader(handle, stop.set)
        try:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), seconds)
            if exited(handle):
                raise Error("Shared session stopped. Preview closed.")
        finally:
            stop.set()
            loop.remove_reader(handle)
            server.close()
            active = list(tasks)
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)


if __name__ == "__main__":
    try:
        sys.exit(worker(int(sys.argv[1]), int(sys.argv[2])))
    except (IndexError, ValueError, OSError):
        sys.exit(1)

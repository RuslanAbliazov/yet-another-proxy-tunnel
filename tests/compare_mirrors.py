"""Paired benchmark for CI. Mount only synthetic data on a disposable Linux runner."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

from session import BINDFS, SYSTEM_OPTIONS, WORK_OPTIONS

WORKER = Path(__file__).with_name("benchmark.py").resolve()


@contextmanager
def mirror(root, name, options):
    source, view = root / name, root / (name + "-view")
    source.mkdir()
    view.mkdir()
    helper = shutil.which("fusermount3") or shutil.which("fusermount")
    if not helper:
        raise RuntimeError("Missing FUSE helper")
    process = subprocess.Popen([BINDFS, "-f", "--no-allow-other", "-o", options, str(source), str(view)])
    try:
        deadline = time.monotonic() + 8
        while not os.path.ismount(view):
            if process.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("Cannot mount temporary benchmark directory")
            time.sleep(0.02)
        yield source, view
    finally:
        if os.path.ismount(view):
            subprocess.run([helper, "-u", str(view)], check=False, timeout=5)
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=8)


def visibility(source, view):
    data = source / "sample"
    check = view / data.name
    data.write_text("old")
    assert check.stat().st_size == 3
    new = source / "replace"
    new.write_text("replacement")
    new.replace(data)
    size_ok = check.stat().st_size == 11
    data.unlink()
    gone = not check.exists()
    return {"replacement": size_ok, "deletion": gone}


def main():
    with tempfile.TemporaryDirectory() as temp, ExitStack() as mounts:
        configs = {"previous": SYSTEM_OPTIONS, "workspace": WORK_OPTIONS}
        mirrors = {k: mounts.enter_context(mirror(Path(temp), k, opts)) for k, opts in configs.items()}
        snapshots = {key: visibility(*dirs) for key, dirs in mirrors.items()}
        assert all(snapshots["workspace"].values()), snapshots
        rows = {key: [] for key in configs}
        for i in range(6):
            for key in reversed(mirrors) if i % 2 else mirrors:
                output = subprocess.check_output([sys.executable, "-I", "-B", str(WORKER), "--worker",
                                                  "--files", "128"], cwd=mirrors[key][1], timeout=25)
                if i:  # Exclude first round on both filesystems.
                    rows[key].append(json.loads(output))
        medians = {k: {m: round(statistics.median(r[m] for r in samples), 3)
                       for m in samples[0]} for k, samples in rows.items()}
        print("YAPT_MIRRORS", json.dumps({"files": 128, "runs": 5, "visible": snapshots, "ms": medians}))


if __name__ == "__main__":
    main()

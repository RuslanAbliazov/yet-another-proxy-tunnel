"""Measure repeated launches and small-file work as an ordinary user."""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import tempfile
import time


def file_workload(count):
    # Only the parent process creates the working directory. Each worker gets
    # a new one and operates on synthetic files only.
    paths = [Path(f"item-{i}") for i in range(count)]
    data = b"x" * 4096
    started = time.perf_counter_ns()
    for path in paths:
        with path.open("xb") as stream:
            stream.write(data)
    created = time.perf_counter_ns()
    for path in paths:
        if path.stat().st_size != len(data) or path.read_bytes() != data:
            raise RuntimeError("Small file read failed")
    read = time.perf_counter_ns()
    temporary = Path("new")
    for path in paths:
        with temporary.open("xb") as stream:
            stream.write(b"saved")
        temporary.replace(path)
    replaced = time.perf_counter_ns()
    if any(path.read_bytes() != b"saved" for path in paths):
        raise RuntimeError("Replacement verification failed")
    return {"create_ms": (created - started) / 1e6, "stat_read_ms": (read - created) / 1e6,
            "replace_ms": (replaced - read) / 1e6}


def measure(runs=5, files=128):
    if not 1 <= runs <= 50 or not 1 <= files <= 4096:
        raise ValueError("Use 1–50 runs and 1–4096 files")
    prefixes = {"native": [], "isolated": ["/usr/local/bin/yapt", "run", "--"]}
    samples = {mode: [] for mode in prefixes}
    with tempfile.TemporaryDirectory(dir=Path.home(), prefix=".yapt-bench-") as directory:
        root = Path(directory)
        script = root / "benchmark.py"
        script.write_bytes(Path(__file__).read_bytes())

        def run(mode, cwd, *args):
            return subprocess.run([*prefixes[mode], *args], check=True, timeout=60,
                                  cwd=cwd, text=True, stdout=subprocess.PIPE).stdout

        for mode in prefixes:
            run(mode, root, "/usr/bin/true")  # Exclude cold starts.
        for index in range(runs):
            for mode in reversed(prefixes) if index % 2 else prefixes:
                work = root / f"{mode}-{index}"
                work.mkdir()
                start = time.perf_counter_ns()
                run(mode, work, "/usr/bin/true")
                launch = (time.perf_counter_ns() - start) / 1e6
                values = json.loads(run(mode, work, "/usr/bin/python3", "-I", "-B",
                                        str(script), "--worker", "--files", str(files)))
                samples[mode].append(dict(values, launch_ms=launch))
    metrics = {mode: {key: round(statistics.median(row[key] for row in rows), 3)
                      for key in rows[0]} for mode, rows in samples.items()}
    return {"kernel": os.uname().release, "runs": runs, "files": files, **metrics}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--files", type=int, default=128)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.worker:
        with tempfile.TemporaryDirectory(dir=".") as tmp:
            cwd = Path.cwd()
            try:
                os.chdir(tmp)
                result = file_workload(options.files)
            finally:
                os.chdir(cwd)
    else:
        result = measure(options.runs, options.files)
    print(json.dumps(result, sort_keys=True))

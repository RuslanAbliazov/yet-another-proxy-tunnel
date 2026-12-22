"""Offline installation prerequisites. Never read the application's configuration."""
import argparse
import ctypes
import json
import os
import re
import subprocess
import sys


TOOLS = {
    "/usr/bin/sudo": "sudo", "/usr/sbin/visudo": "sudo", "/usr/bin/systemctl": "systemd",
    "/usr/sbin/ip": "iproute2", "/usr/bin/ss": "iproute2", "/usr/sbin/nft": "nftables",
    "/usr/bin/unshare": "util-linux", "/usr/bin/flock": "util-linux",
    "/usr/bin/mount": "mount", "/usr/sbin/useradd": "passwd",
}
UNTESTED = ["administrator permissions", "kernel TProxy and veth", "policy routing", "proxy connectivity"]


def systemd_ready():
    try:
        result = subprocess.run(
            ["/usr/bin/systemctl", "--system", "show", "--property=Version", "--value"],
            timeout=5, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and bool(result.stdout.strip())


def seccomp_available():
    try:
        ctypes.CDLL("libseccomp.so.2")
    except OSError:
        return False
    return True


def executable(path):
    return os.path.isfile(path) and os.access(path, os.X_OK)


def report(shared):
    # Export fixed check names and sanitized version numbers only.
    system = os.uname()
    release = re.match(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", system.release)
    arch = system.machine if system.machine in ("x86_64", "aarch64") else "other"
    checks = []

    def check(name, ok, advice):
        checks.append({"name": name, "ok": bool(ok), "hint": "" if ok else advice})

    check("platform", system.sysname == "Linux" and arch != "other", "Use x86-64 or ARM64 Linux.")
    check("python", sys.version_info >= (3, 10), "Use Python 3.10+ at /usr/bin/python3.")
    check("regular user", os.geteuid() != 0, "Run as the installation user without sudo.")
    for tool, package in TOOLS.items():
        check(tool, executable(tool), "Check the Ubuntu package " + package + ".")
    check("systemd manager", systemd_ready(), "Start systemd. On WSL2 check /etc/wsl.conf and restart WSL.")
    for name in ("net", "pid", "mnt", "ipc") if shared else ("net", "pid", "mnt"):
        check(name + " namespace", os.path.exists("/proc/self/ns/" + name), "Check /proc and kernel namespaces.")
    if shared:
        check("bindfs", executable("/usr/bin/bindfs"), "Install bindfs.")
        check("FUSE helper", any(executable("/usr/bin/" + name) for name in ("fusermount3", "fusermount")),
              "Install a compatible FUSE mount helper.")
        check("/dev/fuse", os.access("/dev/fuse", os.R_OK | os.W_OK), "Check FUSE support and device access.")
    else:
        check("seccomp", seccomp_available(), "Install libseccomp2.")
    return {"mode": "shared" if shared else "per-launch", "kernel": release[0] if release else "unknown",
            "arch": arch, "python": "%d.%d" % sys.version_info[:2], "checks": checks,
            "prerequisites_ok": all(item["ok"] for item in checks),
            "untested": UNTESTED + (["actual FUSE mounts"] if shared else ["socket policy enforcement"])}


def main(argv):
    parser = argparse.ArgumentParser(prog="./check.sh --host", description=__doc__)
    parser.add_argument("--shared", action="store_true", help="Check requirements for persistent sessions.")
    parser.add_argument("--json", action="store_true", help="Print a machine-readable local report.")
    args = parser.parse_args(argv)
    result = report(args.shared)
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print("Local prerequisites for {mode} | Linux {kernel} | {arch} | Python {python}".format(**result))
        for item in result["checks"]:
            print(("[ok] " if item["ok"] else "[missing] ") + item["name"] +
                  (" — " + item["hint"] if item["hint"] else ""))
        print("Still untested — " + ", ".join(result["untested"]) + ".")
    return int(not result["prerequisites_ok"])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

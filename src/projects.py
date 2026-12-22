"""Explicit, per-user profile choices. Never source configuration from a checkout."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import stat

from network import Error
import profiles


def add_commands(commands):
    command = commands.add_parser("project", help="Choose an existing profile by project directory")
    actions = command.add_subparsers(dest="operation", required=True)
    actions.add_parser("bind", help="Remember a profile for the current directory").add_argument("profile")
    actions.add_parser("unbind", help="Forget an exact directory").add_argument("directory", nargs="?")
    actions.add_parser("list", help="List saved directories")
    actions.add_parser("show", help="Explain which directory selects the profile")
    actions.add_parser("run", help="Launch with the closest saved profile").add_argument(
        "command", nargs=argparse.REMAINDER)


def load(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Error("Expected a private user-owned projects.json file.")
    try:
        rows = json.loads(path.read_text())
        if not isinstance(rows, dict):
            raise ValueError
        for key, value in rows.items():
            if (not Path(key).is_absolute() or str(Path(key)) != key or key == "/" or ".." in Path(key).parts
                    or not isinstance(value, dict) or set(value) != {"profile", "dev", "ino", "created"}
                    or not isinstance(value["profile"], str)
                    or any(type(value[k]) is not int for k in ("dev", "ino", "created"))):
                raise ValueError
            profiles.validate(value["profile"])
        return rows
    except ValueError as exc:
        raise Error("Invalid projects.json. No project profile selected.") from exc


def stamp(name):
    profile = profiles.load(name)
    # Slot metadata is created once. A proxy switch updates settings.json only.
    return (profile.config / "slot").stat().st_ctime_ns


def select(rows, directory):
    directory = directory.resolve(strict=True)
    for candidate in (directory, *directory.parents):
        row = rows.get(str(candidate))
        if row is None:
            continue
        info = candidate.stat()
        if (info.st_dev, info.st_ino) != (row["dev"], row["ino"]) or stamp(row["profile"]) != row["created"]:
            raise Error("Directory or profile changed. Inspect the project and bind it again.")
        return candidate, row["profile"]
    raise Error("No project profile here. Run yapt project bind NAME in the project directory.")


def manage(args, home, main, atomic_write):
    path = home / ".local/share/yapt/projects.json"
    if args.operation in ("bind", "unbind"):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = os.open(path.with_name(".projects.lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            rows = load(path)
            if args.operation == "bind":
                directory = Path.cwd().resolve(strict=True)
                if directory == Path("/"):
                    raise Error("Select a project directory below the filesystem root.")
                info = directory.stat()
                rows[str(directory)] = {"profile": args.profile, "dev": info.st_dev, "ino": info.st_ino,
                                        "created": stamp(args.profile)}
            else:
                directory = Path(args.directory).resolve() if args.directory else Path.cwd().resolve()
                if rows.pop(str(directory), None) is None:
                    raise Error("No binding at this exact directory. Inspect yapt project list.")
            atomic_write(path, json.dumps(rows, sort_keys=True, indent=2) + "\n", 0o600)
        finally:
            os.close(lock)
        print(f"{args.operation} complete for {str(directory)!r}")
        return
    rows = load(path)
    if args.operation == "list":
        for directory, row in sorted(rows.items()):
            print(f"{row['profile']}\t{directory!r}")
        return
    directory, profile = select(rows, Path.cwd())
    if args.operation == "show":
        print(f"{profile}\t{str(directory)!r}")
        return
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        raise Error("Specify a command after yapt project run --")
    os.execv("/usr/bin/python3", ["/usr/bin/python3", "-I", str(main), "--profile", profile, "run", "--", *command])

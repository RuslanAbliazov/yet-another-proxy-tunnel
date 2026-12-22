"""Explicit, system-managed named tunnels. Never select a profile from the environment."""
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import pwd
import re
import sys
import tempfile

ROOT = Path("/etc/yapt")
DIRECTORY = ROOT / "profiles"
MAX_SLOT = 63
NAME = re.compile(r"[a-z][a-z0-9]{0,15}\Z")


def validate(name):
    if not NAME.fullmatch(name) or name == "default":
        raise ValueError("Profile names must be 1-16 lowercase letters/digits, start with a letter and exclude default.")
    return name


@dataclass(frozen=True)
class Profile:
    name: str = ""
    slot: int = 0

    @property
    def config(self):
        return DIRECTORY / self.name if self.name else ROOT

    @property
    def namespace(self):
        return f"yapt-{self.name}" if self.name else "yapt"

    @property
    def account(self):
        return f"yapt-p-{self.name}" if self.name else "yapt-relay"

    @property
    def options(self):
        return ["--profile", self.name] if self.name else []

    def unit(self, component):
        instance = "@" + self.name if self.name else ""
        return f"yapt-{component}{instance}.service"

    def home(self, host):
        root = host / ".local/share/yapt"
        return root / "profiles" / self.name / "home" if self.name else root / "home"


def load(name):
    path = DIRECTORY / validate(name)
    if not path.is_dir() or path.is_symlink():
        raise ValueError(f"Unknown profile {name}. See yapt profile list.")
    slot = int((path / "slot").read_text())
    if not 1 <= slot <= MAX_SLOT:
        raise ValueError(f"Invalid slot in profile {name}.")
    if int((path / "session.uid").read_text()) <= 0:
        raise ValueError(f"Invalid installation user in profile {name}.")
    return Profile(name, slot)


def configured():
    return [load(path.name) for path in sorted(DIRECTORY.glob("*")) if not path.name.startswith(".")]


def select(argv):
    # The privileged wrapper always supplies _enter itself. Only remove
    # options from the prefix, leaving all application arguments unchanged.
    index = 2 if argv[1:2] == ["_enter"] else 1
    if argv[index:index + 1] != ["--profile"]:
        return Profile()
    if len(argv) <= index + 1:
        raise ValueError("Supply a profile name after --profile.")
    profile = load(argv[index + 1])
    del argv[index:index + 2]
    return profile


current = Profile()


def initialize(argv):
    global current
    try:
        current = select(argv)
    except (OSError, ValueError) as exc:
        sys.exit(f"yapt: {exc}")


def add_commands(commands):
    actions = commands.add_parser("profile", help="Use --profile NAME before run, proxy, doctor, status, stats, preview or session").add_subparsers(
        dest="operation", required=True)
    actions.add_parser("list")
    for action in ("start", "stop", "remove"):
        actions.add_parser(action).add_argument("name")
    create = actions.add_parser("create")
    create.add_argument("name")
    create.add_argument("--proxy", required=True)
    udp = create.add_mutually_exclusive_group()
    udp.add_argument("--tcp-only", action="store_true")
    udp.add_argument("--udp-relay")


def allocate():
    taken = {profile.slot for profile in configured()}
    for slot in range(1, MAX_SLOT + 1):
        if slot not in taken:
            return slot
    raise ValueError("No free profile slots.")


def ensure_account(profile, command):
    # The allowlist in nftables matches a UID. Never reuse an unrelated
    # account, and don't delete system users on profile removal.
    records = DIRECTORY / ".accounts"
    records.mkdir(exist_ok=True, mode=0o700)
    receipt = records / profile.name
    try:
        record = pwd.getpwnam(profile.account)
    except KeyError:
        command("/usr/sbin/useradd", "--system", "--user-group", "--no-create-home",
                "--shell", "/usr/sbin/nologin", profile.account)
        record = pwd.getpwnam(profile.account)
        receipt.write_text(str(record.pw_uid))
    if (record.pw_uid == 0 or not receipt.is_file() or receipt.read_text() != str(record.pw_uid)
            or record.pw_shell != "/usr/sbin/nologin"):
        raise ValueError(f"Refusing to reuse unrelated relay account {profile.account}.")


def create(args, uid):
    from network import Endpoint, Error, Settings, command, probe
    import session

    name = validate(args.name)
    DIRECTORY.mkdir(mode=0o755, exist_ok=True)
    if os.path.lexists(DIRECTORY / name):
        raise Error(f"Profile {name} already exists.")
    session.check_dependencies()
    profile = Profile(name, allocate())
    settings = Settings.load()
    proxy = Endpoint.parse(args.proxy)
    udp = None if args.tcp_only else Endpoint.parse(args.udp_relay) if args.udp_relay else proxy
    candidate = replace(settings, proxy=proxy, udp=udp,
                        dns_ca=str(profile.config / "dns-ca.pem") if settings.dns_ca else None)
    probe(candidate)
    with tempfile.TemporaryDirectory(dir=DIRECTORY, prefix=".staging-") as directory:
        staging = Path(directory)
        for filename in ("resolv.conf", "nsswitch.conf"):
            (staging / filename).write_bytes((ROOT / filename).read_bytes())
        if settings.dns_ca:
            (staging / "dns-ca.pem").write_bytes(Path(settings.dns_ca).read_bytes())
        (staging / "settings.json").write_text(json.dumps(candidate.encode(), indent=2) + "\n")
        (staging / "slot").write_text(f"{profile.slot}\n")
        (staging / "session.uid").write_text(f"{uid}\n")
        ensure_account(profile, command)
        for path in staging.iterdir():
            path.chmod(0o644)
        staging.chmod(0o755)
        staging.rename(profile.config)
    print(f"Created {name}. Start it with yapt profile start {name}.")


def manage(args, uid):
    from network import Error, command
    if args.operation == "create":
        create(args, uid)
        return
    profile = load(args.name)
    if int((profile.config / "session.uid").read_text()) != uid:
        raise Error("Only the profile owner can manage it.")
    network, relay = profile.unit("network"), profile.unit("relay")
    if args.operation == "start":
        command("/usr/bin/systemctl", "is-active", "--quiet", "yapt-network.service")
        ensure_account(profile, command)
        command("/usr/bin/systemctl", "start", relay)
    elif args.operation == "stop":
        command("/usr/bin/systemctl", "stop", profile.unit("session"), relay, network)
    elif args.operation == "remove":
        for unit in (network, relay, profile.unit("session")):
            state = command("/usr/bin/systemctl", "is-active", unit, check=False, capture=True).stdout.strip()
            if state != "inactive":
                raise Error(f"Run yapt profile stop {profile.name} first.")
        if (Path("/run") / profile.namespace / "owned").exists():
            raise Error("Profile still owns network resources. Inspect the network service.")
        files = list(profile.config.iterdir())
        allowed = {"resolv.conf", "nsswitch.conf", "settings.json", "slot", "session.uid", "dns-ca.pem"}
        if any(path.name not in allowed or not path.is_file() or path.is_symlink() for path in files):
            raise Error("Unexpected files in profile directory. Configuration retained.")
        for path in files:
            path.unlink()
        profile.config.rmdir()
        print("Removed system configuration. The private home and relay account remain.")

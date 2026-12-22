"""Network policy and the SOCKS5 control-plane probe."""
from dataclasses import dataclass, replace
import ipaddress
import json
from pathlib import Path
import socket
import struct
import subprocess

from profiles import current


class Error(RuntimeError):
    pass


ROOT_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
SLOT = current.slot
NS = current.namespace
LINK, PEER = (f"yapt-h{SLOT}", f"yapt-a{SLOT}") if SLOT else ("yapt-host", "yapt-app")
MAC_HOST, MAC_PEER = f"02:59:41:50:{84 + SLOT:02x}:01", f"02:59:41:50:{84 + SLOT:02x}:02"
HOST4, APP4 = (f"10.245.237.{4 * SLOT + n}" for n in (1, 2))
HOST6, APP6 = (f"fd59:4150:5400:1::{4 * SLOT + n:x}" for n in (1, 2))
STUB = "198.18.0.53"
TABLE, PRIORITY = str(24873 + SLOT), str(12487 + SLOT)
MARK, PORT = hex(0x59415054 + SLOT), 41719 + SLOT
RULESET = f"yapt_guard_{SLOT}" if SLOT else "yapt_guard"
CONFIG = current.config
RUNTIME = Path("/run") / NS
ENGINE = Path("/usr/local/lib/yapt/sing-box")


def command(*args, check=True, capture=False, input=None, timeout=30):
    result = subprocess.run(
        args, check=False, text=True, capture_output=capture, input=input,
        env={"PATH": ROOT_PATH, "LANG": "C.UTF-8"}, timeout=timeout,
    )
    if check and result.returncode:
        detail = (result.stderr or "").strip()
        raise Error(f"Command failed: {' '.join(args)}" + (f"\n{detail}" if detail else ""))
    return result


@dataclass(frozen=True)
class Endpoint:
    address: str
    port: int

    @classmethod
    def parse(cls, value):
        if not isinstance(value, str):
            raise Error("Expected an IP address and port as text.")
        address, separator, port = value.rpartition(":")
        if address.startswith("[") and address.endswith("]"):
            address = address[1:-1]
        try:
            ip = ipaddress.ip_address(address)
            if not port.isascii() or not port.isdecimal():
                raise ValueError
            number = int(port)
            if not separator or not 1 <= number <= 65535 or ip.is_unspecified or ip.is_multicast or getattr(ip, "scope_id", None):
                raise ValueError
        except ValueError:
            # A pasted proxy URL may contain credentials. Do not echo it.
            raise Error("Expected a numeric IP and port, such as 127.0.0.1:1080. Omit the scheme and credentials.") from None
        return cls(str(ip), number)

    def __str__(self):
        return f"[{self.address}]:{self.port}" if ":" in self.address else f"{self.address}:{self.port}"

    def rule(self, proto):
        family = "ip6" if ":" in self.address else "ip"
        return f"{family} daddr {self.address} {proto} dport {self.port}"


@dataclass(frozen=True)
class Settings:
    proxy: Endpoint
    udp: Endpoint | None
    dns: Endpoint = Endpoint("1.1.1.1", 443)
    dns_name: str = "cloudflare-dns.com"
    dns_ca: str | None = None

    def __post_init__(self):
        name = self.dns_name
        if not isinstance(name, str) or not name or not name.isprintable() or any(c.isspace() for c in name):
            raise Error("Specify the DNS server TLS name without whitespace or control characters.")

    def with_proxy(self, proxy):
        # A relay on the SOCKS address follows it. A distinct pinned relay
        # must still pass the new server's UDP ASSOCIATE check.
        return replace(self, proxy=proxy, udp=proxy if self.udp == self.proxy else self.udp)

    @classmethod
    def load(cls):
        path = CONFIG / "settings.json"
        try:
            data = json.loads(path.read_text())
            name, ca = data["dns_name"], data.get("dns_ca")
            if ca is not None and ca != str(CONFIG / "dns-ca.pem"):
                raise ValueError("Invalid DNS certificate path")
            return cls(
                Endpoint.parse(data["proxy"]),
                Endpoint.parse(data["udp"]) if data.get("udp") is not None else None,
                Endpoint.parse(data["dns"]), name, ca,
            )
        except (ValueError, KeyError, TypeError, Error) as exc:
            raise Error(f"Invalid proxy or DNS configuration in {path}. Check this file before continuing.") from exc

    def encode(self):
        return {
            "proxy": str(self.proxy), "udp": str(self.udp) if self.udp else None,
            "dns": str(self.dns), "dns_name": self.dns_name, "dns_ca": self.dns_ca,
        }


def render_engine(settings):
    tls = {"enabled": True, "server_name": settings.dns_name}
    if settings.dns_ca:
        tls["certificate_path"] = settings.dns_ca
    return {
        "log": {"level": "warn"},
        "dns": {
            "servers": [{
                "type": "https", "tag": "dns-via-socks", "server": settings.dns.address,
                "server_port": settings.dns.port, "tls": tls, "detour": "proxy",
            }],
            "final": "dns-via-socks",
        },
        "inbounds": [
            {"type": "tproxy", "tag": f"ingress{index}", "listen": address, "listen_port": PORT}
            for index, address in [(4, HOST4), (6, HOST6)]
        ],
        "outbounds": [{
            "type": "socks", "tag": "proxy", "server": settings.proxy.address,
            "server_port": settings.proxy.port, "version": "5",
            **({} if settings.udp else {"network": "tcp"}),
        }],
        "route": {
            "rules": [{"port": 53, "action": "hijack-dns"}],
            "final": "proxy",
        },
    }


def relay_rules(settings, uid):
    yield f'meta skuid {uid} oifname "{LINK}" ip daddr {APP4} accept'
    yield f'meta skuid {uid} oifname "{LINK}" ip6 daddr {APP6} accept'
    yield f'meta skuid {uid} {settings.proxy.rule("tcp")} accept'
    if settings.udp:
        yield f'meta skuid {uid} {settings.udp.rule("udp")} accept'
    yield f"meta skuid {uid} counter drop"


def relay_transaction(settings, uid):
    # Send the complete chain as one nft batch, including the final drop.
    # The veth, interception, input and forwarding guards never change.
    chain = f"inet {RULESET} relay_output"
    return f"flush chain {chain}\n" + "".join(
        f"add rule {chain} {rule}\n" for rule in relay_rules(settings, uid))


def render_firewall(settings, uid):
    def intercept(family, peer, host):
        prefix = f'iifname "{LINK}" {family} saddr {peer}'
        target = f"{host}:{PORT}" if family == "ip" else f"[{host}]:{PORT}"
        suffix = f"tproxy {family} to {target} meta mark set {MARK} accept"
        selectors = ("meta l4proto { tcp, udp }",) if settings.udp else ("meta l4proto tcp", "udp dport 53")
        return "\n".join(f"        {prefix} {selector} {suffix}" for selector in selectors)

    output = "\n".join(f"        {rule}" for rule in relay_rules(settings, uid))
    return f"""table inet {RULESET} {{
    chain intercept {{
        type filter hook prerouting priority mangle; policy accept;
{intercept("ip", APP4, HOST4)}
{intercept("ip6", APP6, HOST6)}
        iifname "{LINK}" counter drop
    }}
    chain protect_host {{
        type filter hook input priority filter; policy accept;
        iifname "{LINK}" meta mark {MARK} counter accept
        iifname "{LINK}" counter drop
        ip daddr {HOST4} meta l4proto {{ tcp, udp }} th dport {PORT} drop
        ip6 daddr {HOST6} meta l4proto {{ tcp, udp }} th dport {PORT} drop
    }}
    chain no_forward {{
        type filter hook forward priority -10; policy accept;
        iifname "{LINK}" counter drop
        oifname "{LINK}" counter drop
    }}
    chain relay_output {{
        type filter hook output priority -10; policy accept;
{output}
    }}
}}
"""


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise Error("SOCKS5 closed the connection before sending a complete reply.")
        data.extend(part)
    return bytes(data)


def probe(settings, verify_udp=True):
    try:
        with socket.create_connection((settings.proxy.address, settings.proxy.port), timeout=3) as sock:
            sock.sendall(b"\x05\x01\x00")
            if read_exact(sock, 2) != b"\x05\x00":
                raise Error("The listener did not accept unauthenticated SOCKS5.")
            if not settings.udp or not verify_udp:
                return
            sock.sendall(b"\x05\x03\x00\x01" + b"\x00" * 6)
            version, status, reserved, family = read_exact(sock, 4)
            if (version, status, reserved) != (5, 0, 0):
                raise Error(f"SOCKS5 rejected UDP ASSOCIATE with status {status}.")
            if family in (1, 4):
                address = ipaddress.ip_address(read_exact(sock, 4 if family == 1 else 16))
            else:
                raise Error("SOCKS5 returned a UDP relay without a numeric IP address.")
            port = struct.unpack("!H", read_exact(sock, 2))[0]
            relay = Endpoint(settings.proxy.address if address.is_unspecified else str(address), port)
            if relay != settings.udp:
                raise Error(f"SOCKS5 returned UDP relay {relay}. The firewall allows {settings.udp}. Verify the address before setting it with --udp-relay.")
    except OSError as exc:
        raise Error(f"SOCKS5 {settings.proxy} is unavailable: {exc}") from exc


def delete_owned():
    """Disconnect the veth before removing the rules, even on a failed start."""
    marker = RUNTIME / "owned"
    if not marker.exists():
        return
    ip = "/usr/sbin/ip"
    # If the veth cannot be disconnected, retain its guard and the ownership marker.
    if command(ip, "link", "show", "dev", LINK, check=False, capture=True).returncode == 0:
        command(ip, "link", "delete", LINK)
    command(ip, "netns", "delete", NS, check=False, capture=True)
    for family in ("-4", "-6"):
        command(ip, family, "rule", "del", "pref", PRIORITY, "iif", LINK,
                "fwmark", f"{MARK}/0xffffffff", "lookup", TABLE, check=False, capture=True)
        prefix = "0.0.0.0/0" if family == "-4" else "::/0"
        command(ip, family, "route", "del", "local", prefix, "dev", "lo", "table", TABLE,
                check=False, capture=True)
    nft = "/usr/sbin/nft"
    if command(nft, "list", "table", "inet", RULESET, check=False, capture=True).returncode == 0:
        command(nft, "delete", "table", "inet", RULESET)
    marker.unlink()


def configure_network(settings, uid):
    ip, nft = "/usr/sbin/ip", "/usr/sbin/nft"
    delete_owned()
    links = json.loads(command(ip, "-j", "link", "show", capture=True).stdout)
    if {LINK, PEER} & {item["ifname"] for item in links} or Path(f"/run/netns/{NS}").exists():
        raise Error("The yapt interface or network namespace names are already in use.")
    tables = json.loads(command(nft, "-j", "list", "tables", capture=True).stdout)
    if any(entry.get("table", {}).get("name") == RULESET for entry in tables["nftables"]):
        raise Error(f"The {RULESET} firewall table is already in use.")
    for family, address, bits in (("-4", HOST4, 30), ("-6", HOST6, 126)):
        rules = json.loads(command(ip, family, "-j", "rule", "show", capture=True).stdout)
        if any(str(rule.get("priority")) == PRIORITY for rule in rules):
            raise Error(f"Routing priority {PRIORITY} is already in use.")
        routes = json.loads(command(ip, family, "-j", "route", "show", "table", "all", capture=True).stdout)
        block = ipaddress.ip_network(f"{address}/{bits}", strict=False)
        for route in routes:
            if str(route.get("table")) == TABLE:
                raise Error(f"Routing table {TABLE} is already in use.")
            destination = route.get("dst", "default")
            if destination not in ("default", "0.0.0.0/0", "::/0"):
                if block.overlaps(ipaddress.ip_network(destination, strict=False)):
                    raise Error(f"Subnet {block} overlaps route {destination}.")
    (RUNTIME / "owned").touch(exist_ok=False)
    try:
        command(ip, "netns", "add", NS)
        command(ip, "link", "add", LINK, "address", MAC_HOST, "type", "veth", "peer",
                "name", PEER, "address", MAC_PEER)
        command(ip, "link", "set", PEER, "netns", NS)
        # Keep the host from routing packets from this interface if an external
        # firewall reload removes the interception table.
        for family in ("ipv4", "ipv6"):
            Path(f"/proc/sys/net/{family}/conf/{LINK}/forwarding").write_text("0\n")
        rules = render_firewall(settings, uid)
        command(nft, "--check", "-f", "-", input=rules, capture=True)
        command(nft, "-f", "-", input=rules)
        for family, host, app, bits, prefix in (
            ("-4", HOST4, APP4, 30, "0.0.0.0/0"), ("-6", HOST6, APP6, 126, "::/0"),
        ):
            extra = ("nodad",) if family == "-6" else ()
            command(ip, family, "addr", "add", f"{host}/{bits}", "dev", LINK, *extra)
            command(ip, "-n", NS, family, "addr", "add", f"{app}/{bits}", "dev", PEER, *extra)
            command(ip, family, "route", "add", "local", prefix, "dev", "lo", "table", TABLE)
            command(ip, family, "rule", "add", "pref", PRIORITY, "iif", LINK,
                    "fwmark", f"{MARK}/0xffffffff", "lookup", TABLE)
        command(ip, "link", "set", LINK, "up")
        command(ip, "-n", NS, "link", "set", "lo", "up")
        command(ip, "-n", NS, "link", "set", PEER, "up")
        for family, host, app in (("-4", HOST4, APP4), ("-6", HOST6, APP6)):
            command(ip, family, "neigh", "replace", app, "lladdr", MAC_PEER, "nud", "permanent", "dev", LINK)
            command(ip, "-n", NS, family, "neigh", "replace", host, "lladdr", MAC_HOST, "nud", "permanent", "dev", PEER)
            command(ip, "-n", NS, family, "route", "add", "default", "via", host, "dev", PEER)
    except BaseException:
        delete_owned()
        raise

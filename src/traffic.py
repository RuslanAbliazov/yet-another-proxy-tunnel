"""Read interface counters without storing addresses or opening connections."""
from dataclasses import dataclass
import json
from pathlib import Path
import stat
import time

from network import Error, LINK, MAC_HOST, RUNTIME
from profiles import current

INTERFACE = Path("/sys/class/net") / LINK
MARKER = RUNTIME / "owned"


@dataclass(frozen=True)
class Sample:
    identity: tuple
    timestamp: float
    counters: dict


def identity():
    marker = MARKER.stat()
    address = (INTERFACE / "address").read_text().strip().lower()
    if not stat.S_ISREG(marker.st_mode) or address != MAC_HOST.lower():
        raise Error("Unexpected network interface. Check the selected tunnel.")
    return marker.st_dev, marker.st_ino, marker.st_ctime_ns, int((INTERFACE / "ifindex").read_text())


def sample():
    try:
        before = identity()
        values = {}
        # This end of the veth pair receives packets sent by applications.
        for label, direction in (("sent", "rx"), ("received", "tx")):
            for unit in ("bytes", "packets"):
                path = INTERFACE / "statistics" / f"{direction}_{unit}"
                value = int(path.read_text())
                if value < 0:
                    raise ValueError
                values[f"{label}_{unit}"] = value
        if before != identity():
            raise Error("Network changed while measuring traffic. Try again.")
    except (OSError, ValueError) as exc:
        raise Error("Traffic counters unavailable. Check that the selected network is active.") from exc
    return Sample(before, time.monotonic(), values)


def measure(seconds):
    if not 0 <= seconds <= 60:
        raise Error("Use an interval between 0 and 60 seconds.")
    first = sample()
    result = {"profile": current.name or "default", "total": first.counters}
    if seconds:
        time.sleep(seconds)
        last = sample()
        duration = last.timestamp - first.timestamp
        difference = {key: value - first.counters[key] for key, value in last.counters.items()}
        if last.identity != first.identity or duration <= 0 or min(difference.values()) < 0:
            raise Error("Network or counters changed while sampling. Try again.")
        rate = {key: round(difference[key + "_bytes"] / duration, 2) for key in ("sent", "received")}
        result.update(total=last.counters, seconds=round(duration, 3), interval=difference, bytes_per_second=rate)
    return result


def show(args):
    try:
        result = measure(args.seconds)
    except KeyboardInterrupt:
        return 130
    if args.json:
        print(json.dumps(result, sort_keys=True))
        return 0
    print(f"Profile {result['profile']} | interface totals since network creation")
    totals = result["total"]
    for key in ("sent", "received"):
        print(f"{key.capitalize():<10} {totals[key + '_bytes']:>12} bytes  {totals[key + '_packets']:>9} packets")
    if args.seconds:
        rate = result["bytes_per_second"]
        print(f"Over {result['seconds']} s | sent {rate['sent']} B/s | received {rate['received']} B/s")
    return 0

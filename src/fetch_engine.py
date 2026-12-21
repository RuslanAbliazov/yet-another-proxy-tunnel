"""Fetch the pinned upstream binary and verify its release-asset digest."""
import hashlib
import platform
from pathlib import Path
import shutil
import sys
import tarfile
import tempfile
from urllib.request import urlopen


VERSION = "1.14.9"
ASSETS = {
    "x86_64": ("amd64", "24cadd90f6907ea0c5786a7dd61a3bfc1aa6b6fd0c4455fcf8737b57f6018f33"),
    "aarch64": ("arm64", "4b5430e10694163a03abe0781213a4e1d9120394c21b65edcd6337d1b3a0d505"),
}


def fetch(target):
    arch, expected = ASSETS[platform.machine()]
    asset = f"sing-box-{VERSION}-linux-{arch}"
    url = f"https://github.com/SagerNet/sing-box/releases/download/v{VERSION}/{asset}.tar.gz"
    with tempfile.TemporaryFile() as archive:
        with urlopen(url, timeout=30) as response:
            shutil.copyfileobj(response, archive)
        archive.seek(0)
        digest = hashlib.sha256()
        for chunk in iter(lambda: archive.read(1024 * 1024), b""):
            digest.update(chunk)
        if digest.hexdigest() != expected:
            raise ValueError("The sing-box archive failed SHA-256 verification.")
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            info = tar.getmember(f"{asset}/sing-box")
            if not info.isfile():
                raise ValueError("The archive does not contain a regular sing-box executable.")
            with tar.extractfile(info) as binary, target.open("xb") as output:
                shutil.copyfileobj(binary, output)


if __name__ == "__main__":
    try:
        fetch(Path(sys.argv[1]))
    except (OSError, KeyError, ValueError, tarfile.TarError) as error:
        sys.exit(f"yapt: could not download sing-box: {error}")

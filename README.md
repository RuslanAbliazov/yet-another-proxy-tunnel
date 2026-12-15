# Yet Another Proxy Tunnel

[![Network tests](https://github.com/RuslanAbliazov/yet-another-proxy-tunnel/actions/workflows/test.yml/badge.svg?branch=main&event=push)](https://github.com/RuslanAbliazov/yet-another-proxy-tunnel/actions/workflows/test.yml)
[Русская версия](README.ru.md)

Send selected Linux commands through an existing SOCKS5 proxy, even if they have no proxy settings. `yapt` starts each command and its child processes in an isolated network. Its systemd services start at boot. If the relay or SOCKS5 listener goes down, the application has no direct route to the internet.

[Requirements](#requirements) · [Quick start](#quick-start) · [Add or remove an app](#add-or-remove-an-app) · [Change or disable the proxy](#change-or-disable-the-proxy) · [Limits and troubleshooting](#limits-and-troubleshooting)

## Requirements

- Linux or WSL2 on x86-64 or ARM64, with systemd, Python 3.12+, `sudo`, network namespaces, veth and nftables TProxy. Tested on Ubuntu 24.04. Works without a TUN device.
- A reachable SOCKS5 listener that accepts connections without authentication. Use a listener you trust, bound to localhost or restricted to your machine's private network. The examples use a local proxy on port `1080`.
- On WSL2, [enable systemd](https://learn.microsoft.com/en-us/windows/wsl/systemd). If the proxy runs on Windows in [WSL's NAT mode](https://learn.microsoft.com/en-us/windows/wsl/networking#default-networking-mode-nat), use the gateway from `ip -4 route show default` as the proxy IP, and allow connections from WSL to that port.

## Quick start

On Ubuntu, install the dependencies and clone the repository.

```bash
sudo apt install git curl python3 iproute2 nftables libseccomp2 ca-certificates
git clone https://github.com/RuslanAbliazov/yet-another-proxy-tunnel.git
cd yet-another-proxy-tunnel
```

Run the installer as your regular user. Replace `127.0.0.1:1080` with your SOCKS5 address. The installer uses `sudo` to configure the services and verifies the SHA-256 of the pinned [sing-box](https://github.com/SagerNet/sing-box/releases/tag/v1.14.9) release on first install.

```bash
./enable.sh --proxy 127.0.0.1:1080 --tcp-only
./check.sh
```

`--tcp-only` tunnels TCP and sends DNS over HTTPS through the proxy. To also tunnel UDP, omit `--tcp-only`. The proxy must support SOCKS5 UDP ASSOCIATE. If it returns a separate UDP relay, specify its trusted numeric address with `--udp-relay IP:PORT`. An IPv6 endpoint uses `[IP]:PORT`.

`./check.sh` runs `curl` inside the isolated network and shows the public IPv4. Pass an expected exit IP as its argument to compare. For UDP it checks relay negotiation.

## Add or remove an app

Try a one-off download without registering a command.

```bash
yapt run -- curl -fsS https://example.com/ -o /dev/null
```

To proxy ordinary `curl` invocations, put `export PATH="$HOME/.local/bin:$PATH"` in your shell startup file, such as `~/.bashrc`, and open a new terminal.

```bash
yapt add curl
hash -r
command -v curl
yapt list
curl -I https://example.com/
```

The path should be `~/.local/bin/curl` and the list should report `launcher active`. Run `yapt remove curl` and `hash -r` to restore ordinary launches. To register a specific binary under a new name, use `yapt add NAME /absolute/path/to/program`.

## Change or disable the proxy

The installation uses one SOCKS5 endpoint for all registered commands. To switch it, rerun the installer with the new address and your preferred UDP mode. Active connections are interrupted. Restart any isolated programs you already had open.

```bash
./enable.sh --proxy 127.0.0.1:1081 --tcp-only
./check.sh
```

Run `./disable.sh` to stop the services and turn off autostart. Registered commands refuse to launch while protection is off. `./disable.sh curl` additionally unregisters `curl` and restores its ordinary launch. To turn protection back on, rerun `./enable.sh` with your proxy address.

## Limits and troubleshooting

- Protection applies when you use a registered launcher or `yapt run`. An explicit path to the original binary, an already running program, and Windows applications use their own network paths.
- External TCP and enabled UDP go to SOCKS5. The firewall blocks other external traffic. DNS uses Cloudflare DoH by default. Your SOCKS5 server controls the public exit and any upstream routing or fallback.
- Apps that require host Unix sockets, D-Bus, desktop keyrings or WSL interop may be incompatible. The setup installs privileged system services for one Linux user and assumes the host and its firewall administration are trusted.
- For a stopped service, run `yapt doctor` or `sudo journalctl -u yapt-network -u yapt-relay -n 100 --no-pager`. After an external app update, check `yapt list` and use `yapt repair NAME` if the update replaced a launcher.

The [test workflow](.github/workflows/test.yml) runs unit and Linux acceptance tests for TCP, UDP, DNS and proxy failure. [Report an issue](https://github.com/RuslanAbliazov/yet-another-proxy-tunnel/issues).

[MIT License](LICENSE)

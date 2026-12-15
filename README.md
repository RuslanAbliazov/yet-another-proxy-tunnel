# Yet Another Proxy Tunnel

[![Network tests](https://github.com/RuslanAbliazov/yet-another-proxy-tunnel/actions/workflows/test.yml/badge.svg?branch=main&event=push)](https://github.com/RuslanAbliazov/yet-another-proxy-tunnel/actions/workflows/test.yml)
[Русская версия](README.ru.md)

Send selected Linux commands through an existing SOCKS5 proxy, even if they have no proxy settings. `yapt` starts each command and its child processes in an isolated network. Its systemd services start at boot. If the relay or SOCKS5 listener goes down, the application has no direct route to the internet.

[Requirements](#requirements) · [Quick start](#quick-start) · [Add or remove an app](#add-or-remove-an-app) · [Change or disable the proxy](#change-or-disable-the-proxy) · [Update](#update) · [Limits and troubleshooting](#limits-and-troubleshooting)

## Requirements

- Linux or WSL2 on x86-64 or ARM64, with systemd, Python 3.12+, `sudo`, and kernel support for network namespaces, veth and nftables TProxy. Tested on Ubuntu 24.04. Works without a TUN device.
- A trusted SOCKS5 listener with no authentication, reachable from Linux. Default mode also requires SOCKS5 UDP support. Keep the listener on localhost or restrict access to your private network.

<details>
<summary>Prepare Ubuntu or WSL2 and check your proxy</summary>

1. Use Ubuntu 24.04. On Windows, install it in WSL2 and open an Ubuntu terminal. Run `ps -p 1 -o comm=` to check for `systemd`. If WSL2 shows something else, use `sudoedit /etc/wsl.conf` to add or update this section.

   ```ini
   [boot]
   systemd=true
   ```

   Run `wsl --shutdown` in PowerShell, reopen Ubuntu and check again. [Install WSL](https://learn.microsoft.com/en-us/windows/wsl/install) · [Enable systemd](https://learn.microsoft.com/en-us/windows/wsl/systemd)
2. Install the packages in Ubuntu and check the Python version.

   ```bash
   sudo apt update
   sudo apt install git curl python3 iproute2 nftables libseccomp2 ca-certificates man-db
   python3 --version
   ```

3. Start your SOCKS5 server and note its IP and port. Use `127.0.0.1` if it runs inside the same Linux system. If it runs on Windows and [WSL uses NAT](https://learn.microsoft.com/en-us/windows/wsl/networking#default-networking-mode-nat), use the gateway shown by `ip -4 route show default`. Allow WSL to reach the Windows listener and enable UDP in the proxy if you use it.
4. Confirm a TCP request works through the listener. Replace the example address with yours. The installer will check UDP negotiation separately.

   ```bash
   curl -fsS --noproxy '' --proxy socks5h://127.0.0.1:1080 --max-time 10 https://api.ipify.org
   ```

</details>

## Quick start

Clone the repository and run the installer as your regular user. Replace the example address with your SOCKS5 endpoint.

```bash
git clone https://github.com/RuslanAbliazov/yet-another-proxy-tunnel.git
cd yet-another-proxy-tunnel
./enable.sh --proxy 127.0.0.1:1080
command -v yapt
./check.sh
```

`enable.sh` uses `sudo` to install `/usr/local/bin/yapt` and set up and start the systemd services. The command becomes available during installation. Cloning the repository only downloads the source files. On first install the script verifies the SHA-256 of its pinned [sing-box](https://github.com/SagerNet/sing-box/releases/tag/v1.14.9) download.

The default mode sends TCP, UDP and DNS through SOCKS5. For a proxy that supports only TCP, add `--tcp-only` to block other UDP traffic and keep DNS over HTTPS working. If SOCKS5 reports a different UDP relay, verify its address and specify `--udp-relay IP:PORT`. An IPv6 endpoint uses `[IP]:PORT`.

`./check.sh` runs `curl` inside the isolated network and shows the public IPv4. Pass an expected exit IP as its argument to compare. For UDP it checks relay negotiation.

Run `man yapt` for the installed [command reference](man/yapt.1).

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

All registrations and launchers stay in place when you switch proxies. New launches use the new address. The switch interrupts active connections, so restart any isolated programs you already had open.

```bash
./enable.sh --proxy 127.0.0.1:1081
yapt list
./check.sh
```

Run `./disable.sh` to stop the services and turn off autostart. Registered commands refuse to launch while protection is off. `./disable.sh curl` additionally unregisters `curl` and restores its ordinary launch. To turn protection back on, rerun `./enable.sh` with your proxy address.

## Update

In your existing checkout, download the source updates and apply them to the installed command and services.

```bash
git pull --ff-only
./enable.sh --update
yapt list
```

`--update` keeps your saved proxy, UDP and DNS settings, app registrations, autostart and installed sing-box. Running services restart. Restart any open isolated apps to reconnect. If protection was disabled, it stays disabled. Run `./check.sh` when protection is enabled.

## Limits and troubleshooting

- Protection applies when you use a registered launcher or `yapt run`. An explicit path to the original binary, an already running program, and Windows applications use their own network paths.
- External TCP and enabled UDP go to SOCKS5. The firewall blocks other external traffic. DNS uses Cloudflare DoH by default. Your SOCKS5 server controls the public exit and any upstream routing or fallback.
- Apps that require host Unix sockets, D-Bus, desktop keyrings or WSL interop may be incompatible. The setup installs privileged system services for one Linux user and assumes the host and its firewall administration are trusted.
- For a stopped service, run `yapt doctor` or `sudo journalctl -u yapt-network -u yapt-relay -n 100 --no-pager`. After an external app update, check `yapt list` and use `yapt repair NAME` if the update replaced a launcher.

The [test workflow](.github/workflows/test.yml) runs unit and Linux acceptance tests for TCP, UDP, DNS and proxy failure. [Report an issue](https://github.com/RuslanAbliazov/yet-another-proxy-tunnel/issues).

[MIT License](LICENSE)

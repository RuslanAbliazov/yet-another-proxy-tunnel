# Yet Another Proxy Tunnel

> **Experimental preview.** Use a disposable machine for installation tests. A separate Git checkout still shares the system installation. Save your work first. See [profiles](docs/profiles.md) for concurrent tunnels.

[![Network tests](https://github.com/RuslanAbliazov/yet-another-proxy-tunnel/actions/workflows/test.yml/badge.svg?branch=integration%2Fdaily-preview&event=push)](https://github.com/RuslanAbliazov/yet-another-proxy-tunnel/actions/workflows/test.yml)
[Русская версия](README.ru.md)

Send selected Linux commands through an existing SOCKS5 proxy, even if they have no proxy settings. `yapt` starts each command and its child processes in an isolated network. Its systemd services start at boot. If the relay or SOCKS5 listener goes down, the application has no direct route to the internet.

[Requirements](#requirements) · [Quick start](#quick-start) · [Background services](#background-services-and-unix-sockets) · [Commands and scripts](#commands-and-scripts) · [Add or remove an app](#add-or-remove-an-app) · [Change or disable the proxy](#change-or-disable-the-proxy) · [Update](#update) · [Limits and troubleshooting](#limits-and-troubleshooting)

## Requirements

From a checkout, run `./check.sh --host --shared` before installation. Omit `--shared` for per-launch checks. Add `--json` for a report containing fixed checks and version numbers. This mode needs no sudo and makes no internet request. It does not read proxy settings. Exit code 1 indicates a missing local prerequisite. Kernel capabilities requiring privileges, actual mounts and proxy connectivity still need testing. The regular `./check.sh` performs an external HTTPS request.

- Linux or WSL2 on x86-64 or ARM64, with systemd, Python 3.10+, `sudo`, and kernel support for network namespaces, veth and nftables TProxy. Tested on Ubuntu 22.04 and 24.04. Works without a TUN device.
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

3. Start your SOCKS5 server and note its IP and port. Use `127.0.0.1` if it runs inside the same Linux system. For a Windows proxy with WSL2 in NAT mode, use the address after `via` in the output of `ip -4 route show default`. If WSL cannot connect, check that the proxy listens on that Windows address and that Windows Firewall permits that port from WSL. Enable UDP on the proxy for the default mode. [Microsoft's WSL networking guide](https://learn.microsoft.com/en-us/windows/wsl/networking#connecting-via-remote-ip-addresses)
4. Confirm a TCP request works through the listener. Replace the example address with yours. The installer will check UDP negotiation separately.

   ```bash
   curl -fsS --noproxy '' --proxy socks5h://127.0.0.1:1080 --max-time 10 https://api.ipify.org
   ```

</details>

## Inspect the preview without installing

In an existing clone, check out a separate directory. This leaves the current branch and installed services alone.

```bash
git fetch origin refs/heads/integration/daily-preview
git worktree add --detach ../yapt-daily-preview FETCH_HEAD
cd ../yapt-daily-preview
./check.sh --host --shared
/usr/bin/python3 -I -B src/yapt.py --help
```

Return to the original checkout and use `git worktree remove ../yapt-daily-preview` to remove this copy. Test installation on a disposable VM. Installing from another directory on the same machine would replace the working system version.

## Quick start

Run the `.sh` scripts from the repository directory. `./enable.sh` uses `sudo` to install `/usr/local/bin/yapt` and its manual, then enables and starts the systemd services. After installation, run `yapt` from any directory to manage or launch apps.

Clone the repository and run the installer as your regular user. Replace the example address with your SOCKS5 endpoint.

```bash
git clone --branch integration/daily-preview --single-branch https://github.com/RuslanAbliazov/yet-another-proxy-tunnel.git yapt-daily-preview
cd yapt-daily-preview
./check.sh --host
./enable.sh --proxy 127.0.0.1:1080
command -v yapt
./check.sh
```

On first install the script verifies the SHA-256 of its pinned sing-box download. [sing-box release](https://github.com/SagerNet/sing-box/releases/tag/v1.14.9)

The default mode sends TCP, UDP and DNS through SOCKS5. For a proxy that supports only TCP, add `--tcp-only` to block other UDP traffic and keep DNS over HTTPS working. If SOCKS5 reports a different UDP relay, verify its address and specify `--udp-relay IP:PORT`. An IPv6 endpoint uses `[IP]:PORT`.

## Background services and Unix sockets

If a CLI starts a local server or reuses one across invocations, enable a shared environment once for the installation user. Use the actual proxy address and include any other proxy options you need.

```bash
sudo apt install bindfs fuse3
./enable.sh --proxy 127.0.0.1:1080 --shared
yapt doctor
```

Registered commands and `yapt run` then use the same environment. Arguments are passed unchanged. On the first launch, systemd starts `yapt-session.service`. A dedicated PID 1 reaps orphan processes. Detached servers can keep running after the foreground command exits. Run `sudo systemctl stop yapt-session.service` to stop **all** shared applications. The next launch starts a clean session.

- This mode works without Landlock ABI 9 on Linux 6.x. It requires working FUSE mounts for the installation user, `/dev/fuse`, IPC and PID namespaces, and namespace entry with a PID file descriptor. A setup failure stops the launch.
- All protected programs share a single trust boundary, including localhost, processes, IPC, private `/tmp`, and `/run/user/$UID`. Only run applications you trust together. Host desktop sockets, keyrings and Windows interop are unavailable.
- The protected `HOME` is stored persistently under the installation user's `~/.local/share/yapt/home`. Sign in again if needed. No host credentials are copied. Configuration and files survive restarts and disabling.
- Standard trees including `/home`, `/usr`, `/opt`, `/var`, `/srv` and `/mnt` use bindfs mirrors. Ordinary edits affect the real files. The mirrors give socket paths distinct inodes. This is network isolation and **does not protect your files from the application**. FUSE can affect performance, file watchers and locking. Start from a mirrored directory. Host files in `/tmp` and custom top-level directories may be unavailable.
- Changing only the proxy address keeps the shared session. Save work before disabling, updating or changing the application mode, DNS settings or UDP policy. Those operations can terminate all shared processes. Use `--per-launch` to return to per-launch isolation.

[Preview a trusted local development server](docs/local-preview.md) in a host browser with `yapt preview PORT`. All local users can reach the temporary port.

## Sign in from a terminal

A browser on the host and a program started with YAPT have different loopback networks. A sign-in page that redirects to `127.0.0.1` can therefore fail even when the proxy works. Prefer the application's device or manual code flow. Keep the terminal open. Enter codes only in the original tool or on the provider's own site. Never paste sign-in URLs, codes, tokens or credential files into an issue.

**Codex CLI.** Enable device code sign-in in your [ChatGPT security settings](https://chatgpt.com/#settings/Security) or ask the workspace administrator if required. Run the first command, follow the link and enter the code from your terminal. Then check the session and start the application. [Codex authentication](https://developers.openai.com/codex/auth/)

```bash
yapt run -- codex login --device-auth
yapt run -- codex login status
yapt run -- codex
```

**Antigravity CLI.** Open the full link printed by the first command. After signing in, enter the code from the browser at the terminal prompt. If Google says `invalid_client`, first check the link and CLI version. Opening a port does not fix a rejected client ID. [Antigravity CLI commands](https://antigravity.google/docs/cli/reference/)

```bash
yapt run -- agy login --no-browser
yapt run -- agy login --status
yapt run -- agy
```

In shared mode use the same environment for sign-in and subsequent runs. The host browser follows its own network settings. If credentials do not persist, check which credential store the program uses. The host desktop keyring is outside the shared environment. YAPT never adds application-specific login flags.

## Extra project directories

For a project in `/data/code`, use `yapt workspace add /data` and check `yapt workspace list`. Save your work, then stop the shared session with `sudo systemctl stop yapt-session`. The next launch recreates it with the extra bindfs mirror. **Stopping a session terminates all of its applications.** The list applies to all profiles. Running sessions keep their existing mirrors until stopped. Use `yapt --profile work session stop` for a named session.

Use an existing top-level directory with a simple name. Symlinks, reserved paths such as `/run` and `/tmp`, and already supported trees are refused. The entire tree is available to the same user and edits affect host files. If a directory disappears, new sessions fail to start until it returns or you run `yapt workspace remove /data`. This only removes the saved setting. Changes require administrator authorization.

## Commands and scripts

| `yapt` command | What it does |
| --- | --- |
| `yapt add NAME [EXECUTABLE]` | Register a launcher in `~/.local/share/yapt/bin`. Omit the executable path to find the program in `PATH`. |
| `yapt remove NAME` | Unregister one app and restore its normal launch. Other registered apps stay protected. |
| `yapt migrate NAME` | Move a legacy registration to the separate launcher directory after checking the installed binary. |
| `yapt repair NAME` | Restore a launcher replaced by an app update and save the replaced file alongside it. |
| `yapt stats [--seconds 5] [--json]` | Read tunnel totals and an optional average transfer rate. |
| `yapt project bind work` | Associate a directory and its descendants with a named profile. [Selection rules](docs/profiles.md). |
| `yapt project run -- COMMAND` | Launch with the closest binding. Inspect the selection with `yapt project show`. |
| `yapt preview 8000` | Give all local users temporary access to a development server in the session. [Limitations](docs/local-preview.md). |
| `yapt status [--json]` | Inspect services, configuration and launchers locally. An idle shared session is healthy. Use `doctor` to contact the proxy. |
| `yapt list --json` | Return name, legacy flag and status for each launcher. A nonzero exit indicates a broken registration. |
| `yapt session stop` | Stop **all** shared apps. The next protected launch starts a fresh session. |
| `yapt session restart` | Terminate **all** shared apps and start an empty session. Both session commands use sudo and retain saved settings. |
| `yapt list` | List registrations and check that each command resolves to its launcher. |
| `yapt run -- COMMAND [ARG...]` | Run a command once through the proxy without registering it. |
| `yapt doctor` | Show the SOCKS5 address and UDP mode, then check both services and the SOCKS5 handshake. |

| Repository script | What it does |
| --- | --- |
| `./enable.sh --proxy IP:PORT [--app NAME] [--shared]` | Install or enable protection with the given proxy. Rerun to change the proxy. Use `--app NAME` to register an app during setup. |
| `./enable.sh --update` | Update the installed command, services, and manual from this checkout. Keep the saved settings and registrations. |
| `./check.sh [EXPECTED_IPV4]` | Run `yapt doctor` and `yapt list`, then print the public IPv4 from an isolated HTTPS request. Supply an expected IP to compare. |
| `./disable.sh [NAME]` | Stop protection and turn off autostart. Keep `yapt`, proxy settings and registered launchers. Pass a name to also unregister that app. |

The full command reference is available via `man yapt`. [Manual source](man/yapt.1)

<details>
<summary>Check UDP delivery or a separate UDP relay</summary>

`yapt doctor` and `./check.sh` check UDP negotiation when UDP is enabled. If they report `SOCKS5 returned UDP relay …`, the message gives the address the proxy advertised. Confirm it in your proxy settings before rerunning `./enable.sh --proxy IP:PORT --udp-relay RELAY_IP:RELAY_PORT`.

Run this test with protection on and UDP enabled. To leave TCP-only mode, rerun `./enable.sh` with your proxy address and add `--udp`. The test queries Quad9 on UDP port `9953` because `yapt` redirects DNS on port `53` to DoH. A DNS reply confirms a UDP round trip to that endpoint. [Quad9 service ports](https://docs.quad9.net/services/#alternate-ports)

```bash
sudo apt install dnsutils
yapt run -- dig -r @9.9.9.9 -p 9953 example.com. A +notcp +ignore +time=5 +tries=1
```

</details>

## Add or remove an app

Dedicated launchers preserve the configured executable path, including version symlinks. A script can locate its resources relative to its own name. Migrate legacy registrations before relying on this behavior.

Try a one-off download without registering a command.

```bash
yapt run -- curl -fsS https://example.com/ -o /dev/null
```

To proxy ordinary `curl` invocations, put `export PATH="$HOME/.local/share/yapt/bin:$HOME/.local/bin:$PATH"` in your shell startup file, such as `~/.bashrc`, and open a new terminal.

```bash
yapt add curl
hash -r
command -v curl
yapt list
curl -I https://example.com/
```

The path should be `~/.local/share/yapt/bin/curl` and the list should report `launcher active`. Run `yapt remove curl` and `hash -r` to restore ordinary launches. To register a specific binary under a new name, use `yapt add NAME /absolute/path/to/program`.

The launcher keeps the application's original path. Installers can replace that file without overwriting the launcher. Keep the launcher directory first in `PATH` in every shell that needs protection, including before using `--app`. A cached path, shell alias or explicit path to the binary can still skip the launcher.

**Upgrading existing registrations.** Old launchers in `~/.local/bin` keep working. After updating `PATH`, run `yapt migrate NAME` for each one, then `hash -r` and `yapt list` in your shells. If an update replaced an in-place launcher, inspect the new executable first. Migration uses it and saves the prior original alongside it. Custom aliases keep their configured target. The `repair` command restores the previously registered target and saves the replacement separately.

## Change or disable the proxy

Use `yapt proxy status` to see the saved settings and relay state. For an active tunnel, test and change the endpoint from any directory. The test negotiates SOCKS5 and, when configured, UDP ASSOCIATE. Use `./check.sh` for an actual HTTPS request.

`yapt proxy set` uses sudo. Before interrupting the active relay it checks the proxy, sing-box configuration and firewall transaction. Only the relay restarts. Applications and shared daemons survive, but existing network connections break. If activation fails after the switch starts, the relay stays stopped. If the network service is still active, inspect `yapt proxy status` and use `yapt proxy recover IP:PORT` with an explicitly chosen proxy. This checks the configuration, reinstalls the relay rules and starts the stopped relay without replacing the shared session. A fully disabled tunnel still requires `./enable.sh --proxy IP:PORT`.

On an existing setup `./enable.sh --proxy IP:PORT` preserves the application mode, DNS settings, custom CA and UDP policy. A relay at the proxy address follows it. A distinct UDP endpoint stays pinned. Use `--udp` to return to same-address UDP, `--tcp-only` to block ordinary UDP or `--udp-relay IP:PORT` for a different relay. When changing DNS, supply the DNS address, TLS name and any custom CA together. Omitted DNS fields in that group return to their defaults. Use `--update` for software updates.

```bash
yapt proxy test 127.0.0.1:1081
yapt proxy set 127.0.0.1:1081
yapt proxy status
yapt list
./check.sh
```

After `./disable.sh`, registered commands refuse to launch until protection is enabled again. `yapt doctor` prints the saved endpoint and UDP mode even while the services are off. To turn protection back on, rerun `./enable.sh` with your proxy address and any custom proxy options.

## Update

In your existing checkout, download the source updates and apply them to the installed command and services.

```bash
git pull --ff-only
./enable.sh --update
yapt list
```

`--update` keeps your saved proxy, UDP and DNS settings, app registrations, autostart and installed sing-box. Running services restart. Restart any open isolated apps to reconnect. If protection was disabled, it stays disabled. Run `./check.sh` when protection is enabled.

## Test an isolated launch

Run `yapt doctor --deep` as your regular user from a directory where you intend to work. It checks registered launchers and starts a small test process through `yapt run`. It checks network and PID namespaces, both IP routes from child processes, the DNS stub and isolation from two temporary host UNIX sockets. In shared mode this starts the session if needed. A separate invocation must reconnect to a temporary detached server. The server exits after one reply or a short timeout.

The default checks contact the configured SOCKS5 server and query local routes. To also resolve a name, use `yapt doctor --deep --resolve example.com`. A successful lookup may use a cache. Use `./check.sh` to verify a real HTTPS request and the public IPv4 address. A failed check returns a nonzero exit code.

## Traffic totals

Use `yapt stats` or `yapt --profile work stats --seconds 5 --json`. Counts are from the application's perspective on the virtual link. They cover all programs in the tunnel, including DNS traffic, headers and failed attempts. The counters reset when the network is recreated. They do not track proxy billing or individual applications. Reading them starts no service and records no destinations.

## Measure local overhead

The `YAPT_MIRRORS` line in CI compares previous and workspace bindfs settings on the same machine using temporary data. It reports visibility immediately after a host replacement and deletion, plus median operation times for 128 files.

Project and home mirrors revalidate names and attributes to handle host edits, deletions and replacements on the next lookup. Directory scans may cost more. This does not guarantee filesystem notifications or coherence for files already open.

With protection running, execute `python3 tests/benchmark.py --runs 5 --files 128` as your regular user. This starts the shared session if needed. The JSON compares median milliseconds for a warm launch of `true`, creating 4 KiB files, checking their size and contents, and replacing them atomically. File timings cover the entire batch and exclude launch time. The test uses temporary data under your home directory and removes it on completion. Every isolated launch checks the configured SOCKS5 proxy. The workload itself makes no internet requests.

Compare results on the same machine. The acceptance tests print `YAPT_BENCHMARK` for information and check file contents independently of the timings.

## Limits and troubleshooting

- Protection applies when you use a registered launcher or `yapt run`. An explicit path to the original binary, an already running program, and Windows applications use their own network paths.
- External TCP and enabled UDP go to SOCKS5. The firewall blocks other external traffic. DNS uses Cloudflare DoH by default. Your SOCKS5 server controls the public exit and any upstream routing or fallback.
- In per-launch mode, a protected launch and its child processes can share their own Unix sockets when Landlock ABI 9 or later is available, as in upstream Linux 7.1. On older kernels, `yapt` denies creating ordinary Unix sockets. Connections to host Unix sockets stay blocked in both modes. Apps that need host D-Bus, desktop keyrings or WSL interop may be incompatible. The setup installs privileged system services for one Linux user and assumes the host and its firewall administration are trusted.
- For a stopped service, run `yapt doctor` or `sudo journalctl -u yapt-network -u yapt-relay -u yapt-session -n 100 --no-pager`. After an external app update, check `yapt list` and check the installed binary before choosing `yapt migrate NAME` or `yapt repair NAME`.

The [test workflow](.github/workflows/test.yml) runs unit and Linux acceptance tests for TCP, UDP, DNS and proxy failure, plus shared daemon reuse and host socket isolation. [Report an issue](https://github.com/RuslanAbliazov/yet-another-proxy-tunnel/issues).

[MIT License](LICENSE)

[Concurrent profiles with separate proxies](docs/profiles.md#concurrent-profiles)

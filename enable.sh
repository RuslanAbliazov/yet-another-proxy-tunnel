#!/bin/bash
set -euo pipefail

source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
app=
engine=
proxy=
update=false
install_args=()
while (($#)); do
    case "$1" in
        --app|--sing-box|--proxy|--udp-relay|--dns|--dns-name|--dns-ca)
            if (($# < 2)) || [[ "$2" == --* ]]; then
                printf '%s requires a value.\n' "$1" >&2
                exit 2
            fi
            case "$1" in
                --app) app=$2 ;;
                --sing-box) engine=$2 ;;
                --proxy) proxy=$2 ;;
                *) install_args+=("$1" "$2") ;;
            esac
            shift 2
            ;;
        --tcp-only|--udp|--shared|--per-launch)
            install_args+=("$1")
            shift
            ;;
        --update)
            update=true
            shift
            ;;
        -h|--help)
            printf '%s\n' \
                'Usage: ./enable.sh --proxy IP:PORT [--app NAME] [--shared | --per-launch] [--udp | --udp-relay IP:PORT | --tcp-only] [--sing-box /path/to/binary]' \
                '       ./enable.sh --update'
            exit
            ;;
        *)
            printf 'Unknown option: %s\n' "$1" >&2
            exit 2
            ;;
    esac
done

if (( EUID == 0 )); then
    printf '%s\n' 'Run ./enable.sh as your regular user. The installer will call sudo.' >&2
    exit 1
fi
if "$update"; then
    if [[ -n "$proxy" || -n "$app" || -n "$engine" || ${#install_args[@]} -ne 0 ]]; then
        printf '%s\n' '--update uses the installed settings and takes no other options.' >&2
        exit 2
    fi
elif [[ -z "$proxy" ]]; then
    printf '%s\n' 'Specify a SOCKS5 endpoint with --proxy IP:PORT. See ./enable.sh --help.' >&2
    exit 2
fi

# A new launcher must win command lookup before the application is installed.
if [[ -n "$app" && ! -e "$HOME/.local/bin/.yapt-entry-$app.json" &&
      ":${PATH}:" != *":$HOME/.local/share/yapt/bin:"* ]]; then
    printf '%s\n' 'Put ~/.local/share/yapt/bin first in PATH before using --app.' >&2
    exit 2
fi

# Check dependencies before downloading or touching the system.
for dependency in /usr/bin/python3 /usr/bin/sudo /usr/bin/systemctl /usr/sbin/ip /usr/sbin/nft /usr/sbin/visudo; do
    if [[ ! -x "$dependency" ]]; then
        printf 'Missing %s. See Requirements in the README.\n' "$dependency" >&2
        exit 1
    fi
done
if ! /usr/bin/systemctl show --property=Version --value >/dev/null; then
    printf '%s\n' 'systemd is unavailable. On WSL, set systemd=true under [boot] in /etc/wsl.conf and restart WSL.' >&2
    exit 1
fi

resources=(--units "$source_dir/units" --manual "$source_dir/man/yapt.1")
if "$update"; then
    sudo -- /usr/bin/python3 -I "$source_dir/src/yapt.py" install --update "${resources[@]}"
    printf '%s\n' 'Updated yapt using the existing proxy settings and registered launchers.'
    exit
fi

temporary=
if [[ -z "$engine" ]]; then
    if [[ -r /usr/local/lib/yapt/sing-box ]]; then
        engine=/usr/local/lib/yapt/sing-box
    else
        temporary=$(mktemp -d)
        trap 'if [[ -n "$temporary" ]]; then rm -rf -- "$temporary"; fi' EXIT
        engine=$temporary/sing-box
        /usr/bin/python3 -I "$source_dir/src/fetch_engine.py" "$engine"
    fi
fi

sudo -- /usr/bin/python3 -I "$source_dir/src/yapt.py" install \
    --engine "$engine" --proxy "$proxy" "${resources[@]}" "${install_args[@]}"

# Install the launcher before starting the services. A failed start must leave
# a registered command pointing at a launcher which refuses direct access.
if [[ -n "$app" ]]; then
    /usr/local/bin/yapt add "$app"
fi
sudo -- /usr/bin/flock /run/yapt-admin.lock /usr/bin/systemctl enable --now yapt-relay.service
/usr/local/bin/yapt doctor

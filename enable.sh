#!/bin/bash
set -euo pipefail

source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
if (( EUID == 0 )); then
    printf '%s\n' 'Запусти ./enable.sh как обычный пользователь. Скрипт сам вызовет sudo.' >&2
    exit 1
fi

app=
engine=
install_args=()
while (($#)); do
    case "$1" in
        --app|--sing-box|--proxy|--udp-relay|--dns|--dns-name|--dns-ca)
            if (($# < 2)) || [[ "$2" == --* ]]; then
                printf 'Нужно значение для %s\n' "$1" >&2
                exit 2
            fi
            case "$1" in
                --app) app=$2 ;;
                --sing-box) engine=$2 ;;
                *) install_args+=("$1" "$2") ;;
            esac
            shift 2
            ;;
        --tcp-only)
            install_args+=("$1")
            shift
            ;;
        -h|--help)
            printf '%s\n' 'Использование: ./enable.sh [--app ИМЯ] [--proxy IP:PORT] [--udp-relay IP:PORT | --tcp-only] [--sing-box /путь/к/файлу]'
            exit
            ;;
        *)
            printf 'Неизвестный параметр: %s\n' "$1" >&2
            exit 2
            ;;
    esac
done

# Check dependencies before downloading or touching the system.
for dependency in /usr/bin/python3 /usr/bin/sudo /usr/bin/systemctl /usr/sbin/ip /usr/sbin/nft /usr/sbin/visudo; do
    if [[ ! -x "$dependency" ]]; then
        printf 'Нет %s. См. раздел «Зависимости» в README.\n' "$dependency" >&2
        exit 1
    fi
done
if ! /usr/bin/systemctl show --property=Version --value >/dev/null; then
    printf '%s\n' 'systemd недоступен. Проверь [boot] systemd=true в /etc/wsl.conf и перезапусти WSL.' >&2
    exit 1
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
    --engine "$engine" --units "$source_dir/units" "${install_args[@]}"

# Install the launcher before starting the services. A failed start must leave
# a registered command pointing at a launcher which refuses direct access.
if [[ -n "$app" ]]; then
    /usr/local/bin/yapt add "$app"
fi
sudo -- /usr/bin/systemctl enable --now yapt-relay.service
/usr/local/bin/yapt doctor

#!/bin/bash
set -euo pipefail

if (($# > 1)); then
    printf '%s\n' 'Использование: ./disable.sh [имя-приложения-для-возврата-прямого-запуска]' >&2
    exit 2
fi
# Stop the relay before removing its network. Registered launchers stay in
# place unless a particular application is explicitly unregistered.
sudo -- /usr/bin/systemctl disable --now yapt-relay.service
sudo -- /usr/bin/systemctl stop yapt-network.service
if (($#)); then
    /usr/local/bin/yapt remove "$1"
fi

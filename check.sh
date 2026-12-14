#!/bin/bash
set -euo pipefail

if (($# > 1)); then
    printf '%s\n' 'Использование: ./check.sh [ожидаемый внешний IPv4]' >&2
    exit 2
fi
yapt=/usr/local/bin/yapt
"$yapt" doctor
"$yapt" list
observed=$("$yapt" run -- /usr/bin/curl -q --proxy '' --noproxy '*' \
    --fail --silent --show-error --max-time 12 https://api.ipify.org)
if (($#)) && [[ "$observed" != "$1" ]]; then
    printf 'Выходной IP %s отличается от ожидаемого %s. Проверь правила v2rayN.\n' "$observed" "$1" >&2
    exit 1
fi
printf 'HTTPS без настроек прокси в curl прошёл. Внешний IPv4: %s\n' "$observed"
printf '%s\n' 'UDP ASSOCIATE проверен командой doctor при включённом UDP. Для проверки передачи UDP и поведения при отказе есть отдельная приёмка tests/acceptance.py.'

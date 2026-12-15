#!/bin/bash
set -euo pipefail

if (($# > 1)); then
    printf '%s\n' 'Usage: ./check.sh [expected-public-IPv4]' >&2
    exit 2
fi
yapt=/usr/local/bin/yapt
"$yapt" doctor
"$yapt" list
observed=$("$yapt" run -- /usr/bin/curl -q --proxy '' --noproxy '*' \
    --fail --silent --show-error --max-time 12 https://api.ipify.org)
if (($#)) && [[ "$observed" != "$1" ]]; then
    printf 'Observed public IP %s differs from expected %s. Check your proxy routing.\n' "$observed" "$1" >&2
    exit 1
fi
printf 'Isolated HTTPS request succeeded. Public IPv4: %s\n' "$observed"

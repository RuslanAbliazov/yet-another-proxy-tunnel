#!/bin/bash
set -euo pipefail

usage() {
    printf '%s\n' 'Usage: ./check.sh [expected-public-IPv4]' \
        '       ./check.sh --host [--shared] [--json]' \
        'Only --host checks local prerequisites without making an HTTPS request.'
}
case ${1-} in
    --host)
        shift
        source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
        if [[ ! -x /usr/bin/python3 ]]; then
            printf '%s\n' 'Install Python 3.10+ at /usr/bin/python3.' >&2
            exit 1
        fi
        exec /usr/bin/python3 -I -B "$source_dir/src/hostcheck.py" "$@"
        ;;
    -h|--help) usage; exit ;;
    -*) usage >&2; exit 2 ;;
esac
if (($# > 1)); then
    usage >&2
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

#!/usr/bin/env bash
# Run the project's locked install once with its verified cache policy.
set -euo pipefail
match=$1
shift
export PATH="$HOME/.local/bin:$PATH"
log=$(mktemp)
trap 'rm -f -- "$log"' EXIT
install_locked() {
    if [[ ${ALLOCATE_VERBOSE:-0} == 1 ]]; then
        "$@" >&2
    else
        "$@" >"$log" 2>&1
    fi
}
case $match in
    exact|compatible|fallback) ;;
    *) echo "Unknown image match: $match" >&2; exit 2 ;;
esac
if [[ $match != exact ]] || ! UV_OFFLINE=1 install_locked "$@"; then
    if [[ $match == exact ]]; then
        echo "Retrying Python setup with package access." >&2
    fi
    install_locked "$@" || { status=$?; cat "$log" >&2; exit "$status"; }
fi
python3 -IB "$(dirname "$0")/allocator/environment.py" --python

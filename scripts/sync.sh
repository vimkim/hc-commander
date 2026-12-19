#!/usr/bin/env bash
# Post-pull update for daily updaters: sync lockfile, reinstall CLI and skills,
# and restart running services without altering unit files or env files.
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo"

uv sync --locked
uv tool install --force --reinstall .
bash scripts/install-skills.sh

for unit in hc-commander-daemon.service hc-commander-web.service; do
    if systemctl --user is-active --quiet -- "$unit"; then
        systemctl --user restart -- "$unit"
        if ! systemctl --user is-active --quiet -- "$unit"; then
            echo "sync: $unit did not come back after restart; see 'just logs'" >&2
            exit 1
        fi
        echo "sync: restarted $unit"
    else
        echo "sync: $unit is not running; left stopped"
    fi
done

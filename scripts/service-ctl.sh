#!/usr/bin/env bash
set -euo pipefail

action="${1:-status}"
units=(hc-commander-daemon.service hc-commander-web.service)

case "$action" in
  up)
    systemctl --user start "${units[@]}"
    ;;
  down)
    systemctl --user stop "${units[@]}"
    ;;
  restart)
    systemctl --user restart "${units[@]}"
    ;;
  status)
    systemctl --user status --no-pager "${units[@]}" || true
    ;;
  logs)
    journalctl --user -u "${units[0]}" -u "${units[1]}" -n 80 --no-pager
    ;;
  enable)
    systemctl --user enable "${units[@]}"
    ;;
  disable)
    systemctl --user disable "${units[@]}"
    ;;
  *)
    echo "usage: $0 {up|down|restart|status|logs|enable|disable}" >&2
    exit 2
    ;;
esac

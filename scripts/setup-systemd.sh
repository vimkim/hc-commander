#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
uv_bin="$(command -v uv)"
mkdir -p "$unit_dir"

host="${HOST:-0.0.0.0}"
port="${PORT:-8779}"

cat >"${unit_dir}/hc-commander-daemon.service" <<EOF
[Unit]
Description=hc-commander background supervision daemon
After=network.target

[Service]
Type=simple
WorkingDirectory=${repo_dir}
Environment="PATH=${PATH}"
EnvironmentFile=-%h/.config/hc-commander/daemon.env
ExecStart=${uv_bin} run hcc daemon run
Restart=on-failure
RestartSec=5
SuccessExitStatus=143

[Install]
WantedBy=default.target
EOF

cat >"${unit_dir}/hc-commander-web.service" <<EOF
[Unit]
Description=hc-commander status web server
After=network.target

[Service]
Type=simple
WorkingDirectory=${repo_dir}
Environment="PATH=${PATH}"
ExecStart=${uv_bin} run hcc-web --host ${host} --port ${port}
Restart=on-failure
RestartSec=5
SuccessExitStatus=143

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
echo "Installed systemd user units in ${unit_dir}:"
echo "  - hc-commander-daemon.service"
echo "  - hc-commander-web.service"
echo "Run 'just up' to start them."

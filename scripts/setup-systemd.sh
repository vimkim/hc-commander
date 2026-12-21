#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
venv_bin="${repo_dir}/.venv/bin"
if [ -x "${venv_bin}/hcc" ]; then
    hcc_bin="${venv_bin}/hcc"
else
    hcc_bin="$(command -v hcc)"
fi
if [ -x "${venv_bin}/hcc-web" ]; then
    hcc_web_bin="${venv_bin}/hcc-web"
else
    hcc_web_bin="$(command -v hcc-web)"
fi
mkdir -p "$unit_dir"

cfg_path="${HCC_CONFIG_PATH:-${XDG_CONFIG_HOME:-$HOME/.config}/hc-commander/config.toml}"
cfg_host=""
cfg_port=""
if [ -f "$cfg_path" ] && command -v python3 >/dev/null 2>&1; then
    cfg_host="$(python3 -c 'import sys,tomllib; d=tomllib.load(open(sys.argv[1],"rb")); print((d.get("web") or {}).get("host") or "")' "$cfg_path" 2>/dev/null || true)"
    cfg_port="$(python3 -c 'import sys,tomllib; d=tomllib.load(open(sys.argv[1],"rb")); p=(d.get("web") or {}).get("port"); print(p if p else "")' "$cfg_path" 2>/dev/null || true)"
fi

host="${HOST:-${cfg_host:-0.0.0.0}}"
port="${PORT:-${cfg_port:-8776}}"

cat >"${unit_dir}/hc-commander-daemon.service" <<EOF
[Unit]
Description=hc-commander background supervision daemon
After=network.target

[Service]
Type=simple
WorkingDirectory=${repo_dir}
Environment="PATH=${PATH}"
EnvironmentFile=-%h/.config/hc-commander/daemon.env
ExecStart=${hcc_bin} daemon run
Restart=on-failure
RestartSec=5
TimeoutStopSec=10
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
ExecStart=${hcc_web_bin} --host ${host} --port ${port}
Restart=on-failure
RestartSec=5
TimeoutStopSec=10
SuccessExitStatus=143

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
echo "Installed systemd user units in ${unit_dir}:"
echo "  - hc-commander-daemon.service"
echo "  - hc-commander-web.service"
echo "Run 'just up' to start them."

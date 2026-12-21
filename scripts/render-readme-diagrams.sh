#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
archify_dir="${ARCHIFY:-${HOME}/.agents/skills/archify}"
source_json="${repo_dir}/assets/readme/source/how-it-works.json"
out_light="${repo_dir}/assets/readme/how-it-works-light.svg"
out_dark="${repo_dir}/assets/readme/how-it-works-dark.svg"

if [ ! -f "${archify_dir}/bin/archify.mjs" ] || [ ! -f "${archify_dir}/bin/export-svg.mjs" ]; then
    echo "archify tools not found under ARCHIFY=${archify_dir}" >&2
    exit 1
fi

tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/hcc-archify.XXXXXX")"
cleanup() {
    rm -rf "${tmp_dir}"
    rm -rf "${repo_dir}/.archify"
}
trap cleanup EXIT

cd "${repo_dir}"
node "${archify_dir}/bin/archify.mjs" finalize architecture "${source_json}" "${tmp_dir}/how-it-works.html" --repo-root "${repo_dir}" --quality showcase --json

rm -f "${out_light}" "${out_dark}"
node "${archify_dir}/bin/export-svg.mjs" "${tmp_dir}/how-it-works.html" "${out_light}" light
node "${archify_dir}/bin/export-svg.mjs" "${tmp_dir}/how-it-works.html" "${out_dark}" dark

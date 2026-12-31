#!/usr/bin/env bash
# Install the binary from one trusted Codex Plus workflow artifact.
set -euo pipefail
if [[ $# -ne 1 || ! -f "$1" ]]; then
  echo "Usage: $0 /path/to/codex-plus-linux-x86_64.tar.gz" >&2
  exit 2
fi
if [[ "$(uname -sm)" != "Linux x86_64" ]]; then
  echo "This artifact requires Linux x86_64." >&2
  exit 2
fi
bin="$HOME/.local/bin"
config_dir="${CODEX_PLUS_HOME:-$HOME/.codex-plus}"
script_dir="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$bin"
if [[ ! -e "$config_dir" ]]; then
  (umask 077 && mkdir -p "$config_dir")
fi
if [[ "$config_dir" -ef "$HOME/.codex" ]]; then
  echo "Choose a CODEX_PLUS_HOME separate from the official CLI." >&2
  exit 1
fi
stage="$(mktemp -d "$bin/.codex-plus.XXXXXXXX")"
trap 'rm -rf -- "$stage"' EXIT
tar -xzf "$1" -C "$stage" --no-same-owner codex-plus SHA256SUMS
(cd "$stage" && sha256sum --check --strict SHA256SUMS)
chmod 755 "$stage/codex-plus"
CODEX_PLUS_HOME="$stage" "$stage/codex-plus" --version | grep '^codex-plus '
if [[ ! -e "$config_dir/config.toml" && ! -L "$config_dir/config.toml" ]]; then
  install -m600 "$script_dir/config.example.toml" "$config_dir/config.toml"
fi
mv -fT -- "$stage/codex-plus" "$bin/codex-plus"
printf 'Installed %s\nConfig %s\n' "$bin/codex-plus" "$config_dir/config.toml"

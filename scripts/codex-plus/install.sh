#!/usr/bin/env bash
# Install a complete, trusted Codex Plus workflow artifact.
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
runtime="$HOME/.local/lib/codex-plus"
config_dir="${CODEX_PLUS_HOME:-$HOME/.codex-plus}"
script_dir="$(cd "$(dirname "$0")" && pwd)"
if [[ -L "$runtime" || "$config_dir" -ef "$HOME/.codex" ]]; then
  echo "Choose Codex Plus directories separate from the official CLI." >&2
  exit 1
fi
mkdir -p "$bin" "$runtime"
stage="$(mktemp -d "$runtime/.install.XXXXXXXX")"
trap 'rm -rf -- "$stage"' EXIT
package="$stage/package"
mkdir "$package" "$stage/home"
tar -xzf "$1" -C "$package" --no-same-owner --no-same-permissions \
  bin codex-package.json codex-path codex-resources SHA256SUMS
(
  cd "$package"
  # Only physical files belong in a package. Recompute the whole manifest so
  # missing, extra or unlisted binaries cannot slip through an upgrade.
  if [[ -n "$(find . ! -type f ! -type d -print -quit)" ]]; then
    echo "Unexpected non-regular package entry." >&2
    exit 1
  fi
  find bin codex-package.json codex-path codex-resources -type f -print0 |
    LC_ALL=C sort -z | xargs -0 sha256sum | cmp - SHA256SUMS
  export CODEX_PLUS_HOME="$stage/home"
  bin/codex-plus --version | grep '^codex-plus '
  bin/codex-code-mode-host --help >/dev/null
  bin/codex-exec-server --version
  codex-path/rg --version >/dev/null
  codex-resources/bwrap --version >/dev/null
  codex-resources/voice/bin/codex-voice-host --build-commit >/dev/null
)
if [[ ! -e "$config_dir" ]]; then
  (umask 077 && mkdir -p "$config_dir")
fi
if [[ ! -e "$config_dir/config.toml" && ! -L "$config_dir/config.toml" ]]; then
  install -m600 "$script_dir/config.example.toml" "$config_dir/config.toml"
fi
# Keep helpers beside the real executable. Switch only the Plus command after
# validation, leaving existing sessions attached to their original runtime.
release="$runtime/$(sha256sum "$package/SHA256SUMS" | cut -c1-20)"
if [[ -e "$release" || -L "$release" ]]; then
  if [[ ! -L "$release" ]] && diff -qr --no-dereference "$package" "$release" >/dev/null &&
      [[ -z "$(find "$release"/{bin,codex-path,codex-resources/voice/bin} "$release/codex-resources/bwrap" -type f ! -executable -print -quit)" ]]; then
    package="$release"
  else
    release="$(mktemp -d "$runtime/repair.XXXXXXXX")"
  fi
fi
if [[ "$package" != "$release" ]]; then
  mv -T -- "$package" "$release"
fi
ln -s "$release/bin/codex-plus" "$stage/entrypoint"
mv -fT -- "$stage/entrypoint" "$bin/codex-plus"
printf 'Installed %s\nRuntime %s\nConfig %s\n' "$bin/codex-plus" "$release" "$config_dir/config.toml"

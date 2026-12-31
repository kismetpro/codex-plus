#!/usr/bin/env bash
# Run after the workflow has configured Cargo, V8 and the release lockfile.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
profile="${PROFILE:-dev-small}"
version=$(python3 -c 'import tomllib; print(tomllib.load(open("codex-rs/Cargo.toml", "rb"))["workspace"]["package"]["version"])')
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
stage="$(mktemp -d)"
trap 'rm -rf -- "$stage"' EXIT
package="$stage/plus"
mkdir -p "$package/bin"

# Take only the native resources from the exact upstream release. In particular
# the voice host and its private GStreamer libraries must stay together.
asset=codex-package-x86_64-unknown-linux-musl.tar.gz
tag="rust-v$version"
digest="$(gh api "repos/openai/codex/releases/tags/$tag" \
  --jq ".assets[] | select(.name == \"$asset\") | .digest")"
[[ "$digest" =~ ^sha256:[a-f0-9]{64}$ ]]
gh release download "$tag" --repo openai/codex --pattern "$asset" --dir "$stage"
echo "${digest#sha256:}  $stage/$asset" | sha256sum --check --strict -
tar -xzf "$stage/$asset" -C "$package" --no-same-owner codex-package.json codex-path codex-resources
voice="$package/codex-resources/voice"
voice_commit="$(jq -er .buildCommit "$voice/manifest.json")"
[[ "$voice_commit" =~ ^[a-f0-9]{40}$ ]]
[[ "$("$voice/bin/codex-voice-host" --build-commit)" == "$voice_commit" ]]
[[ "$(jq -er .version "$package/codex-package.json")" == "$version" ]]

STABLE_GIT_COMMIT="$(git rev-parse HEAD)"
CODEX_BWRAP_SHA256="$(sha256sum "$package/codex-resources/bwrap" | cut -c1-64)"
export STABLE_GIT_COMMIT CODEX_BWRAP_SHA256 CODEX_PLUS_VOICE_BUILD_COMMIT="$voice_commit"
(
  unset GH_TOKEN
  cd codex-rs
  cargo build --locked --profile "$profile" \
    -p codex-cli -p codex-code-mode-host -p codex-exec-server-cli \
    --bin codex --bin codex-code-mode-host --bin codex-exec-server
  install -m755 "target/$profile/codex" "$package/bin/codex-plus"
  install -m755 "target/$profile/"{codex-code-mode-host,codex-exec-server} "$package/bin/"
)

archive="$PWD/codex-plus-linux-x86_64.tar.gz"
cd "$package"
jq --arg commit "$STABLE_GIT_COMMIT" \
  '.target = "x86_64-unknown-linux-gnu" | .entrypoint = "bin/codex-plus" | .buildCommit = $commit' \
  codex-package.json > "$stage/package.json"
mv "$stage/package.json" codex-package.json
jq --arg hash "$(sha256sum bin/codex-plus | cut -c1-64)" \
  '.appTarget = "x86_64-unknown-linux-gnu" | del(.sha256["bin/codex"]) | .sha256["bin/codex-plus"] = $hash' \
  "$voice/manifest.json" > "$stage/voice.json"
mv "$stage/voice.json" "$voice/manifest.json"
find bin codex-package.json codex-path codex-resources -type f -print0 |
  LC_ALL=C sort -z | xargs -0 sha256sum > SHA256SUMS
tar -czf "$archive" bin codex-package.json codex-path codex-resources SHA256SUMS

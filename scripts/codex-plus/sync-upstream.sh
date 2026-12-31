#!/usr/bin/env bash
# Review and test the merge locally before pushing the plus branch.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
if [[ "$(git branch --show-current)" != plus || -n "$(git status --porcelain)" ]]; then
  echo "Switch to plus with a clean working tree first." >&2
  exit 1
fi
if ! git remote get-url upstream >/dev/null 2>&1; then
  git remote add upstream https://github.com/openai/codex.git
fi
release="${1:-$(gh api repos/openai/codex/releases/latest --jq .tag_name)}"
if [[ ! "$release" =~ ^rust-v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "Expected a stable tag such as rust-v0.180.0" >&2
  exit 2
fi
git fetch --no-tags upstream main "refs/tags/$release:refs/tags/$release"
if git merge-base --is-ancestor "$release" HEAD; then
  echo "Already includes $release"
  exit 0
fi
git merge --no-ff --no-commit "$release"
echo "Review $release, resolve any conflicts, then commit and push plus to build it."

#!/usr/bin/env bash
# Workflow check: actionlint on .github/workflows with its defaults. Every job runs on a
# GitHub-hosted runner label that actionlint knows, so the repository carries no actionlint
# configuration. Needs bash, git, curl, tar, and sha256sum; no token. Network is used only to
# fetch the pinned actionlint on first use.
#
#   scripts/check-workflows.sh    check every workflow file
#
# Set ACTIONLINT=/path/to/actionlint to use an existing binary instead of the pinned download.
# The shellcheck and pyflakes integrations are switched off: actionlint uses them only when the
# host happens to have them, and the result must not depend on that.
set -euo pipefail
# Keep errexit inside $(...) too, so a failed download or checksum stops the script.
shopt -s inherit_errexit

ACTIONLINT_VERSION=1.7.12

root=$(git rev-parse --show-toplevel)
cd "$root"

actionlint_binary() {
  if [ -n "${ACTIONLINT:-}" ]; then echo "$ACTIONLINT"; return; fi
  local arch sum
  case "$(uname -s)-$(uname -m)" in
    Linux-x86_64) arch=amd64; sum=8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8 ;;
    Linux-aarch64) arch=arm64; sum=325e971b6ba9bfa504672e29be93c24981eeb1c07576d730e9f7c8805afff0c6 ;;
    *) echo "No pinned actionlint for $(uname -s)-$(uname -m); set ACTIONLINT to actionlint $ACTIONLINT_VERSION." >&2
       exit 2 ;;
  esac
  local dir="${XDG_CACHE_HOME:-$HOME/.cache}/iceshelf-capture/actionlint-$ACTIONLINT_VERSION-$arch"
  if [ ! -x "$dir/actionlint" ]; then
    local name="actionlint_${ACTIONLINT_VERSION}_linux_$arch.tar.gz" tmp
    tmp=$(mktemp -d)
    curl -fsSL -o "$tmp/$name" \
      "https://github.com/rhysd/actionlint/releases/download/v$ACTIONLINT_VERSION/$name" ||
      { echo "actionlint download failed" >&2; rm -rf "$tmp"; exit 2; }
    echo "$sum  $tmp/$name" | sha256sum -c --quiet - >&2 ||
      { echo "actionlint checksum mismatch" >&2; rm -rf "$tmp"; exit 2; }
    tar -xzf "$tmp/$name" -C "$tmp" actionlint
    mkdir -p "$dir"
    mv "$tmp/actionlint" "$dir/actionlint"
    rm -rf "$tmp"
  fi
  echo "$dir/actionlint"
}

ACTIONLINT_BIN=$(actionlint_binary)
echo "actionlint: $("$ACTIONLINT_BIN" -version | head -n 1)"
"$ACTIONLINT_BIN" -shellcheck= -pyflakes= "$@"
echo "workflows: no findings"

#!/usr/bin/env bash
# Offline documentation check (issue #35): local Markdown links and heading anchors, plus
# YAML/JSON syntax. Needs bash, git, curl, tar, sha256sum, and uv; no PDF stack, model API,
# private data, or tokens. Network is used only to fetch the pinned tools on first use.
#
#   scripts/check-docs.sh              check the repository
#   scripts/check-docs.sh --self-test  prove the checker accepts valid and rejects broken fixtures
#
# Set LYCHEE=/path/to/lychee to use an existing binary instead of the pinned download.
set -euo pipefail
# Keep errexit inside $(...) too, so a failed download or checksum stops the script.
shopt -s inherit_errexit

LYCHEE_VERSION=0.24.2
PYYAML_VERSION=6.0.3
FIXTURES=scripts/docs-check-fixtures

root=$(git rev-parse --show-toplevel)
cd "$root"

lychee_binary() {
  if [ -n "${LYCHEE:-}" ]; then echo "$LYCHEE"; return; fi
  local arch sum
  arch=$(uname -m)
  case "$(uname -s)-$arch" in
    Linux-x86_64) sum=1f4e0ef7f6554a6ed33dd7ac144fb2e1bbed98598e7af973042fc5cd43951c9a ;;
    Linux-aarch64) sum=91a7bd65685da41b90ccb9bc867a3d649a7818042dae04ff405e55a25bddee4c ;;
    *) echo "No pinned lychee for $(uname -s)-$arch; set LYCHEE to lychee $LYCHEE_VERSION." >&2
       exit 2 ;;
  esac
  local dir="${XDG_CACHE_HOME:-$HOME/.cache}/iceshelf-capture/lychee-$LYCHEE_VERSION-$arch"
  if [ ! -x "$dir/lychee" ]; then
    local name="lychee-$arch-unknown-linux-gnu.tar.gz" tmp
    tmp=$(mktemp -d)
    curl -fsSL -o "$tmp/$name" \
      "https://github.com/lycheeverse/lychee/releases/download/lychee-v$LYCHEE_VERSION/$name" ||
      { echo "lychee download failed" >&2; rm -rf "$tmp"; exit 2; }
    echo "$sum  $tmp/$name" | sha256sum -c --quiet - >&2 ||
      { echo "lychee checksum mismatch" >&2; rm -rf "$tmp"; exit 2; }
    tar -xzf "$tmp/$name" -C "$tmp"
    mkdir -p "$dir"
    mv "$tmp/lychee-$arch-unknown-linux-gnu/lychee" "$dir/lychee"
    rm -rf "$tmp"
  fi
  echo "$dir/lychee"
}

LYCHEE_BIN=$(lychee_binary)

# Local links only: --offline excludes web and mail URLs; --include-fragments checks
# `#anchor` fragments against Markdown headings. Code spans and fenced blocks are skipped.
check_links() {
  "$LYCHEE_BIN" --offline --include-fragments --no-progress "$@"
}

check_syntax() {
  uv run --quiet --no-project --with "pyyaml==$PYYAML_VERSION" \
    python -I scripts/check_doc_syntax.py "$@"
}

# Tracked and new (not ignored) files that still exist, NUL-separated so that no file name is
# quoted or dropped; fixtures are checked by --self-test.
repo_files() {
  git ls-files -z --cached --others --exclude-standard -- "$@" ":(exclude)$FIXTURES/**" |
    while IFS= read -r -d '' file; do if [ -e "$file" ]; then printf '%s\0' "$file"; fi; done
}

self_test() {
  local fail=0 out count
  echo "self-test: valid links and syntax"
  check_links "$FIXTURES/valid.md" "$FIXTURES/target.md" || fail=1
  check_syntax "$FIXTURES/valid.yml" "$FIXTURES/valid.json" || fail=1

  echo "self-test: broken links (expected failures)"
  if out=$(check_links "$FIXTURES/broken.md" 2>&1); then
    echo "FAIL broken.md was accepted"; fail=1
  fi
  count=$(grep -c '^\[ERROR\]' <<<"$out" || true)
  for target in missing.md 'target.md#no-such-heading' 'target.md#setup-2' \
    'target.md#missing-reference' 'broken.md#nothing-here'; do
    grep -qF "$target" <<<"$out" || { echo "FAIL not reported: $target"; fail=1; }
  done
  [ "$count" -eq 5 ] || { echo "FAIL expected 5 link errors, got $count"; fail=1; }

  echo "self-test: broken YAML/JSON (expected failures)"
  if out=$(check_syntax "$FIXTURES/broken.yml" "$FIXTURES/broken.json" 2>&1); then
    echo "FAIL broken syntax was accepted"; fail=1
  fi
  for target in broken.yml broken.json; do
    grep -qF "$FIXTURES/$target:" <<<"$out" || { echo "FAIL not reported: $target"; fail=1; }
  done

  if [ "$fail" -ne 0 ]; then echo "self-test: FAIL"; exit 1; fi
  echo "self-test: PASS"
}

if [ "${1:-}" = "--self-test" ]; then self_test; exit 0; fi

mapfile -d '' markdown < <(repo_files '*.md')
mapfile -d '' structured < <(repo_files '*.yml' '*.yaml' '*.json')
if [ "${#markdown[@]}" -eq 0 ]; then echo "No Markdown files found." >&2; exit 2; fi
echo "links: ${#markdown[@]} Markdown files"
check_links "${markdown[@]}"
check_syntax "${structured[@]}"

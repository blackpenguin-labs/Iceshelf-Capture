#!/usr/bin/env bash
# Run the opt-in synthetic recovery cases against Linux filesystem errors.
set -euo pipefail

cd -- "$(dirname -- "$0")/.."
if (( EUID == 0 )); then
    echo "Run as an ordinary user so the permission case exercises EACCES." >&2
    exit 1
fi
python=$(uv run --no-sync python -c 'import sys; print(sys.executable)')
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
export ICESHELF_CAPTURE_TEST_ISOLATION=strict

cases=tests/recovery_volume_drill.py
"$python" -m pytest -v -s --basetemp "$scratch/permission" "$cases::test_store_permission_denied"

ICESHELF_CAPTURE_DRILL_PARENT_MOUNT=$(readlink /proc/self/ns/mnt)
export ICESHELF_CAPTURE_DRILL_PARENT_MOUNT
unshare --user --map-root-user --mount --propagation private \
    "$python" -m pytest -v -s --basetemp "$scratch/mounted" \
    "$cases::test_full_staging_volume" "$cases::test_read_only_store_volume"

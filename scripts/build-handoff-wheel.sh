#!/usr/bin/env bash
# Build a byte-identical Capture wheel twice from the requested Git tree (ADR 0003).
set -euo pipefail
if [[ $# != 2 || ! -d "$2" ]]; then
    echo "Usage: build-handoff-wheel.sh COMMIT EXISTING_OUTPUT_DIRECTORY" >&2
    exit 2
fi
repo=$(git -C "$(dirname -- "$0")" rev-parse --show-toplevel)
commit=$(git -C "$repo" rev-parse --verify --end-of-options "${1}^{commit}")
epoch=$(git -C "$repo" show -s --format=%ct "$commit")
output=$(cd -- "$2" && pwd -P)
scratch=$(mktemp -d -- "$output/.capture-build.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
printf '%s\n' 'hatchling==1.33.0' > "$scratch/build-constraints.txt"
git -C "$repo" archive --format=tar "$commit" > "$scratch/source.tar"

for build in first second; do
    mkdir "$scratch/$build"
    tar -xf "$scratch/source.tar" -C "$scratch/$build"
    (
        cd -- "$scratch/$build"
        SOURCE_DATE_EPOCH="$epoch" uv build --wheel --build-constraint "$scratch/build-constraints.txt"
    )
done
first=("$scratch/first/dist/"*.whl)
second=("$scratch/second/dist/"*.whl)
[[ ${#first[@]} == 1 && ${#second[@]} == 1 && ${first[0]##*/} == "${second[0]##*/}" ]]
cmp -- "${first[0]}" "${second[0]}"
wheel="$output/${first[0]##*/}"
# A hard link publishes the complete wheel exclusively on the destination filesystem.
ln -T -- "${first[0]}" "$wheel"
sha256sum -- "$wheel"

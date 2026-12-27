#!/usr/bin/env bash
# Build a byte-identical Capture wheel twice from the requested Git tree (ADR 0003).
# The CI job handoff-wheel runs this script for every commit on main and prints the digest (#78).
set -euo pipefail
# The build uses this Python from uv and the packages in build-backend.txt, never other ones.
# Another uv version is allowed and named: it starts the backend, but does not write the wheel.
uv_version=0.12.23
python_version=3.12.13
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
backend=scripts/build-backend.txt
if git -C "$repo" cat-file -e "$commit:$backend" 2>/dev/null; then
    git -C "$repo" show "$commit:$backend" > "$scratch/build-backend.txt"
else
    echo "warning: $commit names no build backend; using $backend of this checkout" >&2
    cp -- "$repo/$backend" "$scratch/build-backend.txt"
fi
installed=$(uv --version)
installed=${installed#uv }
installed=${installed%% *}
echo "Building with uv $installed, Python $python_version" >&2
if [[ $installed != "$uv_version" ]]; then
    echo "warning: uv $installed is installed; the named build uses uv $uv_version" >&2
fi
git -C "$repo" archive --format=tar "$commit" > "$scratch/source.tar"

for build in first second; do
    mkdir "$scratch/$build"
    tar -xf "$scratch/source.tar" -C "$scratch/$build"
    (
        cd -- "$scratch/$build"
        SOURCE_DATE_EPOCH="$epoch" uv build --wheel --no-config --require-hashes \
            --build-constraint ../build-backend.txt --managed-python --python "$python_version"
    )
done
first=("$scratch/first/dist/"*.whl)
second=("$scratch/second/dist/"*.whl)
[[ ${#first[@]} == 1 && ${#second[@]} == 1 && ${first[0]##*/} == "${second[0]##*/}" ]]
cmp -- "${first[0]}" "${second[0]}" >&2
wheel="$output/${first[0]##*/}"
# A hard link publishes the complete wheel exclusively on the destination filesystem.
ln -T -- "${first[0]}" "$wheel"
sha256sum -- "$wheel"

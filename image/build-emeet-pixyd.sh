#!/bin/bash
# Build the Raspberry Pi OS image's emeet-pixyd: the pinned upstream source with
# pi-forge's patch, tested, as a static ARM64 binary with its licence.
#
#   build-emeet-pixyd.sh OUTPUT_DIR
#
# Needs git and the pinned Go version. Set RACE=0 where Go's race detector does
# not run, such as on a Raspberry Pi kernel.
set -euo pipefail

if [[ $# != 1 ]]; then
	echo "Usage: $0 OUTPUT_DIR" >&2
	exit 2
fi

image_dir="$(dirname "$(realpath "$0")")"
patch="$image_dir/../nixos/patches/emeet-pixyd-stream-write-deadline.patch"
# shellcheck source=emeet-pixyd.pin
. "$image_dir/emeet-pixyd.pin"

export GOTOOLCHAIN=local
[[ "$(go env GOVERSION)" == "go$go" ]] || {
	echo "FAIL: need go$go, found $(go env GOVERSION)" >&2
	exit 1
}

mkdir -p "$1"
out="$(realpath "$1")"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

git init -q "$work"
git -C "$work" fetch -q --depth 1 https://github.com/LarsArtmann/emeet-pixyd.git "$commit"
git -C "$work" checkout -q --detach "$commit"
# git apply has no fuzz: a patch that no longer matches the source fails here.
git -C "$work" apply --verbose "$patch"

cd "$work"
race=()
[[ "${RACE:-1}" == 0 ]] || race=(-race)
go test "${race[@]}" -count=1 -v -run 'Stream|Snapshot' . >test.log 2>&1 || {
	cat test.log
	exit 1
}
# -run passes when nothing matches: the regression test must have run.
grep -E '^--- PASS: TestHandleStream_StalledViewerReleasesStream' test.log || {
	echo "FAIL: the stalled viewer regression test did not run" >&2
	exit 1
}

# The flags of upstream's own releases (.goreleaser.yaml).
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -trimpath \
	-ldflags "-s -w -X main.buildVersion=$patched_version" -o "$out/emeet-pixyd" .
cp LICENSE "$out/LICENSE"
echo "built emeet-pixyd $patched_version from $commit"

# Shared helpers for the pi-forge-release scripts. Sourced, not executed.
# Every script is read-only against GitHub: it only reads (gh api GET,
# gh run list/view, gh release download, curl of public pages). Creating tags
# and correcting release notes are manual steps in SKILL.md.
# shellcheck shell=bash
# The constants are used by the scripts that source this file.
# shellcheck disable=SC2034

set -euo pipefail

REPO="${PI_FORGE_REPO:-NNTin/pi-forge}"
SITE="${PI_FORGE_SITE:-https://nntin.xyz/pi-forge}"
DOWNLOAD_PREFIX="https://github.com/$REPO/releases/download"

# Upstream repositories and the branch each pin follows. The pi-gen pin follows
# the arm64 branch (64-bit images); master is the 32-bit branch.
AO_REPO=NNTin/ao
AO_BRANCH=main
PIGEN_REPO=RPi-Distro/pi-gen
PIGEN_BRANCH=arm64
EMEET_REPO=LarsArtmann/emeet-pixyd

WORKFLOW=.github/workflows/images.yml
EMEET_PIN=os/raspios/emeet-pixyd.pin
FLAKE=os/nixos/flake.nix
# The release notes (pi-forge#27): NOTES_DIR/TAG.md, followed by
# NOTES_DIR/common.md, composed by NOTES_SCRIPT.
NOTES_DIR=releases
NOTES_SCRIPT=shared/release-notes.py
# The website's feature table (pi-forge#28). site/build.py reads it from the
# release's tag; a tag without it gets no table.
FEATURES=site/features.json

# The assets of a release since v0.3.0. If a release adds or removes assets on
# purpose, change this list in the same pull request.
EXPECTED_ASSETS=(
	AO_REVISION
	SHA256SUMS
	pi-forge-ao.img.xz
	pi-forge-emeet.img.xz
	pi-forge-nixos-ao-rpi3.img.xz
	pi-forge-nixos-ao-rpi4.img.xz
	pi-forge-nixos-emeet-rpi3.img.xz
	pi-forge-nixos-emeet-rpi4.img.xz
	pi-forge-nixos.rpi-imager-manifest
	pi-forge.rpi-imager-manifest
)
MANIFESTS=(pi-forge.rpi-imager-manifest pi-forge-nixos.rpi-imager-manifest)

die() {
	printf '%s: %s\n' "${0##*/}" "$*" >&2
	exit 2
}

failures=0
pass() { printf 'ok    %s\n' "$*"; }
fail() {
	failures=$((failures + 1))
	printf 'FAIL  %s\n' "$*"
}
note() { printf 'note  %s\n' "$*"; }

# Exit 1 if any check failed, 0 otherwise.
finish() {
	if [[ $failures -gt 0 ]]; then
		printf '\n%d check(s) failed.\n' "$failures"
		exit 1
	fi
	printf '\nAll checks passed.\n'
}

# ISO 8601 UTC timestamp -> Europe/Berlin local time.
berlin() {
	[[ -n "${1:-}" && "$1" != null ]] || { printf -- '-'; return; }
	TZ=Europe/Berlin date -d "$1" '+%Y-%m-%d %H:%M %Z'
}

is_semver_tag() { [[ "$1" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; }

in_repo() { git rev-parse --git-dir >/dev/null 2>&1 || die "run this inside a pi-forge checkout"; }

# file_at REF PATH: the file's contents at a commit of the local checkout.
file_at() { git show "$1:$2"; }

# workflow_ref REF REPOSITORY: the checkout ref pinned for REPOSITORY in
# images.yml at REF (the `ref:` line after `repository: REPOSITORY`).
workflow_ref() {
	file_at "$1" "$WORKFLOW" | awk -v repo="$2" '
		$1 == "repository:" && $2 == repo { found = 1; next }
		found && $1 == "ref:" { print $2; exit }
		found && $1 == "-" { exit }'
}

# extract_notes REF DIR: NOTES_DIR and NOTES_SCRIPT at REF of the local
# checkout, into DIR, to check and compose the notes as the image workflow
# does at that commit. Fails unless REF has both.
extract_notes() {
	local archive=$2/.notes.tar
	git archive --format=tar -o "$archive" "$1" "$NOTES_DIR" "$NOTES_SCRIPT" 2>/dev/null &&
		tar -x -f "$archive" -C "$2" && rm "$archive"
}

# notes_script DIR ARGS...: runs NOTES_SCRIPT as extracted into DIR, from DIR,
# so its messages name the files as the repository does; prints them without
# the "release-notes: " prefix. Paths in ARGS are relative to DIR.
notes_script() {
	local dir=$1 rc=0 output
	shift
	output=$(cd "$dir" && python3 "$NOTES_SCRIPT" "$@" 2>&1) || rc=$?
	printf '%s\n' "${output//release-notes: /}"
	return "$rc"
}

emeet_pin_version() { file_at "$1" "$EMEET_PIN" | sed -n 's/^version=//p'; }
emeet_pin_sha256() { file_at "$1" "$EMEET_PIN" | sed -n 's/^sha256=//p'; }
flake_emeet_version() {
	file_at "$1" "$FLAKE" | sed -n 's|.*emeet-pixyd\.url *= *"github:LarsArtmann/emeet-pixyd/\([^"]*\)".*|\1|p'
}

# Releases up to v0.3.0 came before pi-forge#26: their SHA256SUMS names the
# NixOS images ./name and does not list AO_REVISION, and their manifests carry
# no image_download_sha256. Every later release has plain names, lists every
# asset but itself and gives each image's download hash. site/build.py makes
# the same distinction.
LAST_LEGACY_RELEASE=v0.3.0

# is_legacy_release TAG: TAG is a semver tag up to LAST_LEGACY_RELEASE.
is_legacy_release() {
	is_semver_tag "$1" && printf '%s\n' "$1" "$LAST_LEGACY_RELEASE" | sort -V -C
}

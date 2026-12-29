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
# the arm64 branch (64-bit images); master is the 32-bit branch. Since
# pi-forge#69 both image families build emeet-pixyd from a commit of the fork
# EMEET_REPO, pinned in PINS with its version label; the workflow
# EMEET_PIN_WORKFLOW opens the pull request of a bump. Before, they used a
# release of EMEET_UPSTREAM_REPO, which older commits still pin.
AO_REPO=NNTin/ao
AO_BRANCH=main
PIGEN_REPO=RPi-Distro/pi-gen
PIGEN_BRANCH=arm64
EMEET_REPO=NNTin/emeet-pixyd
EMEET_BRANCH=master
EMEET_PIN_WORKFLOW=.github/workflows/emeet-pixyd-pin.yml
EMEET_UPSTREAM_REPO=LarsArtmann/emeet-pixyd

WORKFLOW=.github/workflows/images.yml
# The jobs that build the images of each OS, since pi-forge#47.
BUILD_WORKFLOW=.github/workflows/build-os.yml
# The pins of a commit are read from where that commit has them:
#   - since pi-forge#69, all in PINS, the emeet-pixyd pin as repository,
#     commit and version label; the NixOS flake repeats the commit, because Nix
#     cannot read a flake input from a file;
#   - from pi-forge#46, all in PINS, the emeet-pixyd pin as the version of an
#     EMEET_UPSTREAM_REPO release and the SHA-256 of its ARM64 archive; the
#     flake repeats the version;
#   - before, the NNTin/ao and pi-gen pins are the checkout refs in WORKFLOW,
#     and the emeet-pixyd pin is a pin file with version= and sha256= lines:
#     in os/raspios/ since pi-forge#45, in image/ before. The flake was in
#     nixos/ up to pi-forge#45;
#   - commits before the Raspberry Pi OS EMEET image (pi-forge#15) have no pin
#     file, only the flake, and the first commits have no emeet-pixyd at all.
PINS=shared/pins.json
OLD_EMEET_PINS=(os/raspios/emeet-pixyd.pin image/emeet-pixyd.pin)
FLAKES=(os/nixos/flake.nix nixos/flake.nix)
# The release notes (pi-forge#27): NOTES_DIR/TAG.md, followed by
# NOTES_DIR/common.md, composed by NOTES_SCRIPT. They are only read at commits
# that have the script here: preflight takes the head of main, and
# verify-release composes the body of releases after LAST_LEGACY_RELEASE,
# which are all tagged after the script moved to shared/ (pi-forge#45).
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

# has_file REF PATH: the commit has the file.
has_file() { git cat-file -e "$1:$2" 2>/dev/null; }

# first_file REF PATH...: the first of the paths that the commit has; fails
# if it has none.
first_file() {
	local ref=$1 path
	shift
	for path in "$@"; do
		if has_file "$ref" "$path"; then
			printf '%s\n' "$path"
			return
		fi
	done
	return 1
}

# pins_json REF FILTER: the result of the jq FILTER on PINS at REF; nothing
# for a pin that is missing.
pins_json() {
	file_at "$1" "$PINS" | jq -r "$2 // empty" || die "cannot read $PINS at $1"
}

# workflow_ref REF REPOSITORY: the checkout ref pinned for REPOSITORY in
# images.yml at REF (the `ref:` line after `repository: REPOSITORY`), for
# commits before PINS.
workflow_ref() {
	file_at "$1" "$WORKFLOW" | awk -v repo="$2" '
		$1 == "repository:" && $2 == repo { found = 1; next }
		found && $1 == "ref:" { print $2; exit }
		found && $1 == "-" { exit }'
}

# git_pins_file REF: the file that has the NNTin/ao and pi-gen pins at REF.
git_pins_file() { first_file "$1" "$PINS" "$WORKFLOW"; }

# ao_pin REF, pigen_pin REF: the pinned commit; nothing if REF has none.
ao_pin() { git_pin "$1" ao "$AO_REPO"; }
pigen_pin() { git_pin "$1" pi-gen "$PIGEN_REPO"; }
git_pin() {
	if has_file "$1" "$PINS"; then
		pins_json "$1" ".[\"$2\"].revision"
	else
		workflow_ref "$1" "$3"
	fi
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

# emeet_pin_file REF: the file that has the emeet-pixyd pin at REF; fails if
# REF has none.
emeet_pin_file() { first_file "$1" "$PINS" "${OLD_EMEET_PINS[@]}"; }

# emeet_pin_version REF: the version label of the pinned fork commit, or for a
# commit from before pi-forge#69 the pinned EMEET_UPSTREAM_REPO release;
# nothing if REF has no pin.
emeet_pin_version() { emeet_pin "$1" version version; }
# emeet_pin_commit REF, emeet_pin_repository REF: the pinned commit of the
# fork and its repository; nothing for a commit from before pi-forge#69.
emeet_pin_commit() { emeet_pin "$1" commit ""; }
emeet_pin_repository() { emeet_pin "$1" repository ""; }
# emeet_pin_sha256 REF: the SHA-256 of the pinned release's ARM64 archive, for
# a commit from before pi-forge#69; nothing since.
emeet_pin_sha256() { emeet_pin "$1" linux_arm64_sha256 sha256; }
# emeet_pin REF FIELD KEY: FIELD of the pin in PINS, KEY of an older pin file
# (nothing for an empty KEY: those files have only version= and sha256=).
emeet_pin() {
	local file
	file=$(emeet_pin_file "$1") || return 0
	if [[ "$file" == "$PINS" ]]; then
		pins_json "$1" ".[\"emeet-pixyd\"].$2"
	elif [[ -n "$3" ]]; then
		file_at "$1" "$file" | sed -n "s/^$3=//p"
	fi
}

# flake_file REF: the NixOS flake at REF; fails if REF has none.
flake_file() { first_file "$1" "${FLAKES[@]}"; }

# flake_emeet_input REF: OWNER/REPO/REF of the flake's github: input
# emeet-pixyd, such as NNTin/emeet-pixyd/COMMIT; nothing if REF has no flake
# or the flake has no such input.
flake_emeet_input() {
	local file
	file=$(flake_file "$1") || return 0
	file_at "$1" "$file" | sed -n 's|.*emeet-pixyd\.url *= *"github:\([^"]*\)".*|\1|p'
}

# flake_emeet_version REF: the EMEET_UPSTREAM_REPO release of the flake's
# input, for a commit from before pi-forge#69; nothing otherwise.
flake_emeet_version() {
	local input
	input=$(flake_emeet_input "$1")
	[[ "$input" == "$EMEET_UPSTREAM_REPO/"* ]] && printf '%s\n' "${input#"$EMEET_UPSTREAM_REPO/"}"
	return 0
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

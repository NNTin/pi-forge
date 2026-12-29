#!/usr/bin/env bash
# Tests for the pi-forge-release scripts. No network and no real GitHub state:
# gh and curl are fakes (tests/fake-bin) that serve the v0.3.0 data in
# tests/fixtures/v0.3.0 and refuse every call that could change anything, and
# git runs on a temporary repository.
# Needs: bash, git, jq, python3, coreutils.
# Usage: bash tests/run.sh
set -u

here=$(cd "$(dirname "$0")" && pwd)
scripts=$(cd "$here/../scripts" && pwd)
# The pi-forge checkout this skill is part of: its notes script and common.md.
root=$(cd "$here/../../.." && pwd)
fixtures=$here/fixtures/v0.3.0
PATH="$here/fake-bin:$PATH"
export PATH
export PI_FORGE_REPO=NNTin/pi-forge PI_FORGE_SITE=https://site.test/pi-forge
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid

AO_PIN=1746bc5f95e11ccb17cfc4fc1bb9b6c57bd5d832
PIGEN_PIN=ac7da68984dee90bee0e581a3dd2af067ec824bd
EMEET_SHA256=df582d5b495326f2caea0870bcd4635587435c4f135c0492d92bad9071e4061d
EMEET_COMMIT=4a4352d5c989616d7f0adbeb929539ca438e7e8f
EMEET_LABEL=v0.7.0-721-g4a4352d

tmp_root=$(mktemp -d)
trap 'rm -rf "$tmp_root"' EXIT
passes=0
fails=0
out=
rc=0

ok() { passes=$((passes + 1)); printf 'ok   %s\n' "$1"; }
fail() { fails=$((fails + 1)); printf 'FAIL %s\n' "$1"; printf '%s\n' "$out" | sed 's/^/     /'; }
run() { # SCRIPT ARGS... -> $out, $rc (run inside the test repository)
	local s=$1
	shift
	out=$(cd "$REPO_DIR" && "$scripts/$s" "$@" 2>&1)
	rc=$?
}
expect_rc() { if [[ $rc -eq $1 ]]; then ok "$2 (exit $1)"; else fail "$2: exit $rc, expected $1"; fi; }
has() { if grep -qF -- "$1" <<<"$out"; then ok "$2"; else fail "$2: output lacks: $1"; fi; }
lacks() { if grep -qF -- "$1" <<<"$out"; then fail "$2: output has: $1"; else ok "$2"; fi; }

# ------------------------------------------------------------ test repository
# v0.2.1 -> (#30 website) -> (#31 manifest) = v0.3.0 -> (#45 layout) = OS_COMMIT
#   -> (#46 pins) = PINS_COMMIT -> (#69 fork pin) = FORK_COMMIT -> (#32 skill)
#   -> (#33 notes for v0.3.1) = main -> (notes for v0.4.0) = V040_COMMIT
# and, also on top of main, (#34 pi-gen config) -> (#35 checksums) ->
# (#47 build workflow) = LAYOUT_COMMIT.
# The pins are where pi-forge had them at each time:
#   up to v0.3.0     checkout refs in images.yml, image/emeet-pixyd.pin and
#                    nixos/flake.nix;
#   OS_COMMIT        the same files in os/raspios/ and os/nixos/ (pi-forge#45);
#   PINS_COMMIT      shared/pins.json and os/nixos/flake.nix (pi-forge#46),
#                    with the LarsArtmann/emeet-pixyd release;
#   from FORK_COMMIT the same files with the NNTin/emeet-pixyd commit and its
#                    label (pi-forge#69).
# OS_COMMIT also adds this checkout's release-notes.py and releases/common.md.

REPO_DIR=$tmp_root/repo
git init -q -b main "$REPO_DIR"
write_workflow() { # AO_REF PIGEN_REF
	mkdir -p "$REPO_DIR/.github/workflows"
	cat >"$REPO_DIR/.github/workflows/images.yml" <<-EOF
	jobs:
	  ao:
	    steps:
	      - name: Check out pinned NNTin AO
	        uses: actions/checkout@v7
	        with:
	          repository: NNTin/ao
	          ref: $1
	          path: ao
	  images:
	    steps:
	      - uses: actions/checkout@v7
	      - name: Check out pinned pi-gen
	        uses: actions/checkout@v7
	        with:
	          repository: RPi-Distro/pi-gen
	          ref: $2
	          path: pi-gen
	EOF
}
write_flake() { # DIRECTORY OWNER/REPO/REF
	mkdir -p "$REPO_DIR/$1"
	printf '{\n  inputs = {\n    emeet-pixyd.url = "github:%s";\n  };\n}\n' "$2" >"$REPO_DIR/$1/flake.nix"
}
# write_old_pins PIN_DIRECTORY FLAKE_DIRECTORY: the pins before pi-forge#46.
write_old_pins() {
	write_workflow "$AO_PIN" "$PIGEN_PIN"
	mkdir -p "$REPO_DIR/$1"
	printf '# pin\nversion=v0.7.0\nsha256=%s\n' "$EMEET_SHA256" >"$REPO_DIR/$1/emeet-pixyd.pin"
	write_flake "$2" LarsArtmann/emeet-pixyd/v0.7.0
}
# write_pins: the pins since pi-forge#46. The workflow reads them in a step.
write_pins() {
	# shellcheck disable=SC2016 # a workflow expression, not a shell one
	write_workflow '${{ steps.pins.outputs.revision }}' '${{ steps.pins.outputs.revision }}'
	mkdir -p "$REPO_DIR/shared"
	jq -n --arg ao "$AO_PIN" --arg pigen "$PIGEN_PIN" --arg sha "$EMEET_SHA256" '{
		ao: {revision: $ao}, "pi-gen": {revision: $pigen},
		"emeet-pixyd": {version: "v0.7.0", linux_arm64_sha256: $sha}}' >"$REPO_DIR/shared/pins.json"
	write_flake os/nixos LarsArtmann/emeet-pixyd/v0.7.0
}
# write_fork_pins: the pins since pi-forge#69, a commit of the fork.
write_fork_pins() {
	jq --arg commit "$EMEET_COMMIT" --arg version "$EMEET_LABEL" '.["emeet-pixyd"] =
		{repository: "NNTin/emeet-pixyd", commit: $commit, version: $version}' \
		"$REPO_DIR/shared/pins.json" >"$REPO_DIR/shared/pins.json.new"
	mv "$REPO_DIR/shared/pins.json.new" "$REPO_DIR/shared/pins.json"
	write_flake os/nixos "NNTin/emeet-pixyd/$EMEET_COMMIT"
}
commit_file() { # PATH SUBJECT
	mkdir -p "$(dirname "$REPO_DIR/$1")"
	printf '%s\n' "$2" >>"$REPO_DIR/$1"
	git -C "$REPO_DIR" add -A
	git -C "$REPO_DIR" commit -q -m "$2"
}
# notes_md AO PIGEN EMEET_COMMIT EMEET_LABEL: release notes as the skill's
# template has them.
notes_md() {
	cat <<-EOF
	## Image changes

	- Offer passwordless sudo ([#31](https://github.com/NNTin/pi-forge/pull/31)).

	## Pinned revisions

	- NNTin/ao [\`${1:0:7}\`](https://github.com/NNTin/ao/commit/$1)
	- pi-gen [\`${2:0:7}\`](https://github.com/RPi-Distro/pi-gen/commit/$2)
	- emeet-pixyd [\`$4\`](https://github.com/NNTin/emeet-pixyd/commit/$3)

	## Misc (no image impact)

	- An agent skill ([#32](https://github.com/NNTin/pi-forge/pull/32)).
	EOF
}
commit_notes() { # TAG SUBJECT [TEXT]: writes releases/TAG.md and commits it
	printf '%s\n' "${3:-$(notes_md "$AO_PIN" "$PIGEN_PIN" "$EMEET_COMMIT" "$EMEET_LABEL")}" >"$REPO_DIR/releases/$1.md"
	git -C "$REPO_DIR" add -A
	git -C "$REPO_DIR" commit -q -m "$2"
}
write_old_pins image nixos
commit_file README.md "chore: initial"
git -C "$REPO_DIR" tag -a v0.2.1 -m "pi-forge v0.2.1"
commit_file site/build.py "fix: publish the old Imager URL again (#30)"
commit_file image/create-imager-manifest.py "feat: offer passwordless sudo (#31)"
RELEASE_COMMIT=$(git -C "$REPO_DIR" rev-parse HEAD)
git -C "$REPO_DIR" tag -a v0.3.0 -m "pi-forge v0.3.0"
mkdir -p "$REPO_DIR/os" "$REPO_DIR/shared" "$REPO_DIR/releases"
git -C "$REPO_DIR" mv image os/raspios
git -C "$REPO_DIR" mv nixos os/nixos
git -C "$REPO_DIR" mv os/raspios/create-imager-manifest.py shared/
cp "$root/shared/release-notes.py" "$REPO_DIR/shared/"
cp "$root/releases/common.md" "$REPO_DIR/releases/"
commit_file README.md "refactor: move image/ and nixos/ to os/ and shared/ (#45)"
OS_COMMIT=$(git -C "$REPO_DIR" rev-parse HEAD)
git -C "$REPO_DIR" rm -q os/raspios/emeet-pixyd.pin
write_pins
commit_file README.md "refactor: shared pins (#46)"
PINS_COMMIT=$(git -C "$REPO_DIR" rev-parse HEAD)
write_fork_pins
commit_file README.md "build: emeet-pixyd from the NNTin/emeet-pixyd fork (#69)"
FORK_COMMIT=$(git -C "$REPO_DIR" rev-parse HEAD)
commit_file skills/x/SKILL.md "feat: add an agent skill (#32)"
commit_notes v0.3.1 "docs: release notes for v0.3.1 (#33)"
MAIN=$(git -C "$REPO_DIR" rev-parse HEAD)
commit_notes v0.4.0 "docs: release notes for v0.4.0"
V040_COMMIT=$(git -C "$REPO_DIR" rev-parse HEAD)
git -C "$REPO_DIR" update-ref refs/test/v0.4.0 "$V040_COMMIT"
git -C "$REPO_DIR" reset -q --hard "$MAIN"
commit_file os/raspios/config "feat: a larger root partition (#34)"
commit_file shared/release-checksums.py "fix: sort SHA256SUMS (#35)"
commit_file .github/workflows/build-os.yml "refactor: one build workflow for both OSes (#47)"
LAYOUT_COMMIT=$(git -C "$REPO_DIR" rev-parse HEAD)
git -C "$REPO_DIR" update-ref refs/test/layout "$LAYOUT_COMMIT"
git -C "$REPO_DIR" reset -q --hard "$MAIN"
git -C "$REPO_DIR" update-ref refs/remotes/origin/main "$MAIN"

# commit_on BASE COMMAND...: sets CASE to a commit on top of BASE with what
# COMMAND changes in the work tree; main stays where it is.
commit_on() {
	git -C "$REPO_DIR" reset -q --hard "$1"
	shift
	(cd "$REPO_DIR" && "$@")
	git -C "$REPO_DIR" add -A
	git -C "$REPO_DIR" commit -q -m "test: a case"
	CASE=$(git -C "$REPO_DIR" rev-parse HEAD)
	git -C "$REPO_DIR" reset -q --hard "$MAIN"
}

# compose TAG COMMIT OUT: the body the image workflow composes at COMMIT.
compose() {
	local d
	d=$(mktemp -d "$tmp_root/compose.XXXXXX")
	git -C "$REPO_DIR" archive "$2" releases shared/release-notes.py | tar -x -C "$d"
	python3 "$d/shared/release-notes.py" compose "$d/releases" NNTin/pi-forge "$1" "$2" "$3"
}

# ------------------------------------------------------------ fake GitHub

# Fresh copy of the fixtures for each case, so cases can change them.
new_github() {
	G=$tmp_root/gh.$RANDOM$RANDOM
	mkdir -p "$G/api" "$G/assets" "$G/site"
	cp "$fixtures"/assets/* "$G/assets/"
	cp "$fixtures"/site/* "$G/site/"
	cp "$G/site/pi-forge-combined.rpi-imager-manifest" "$G/site/pi-forge.rpi-imager-manifest"
	cp "$fixtures/api/release.json" "$G/api/repos_NNTin_pi-forge_releases_tags_v0.3.0.json"
	printf '{"sha":"%s"}\n' "$RELEASE_COMMIT" >"$G/api/repos_NNTin_pi-forge_commits_v0.3.0.json"
	set_main "$MAIN"
	printf '[{"ref":"refs/tags/v0.2.1"},{"ref":"refs/tags/v0.3.0"}]\n' >"$G/api/repos_NNTin_pi-forge_git_matching-refs_tags_v.json"
	jq '[{tag_name, name, draft, prerelease}]' "$fixtures/api/release.json" >"$G/api/repos_NNTin_pi-forge_releases_per_page_100.json"
	cp "$fixtures/api/compare-ao.json" "$G/api/repos_NNTin_ao_compare_$AO_PIN...main.json"
	cp "$fixtures/api/compare-pigen.json" "$G/api/repos_RPi-Distro_pi-gen_compare_$PIGEN_PIN...arm64.json"
	cp "$fixtures/api/emeet-latest.json" "$G/api/repos_LarsArtmann_emeet-pixyd_releases_latest.json"
	cp "$fixtures/api/compare-emeet.json" "$G/api/repos_NNTin_emeet-pixyd_compare_$EMEET_COMMIT...master.json"
	cp "$fixtures/api/runs-images.json" "$G/api/run-list-images.yml.json"
	cp "$fixtures/api/runs-pages.json" "$G/api/run-list-pages.yml.json"
	export FAKE_GH_DIR=$G FAKE_CURL_DIR=$G/site FAKE_GH_LOG=$G/calls
	: >"$FAKE_GH_LOG"
	T=v0.3.0
}
# new_github_current: a release after v0.3.0 (v0.4.0), made from the v0.3.0
# data as the workflow now writes it (pi-forge#26): SHA256SUMS with plain
# names and an AO_REVISION line, manifests with image_download_sha256; its
# body is composed from releases/v0.4.0.md at V040_COMMIT (pi-forge#27).
new_github_current() {
	new_github
	T=v0.4.0
	jq '.tag_name = "v0.4.0" | .name = "pi-forge v0.4.0"' "$G/api/repos_NNTin_pi-forge_releases_tags_v0.3.0.json" >"$(REL)"
	rm "$G/api/repos_NNTin_pi-forge_releases_tags_v0.3.0.json"
	tag_at "$V040_COMMIT"
	compose v0.4.0 "$V040_COMMIT" "$G/body.md"
	set_body "$G/body.md"
	local digests m
	digests=$(jq '[.assets[] | {(.name): (.digest | ltrimstr("sha256:"))}] | add' "$(REL)")
	for m in pi-forge.rpi-imager-manifest pi-forge-nixos.rpi-imager-manifest; do
		jq --argjson d "$digests" '.os_list |= map(
			.url |= sub("/v0.3.0/"; "/v0.4.0/") | .name |= sub(" v0.3.0$"; " v0.4.0")
			| .image_download_sha256 = $d[.url | split("/") | last])' "$G/assets/$m" >"$G/m.json"
		mv "$G/m.json" "$G/assets/$m"
	done
	sed -i 's|  \./|  |' "$G/assets/SHA256SUMS"
	printf '%s  AO_REVISION\n' "$(sha256sum "$G/assets/AO_REVISION" | cut -d' ' -f1)" >>"$G/assets/SHA256SUMS"
	reseal pi-forge.rpi-imager-manifest pi-forge-nixos.rpi-imager-manifest
}
tag_at() { printf '{"sha":"%s"}\n' "$1" >"$G/api/repos_NNTin_pi-forge_commits_$T.json"; }
set_body() { jq --rawfile b "$1" '.body = $b' "$(REL)" >"$G/r.json" && mv "$G/r.json" "$(REL)"; }
set_main() { printf '{"sha":"%s","commit":{"committer":{"date":"2026-12-22T09:27:00Z"}}}\n' "$1" >"$G/api/repos_NNTin_pi-forge_commits_main.json"; }
REL() { printf '%s' "$G/api/repos_NNTin_pi-forge_releases_tags_$T.json"; }
edit_release() { jq "$1" "$(REL)" >"$G/r.json" && mv "$G/r.json" "$(REL)"; }
# reseal NAME...: after changing small assets, recompute their SHA256SUMS lines
# and the API digest and size of them and of SHA256SUMS, as GitHub would.
reseal() {
	local n h
	for n in "$@"; do
		h=$(sha256sum "$G/assets/$n" | cut -d' ' -f1)
		sed -i "s|^[0-9a-f]*  \(\./\)\{0,1\}$n\$|$h  $n|" "$G/assets/SHA256SUMS"
	done
	for n in "$@" SHA256SUMS; do
		h=$(sha256sum "$G/assets/$n" | cut -d' ' -f1)
		edit_release "(.assets[] | select(.name == \"$n\")) |= (.digest = \"sha256:$h\" | .size = $(stat -c %s "$G/assets/$n"))"
	done
}
edit_manifest() { # NAME JQ
	jq "$2" "$G/assets/$1" >"$G/m.json" && mv "$G/m.json" "$G/assets/$1"
	reseal "$1"
}
read_only_calls() {
	if grep -vE '^(api (--paginate )?repos/[^ ]+|run list .*|release (download|view) .*|curl .*)$' "$FAKE_GH_LOG" ||
		grep -E -- ' (-X|--method|-f|-F|--field|--raw-field|--input)( |$)' "$FAKE_GH_LOG"; then
		out=$(cat "$FAKE_GH_LOG")
		fail "$1: a call that is not read-only"
	else
		ok "$1: only read-only calls"
	fi
}

# ------------------------------------------------------------ verify-release

new_github
run verify-release v0.3.0 "$RELEASE_COMMIT"
expect_rc 0 "verify-release: v0.3.0 passes"
has "ok    the 10 expected assets, no others" "verify-release: asset set"
has 'ok    SHA256SUMS pi-forge-nixos-ao-rpi3.img.xz = API digest' "verify-release: ./ names are normalised"
has "format: up to v0.3.0, before pi-forge#26" "verify-release: v0.3.0 is checked in its own format"
has "note  AO_REVISION is not in SHA256SUMS (up to v0.3.0, pi-forge#26)" "verify-release: AO_REVISION note"
has "note  manifests up to v0.3.0 carry no image_download_sha256" "verify-release: download hash note"
has 'ok    pi-forge-nixos.rpi-imager-manifest: "pi-forge NixOS AO (Raspberry Pi 4) v0.3.0" -> v0.3.0/pi-forge-nixos-ao-rpi4.img.xz, size matches, passwordless_sudo' "verify-release: v0.3.0 entries without a download hash"
has "ok    AO_REVISION $AO_PIN equals the NNTin/ao pin" "verify-release: AO_REVISION vs the pin in v0.3.0's images.yml"
has "published: 2026-12-22 11:39 CET" "verify-release: time in Europe/Berlin"
has 'ok    every image is listed once in the manifests' "verify-release: manifests cover the images"
has "note  the body is not compared: notes up to v0.3.0 were edited by hand after publishing (pi-forge#27)" "verify-release: v0.3.0 body note"
if grep -q 'img\.xz' <(grep '^release download' "$FAKE_GH_LOG"); then fail "verify-release: downloaded an image"; else ok "verify-release: downloads no image"; fi
read_only_calls verify-release
first=$out
run verify-release v0.3.0 "$RELEASE_COMMIT"
if [[ "$out" == "$first" ]]; then ok "verify-release: output is deterministic (for diffing before/after the notes edit)"; else fail "verify-release: output differs between runs"; fi

new_github
edit_release '.prerelease = false'
run verify-release v0.3.0
expect_rc 1 "verify-release: not a prerelease"
has "FAIL  not marked as a prerelease" "verify-release: reports the prerelease flag"

new_github
edit_release '.draft = true | .name = "v0.3.0"'
run verify-release v0.3.0
expect_rc 1 "verify-release: draft with the wrong name"
has 'FAIL  it is a draft' "verify-release: reports a draft"
has 'FAIL  name is not "pi-forge v0.3.0"' "verify-release: reports the name"

new_github
edit_release '(.assets[] | select(.name == "pi-forge-nixos-emeet-rpi4.img.xz") | .digest) = "sha256:'"$(printf '0%.0s' {1..64})"'"'
run verify-release v0.3.0
expect_rc 1 "verify-release: image digest differs from SHA256SUMS"
has "FAIL  SHA256SUMS pi-forge-nixos-emeet-rpi4.img.xz is ea6dfbb" "verify-release: names the image"

new_github
edit_release 'del(.assets[] | select(.name == "pi-forge-emeet.img.xz"))'
run verify-release v0.3.0
expect_rc 1 "verify-release: missing asset"
has "missing: pi-forge-emeet.img.xz; unexpected: none" "verify-release: names the missing asset"
has "FAIL  SHA256SUMS lists pi-forge-emeet.img.xz, which is not an asset" "verify-release: SHA256SUMS lists a missing asset"

new_github
printf '%s\n' d0840767a9c52bdb46552341c6acfc6665e6530a >"$G/assets/AO_REVISION"
reseal AO_REVISION
run verify-release v0.3.0
expect_rc 1 "verify-release: AO_REVISION is not the pin"
has "FAIL  AO_REVISION is d0840767a9c52bdb46552341c6acfc6665e6530a, the NNTin/ao pin at v0.3.0 is $AO_PIN" "verify-release: reports both revisions"

new_github
printf 'tampered\n' >"$G/assets/AO_REVISION"
run verify-release v0.3.0
expect_rc 1 "verify-release: AO_REVISION does not match its API digest"
has "FAIL  AO_REVISION does not match its API digest" "verify-release: reports the AO_REVISION digest"

new_github
edit_manifest pi-forge.rpi-imager-manifest '.os_list[0].url |= sub("/v0.3.0/"; "/v0.2.1/")'
run verify-release v0.3.0
expect_rc 1 "verify-release: manifest points at another tag"
has 'FAIL  pi-forge.rpi-imager-manifest: "pi-forge AO v0.3.0" points at https://github.com/NNTin/pi-forge/releases/download/v0.2.1/pi-forge-ao.img.xz' "verify-release: names the entry"
lacks "FAIL  SHA256SUMS" "verify-release: resealed SHA256SUMS still matches"

new_github
edit_manifest pi-forge-nixos.rpi-imager-manifest 'del(.os_list[2].capabilities) | .os_list[3].image_download_size = 1'
run verify-release v0.3.0
expect_rc 1 "verify-release: capability and size"
has '"pi-forge NixOS EMEET (Raspberry Pi 3 Model B) v0.3.0" lacks the passwordless_sudo capability' "verify-release: missing passwordless_sudo"
has 'image_download_size 1, asset size 1535928920' "verify-release: size mismatch"

new_github
run verify-release v0.3.0 "$MAIN"
expect_rc 1 "verify-release: tag is not at the given commit"
has "FAIL  v0.3.0 points at $RELEASE_COMMIT" "verify-release: reports the tagged commit"

new_github
run verify-release v9.9.9
expect_rc 2 "verify-release: no such release"

new_github
sed -i 's|  \./pi-forge-nixos-ao-rpi3|  ././pi-forge-nixos-ao-rpi3|' "$G/assets/SHA256SUMS"
reseal
run verify-release v0.3.0
expect_rc 1 "verify-release: v0.3.0 takes one ./ only"
has 'FAIL  SHA256SUMS: not "<sha256>  <asset name>": ffa6c179b7dcca10a3f75d504e9b551e91817fb20d9e50ce36ae6b6f261a82cf  ././pi-forge-nixos-ao-rpi3.img.xz' "verify-release: names the line"
has "FAIL  SHA256SUMS does not list pi-forge-nixos-ao-rpi3.img.xz" "verify-release: the image is then unlisted"

new_github
edit_manifest pi-forge-nixos.rpi-imager-manifest '.os_list[0].image_download_sha256 = "'"$(printf '0%.0s' {1..64})"'"'
run verify-release v0.3.0
expect_rc 1 "verify-release: v0.3.0 checks a download hash that is there"
has 'FAIL  pi-forge-nixos.rpi-imager-manifest: "pi-forge NixOS AO (Raspberry Pi 3 Model B) v0.3.0" image_download_sha256 0000' "verify-release: v0.3.0 wrong download hash"

# A release after v0.3.0, in the format of pi-forge#26.

new_github_current
run verify-release v0.4.0 "$V040_COMMIT"
expect_rc 0 "verify-release: a release after v0.3.0 passes"
has "ok    the body equals the body composed from releases/v0.4.0.md at the tagged commit" "verify-release: body = composed body"
has "format: after v0.3.0 (pi-forge#26)" "verify-release: current format"
has "ok    SHA256SUMS AO_REVISION = API digest" "verify-release: AO_REVISION is in SHA256SUMS"
has 'ok    pi-forge.rpi-imager-manifest: "pi-forge AO v0.4.0" -> v0.4.0/pi-forge-ao.img.xz, size and download hash match, passwordless_sudo' "verify-release: download hash = API digest"
has 'ok    every image is listed once in the manifests' "verify-release: current manifests cover the images"
lacks "note" "verify-release: no notes for the current format"
read_only_calls "verify-release v0.4.0"

new_github_current
sed -i 's|  pi-forge-nixos-ao-rpi3|  ./pi-forge-nixos-ao-rpi3|' "$G/assets/SHA256SUMS"
reseal
run verify-release v0.4.0
expect_rc 1 "verify-release: ./ names after v0.3.0"
has 'FAIL  SHA256SUMS: not "<sha256>  <asset name>": ffa6c179b7dcca10a3f75d504e9b551e91817fb20d9e50ce36ae6b6f261a82cf  ./pi-forge-nixos-ao-rpi3.img.xz' "verify-release: rejects ./"
has "FAIL  SHA256SUMS does not list pi-forge-nixos-ao-rpi3.img.xz" "verify-release: and reports the image unlisted"

new_github_current
sed -i 's|  pi-forge-ao.img.xz| *pi-forge-ao.img.xz|' "$G/assets/SHA256SUMS"
reseal
run verify-release v0.4.0
expect_rc 1 "verify-release: binary marker after v0.3.0"
has 'FAIL  SHA256SUMS: not "<sha256>  <asset name>": c3c5dd626c3c0a770702f0394b47c6714c3a0a15edae42e2ad5b86fc331e8498 *pi-forge-ao.img.xz' "verify-release: rejects *"

new_github_current
sed -i '/  AO_REVISION$/d' "$G/assets/SHA256SUMS"
reseal
run verify-release v0.4.0
expect_rc 1 "verify-release: AO_REVISION missing from SHA256SUMS after v0.3.0"
has "FAIL  SHA256SUMS does not list AO_REVISION" "verify-release: reports AO_REVISION unlisted"
lacks "note  AO_REVISION" "verify-release: no legacy note"

new_github_current
printf '%s  SHA256SUMS\n' "$(printf '0%.0s' {1..64})" >>"$G/assets/SHA256SUMS"
reseal
run verify-release v0.4.0
expect_rc 1 "verify-release: SHA256SUMS lists itself"
has "FAIL  SHA256SUMS lists SHA256SUMS, which is not an asset" "verify-release: reports the self line"

new_github_current
edit_manifest pi-forge-nixos.rpi-imager-manifest 'del(.os_list[1].image_download_sha256) | .os_list[2].image_download_sha256 = null | .os_list[3].image_download_sha256 = "'"$(printf '0%.0s' {1..64})"'"'
run verify-release v0.4.0
expect_rc 1 "verify-release: download hashes after v0.3.0"
has 'FAIL  pi-forge-nixos.rpi-imager-manifest: "pi-forge NixOS AO (Raspberry Pi 4) v0.4.0" has no image_download_sha256' "verify-release: missing download hash"
has 'FAIL  pi-forge-nixos.rpi-imager-manifest: "pi-forge NixOS EMEET (Raspberry Pi 3 Model B) v0.4.0" image_download_sha256 invalid, API digest 165ea19' "verify-release: null download hash"
has 'FAIL  pi-forge-nixos.rpi-imager-manifest: "pi-forge NixOS EMEET (Raspberry Pi 4) v0.4.0" image_download_sha256 0000' "verify-release: wrong download hash"
lacks "note" "verify-release: no legacy note after v0.3.0"

# The body of a release after v0.3.0 (pi-forge#27).

new_github_current
sed -e 's/$/\r/' "$G/body.md" | head -c -2 >"$G/crlf.md"
set_body "$G/crlf.md"
run verify-release v0.4.0
expect_rc 0 "verify-release: CRLF and no final newline in the body"

new_github_current
edit_release '.body |= sub("Offer passwordless sudo"; "Offer sudo")'
run verify-release v0.4.0
expect_rc 1 "verify-release: the body was changed"
has "FAIL  the body differs from the body composed from releases/v0.4.0.md at the tagged commit:" "verify-release: reports the body"
has "      -- Offer passwordless sudo" "verify-release: shows the composed line"
has "      +- Offer sudo" "verify-release: shows the published line"

new_github_current
edit_release '.body = null'
run verify-release v0.4.0
expect_rc 1 "verify-release: an empty body"
has "FAIL  the body differs" "verify-release: reports the empty body"

new_github_current
tag_at "$PINS_COMMIT"
run verify-release v0.4.0
expect_rc 1 "verify-release: no notes at the tagged commit"
has "FAIL  cannot compose the body at the tagged commit: no release notes for v0.4.0: releases/v0.4.0.md does not exist at this commit" "verify-release: names the missing notes"
has "ok    AO_REVISION $AO_PIN equals the NNTin/ao pin" "verify-release: AO_REVISION vs the pin in pins.json"

# A commit from before the notes script was in shared/ (pi-forge#45).
new_github_current
tag_at "$RELEASE_COMMIT"
run verify-release v0.4.0
expect_rc 1 "verify-release: no notes script at the tagged commit"
has "FAIL  no releases/ or shared/release-notes.py at the tagged commit, cannot compose the body" "verify-release: names the missing notes script"
has "ok    AO_REVISION $AO_PIN equals the NNTin/ao pin" "verify-release: AO_REVISION vs the pin in an old images.yml"

new_github_current
edit_release '.body |= sub("Offer passwordless sudo"; "Offer sudo")'
jq -j .body "$(REL)" >"$G/corrected.md"
run verify-release v0.4.0 --body "$G/corrected.md"
expect_rc 0 "verify-release: --body after a correction"
has "ok    the body equals $G/corrected.md" "verify-release: names the file"
run verify-release v0.4.0 "$V040_COMMIT" --body "$G/body.md"
expect_rc 1 "verify-release: --body that differs"
run verify-release v0.4.0 --body "$G/missing.md"
expect_rc 2 "verify-release: --body without a file"
run verify-release v0.4.0 --notes x
expect_rc 2 "verify-release: unknown option"

# ------------------------------------------------------------ pins
# The pins are read from where each commit has them.

new_github
run pins
expect_rc 0 "pins: origin/main, with the fork pin in shared/pins.json"
has "Pins at origin/main (${MAIN:0:7})" "pins: the default commit is origin/main"
has "NNTin/ao: ${AO_PIN:0:7} ($AO_PIN)" "pins: NNTin/ao pin from pins.json"
has "NNTin/ao main: ahead, 1 ahead, 0 behind" "pins: NNTin/ao comparison"
has "d084076 2026-12-21 feat(nntin): run the AO host without a persistent volume" "pins: lists the newer AO commit"
has "pi-gen: ${PIGEN_PIN:0:7} ($PIGEN_PIN)" "pins: pi-gen pin from pins.json"
has "RPi-Distro/pi-gen arm64: identical, 0 ahead, 0 behind" "pins: pi-gen comparison"
has "emeet-pixyd version: $EMEET_LABEL" "pins: the emeet-pixyd label from pins.json"
has "ok    shared/pins.json and os/nixos/flake.nix both use NNTin/emeet-pixyd ${EMEET_COMMIT:0:7}" "pins: pins.json matches the flake"
has "emeet-pixyd: ${EMEET_COMMIT:0:7} ($EMEET_COMMIT)" "pins: the emeet-pixyd commit"
has "https://github.com/NNTin/emeet-pixyd/commit/$EMEET_COMMIT" "pins: links the fork commit"
has "NNTin/emeet-pixyd master: ahead, 1 ahead, 0 behind" "pins: compares with the fork's master"
has "5b5463e 2026-12-28 fix(stream): a newer commit of the fork" "pins: lists the newer fork commit"
has "A bump is a run of .github/workflows/emeet-pixyd-pin.yml" "pins: names the workflow of a bump"
has "it opens the pull request that changes shared/pins.json, os/nixos/flake.nix and its flake.lock." "pins: names the files of a bump"
lacks "LarsArtmann" "pins: no upstream release for the fork pin"
lacks "latest release" "pins: no release lookup for the fork pin"
read_only_calls pins
if grep -q 'LarsArtmann' "$FAKE_GH_LOG"; then out=$(cat "$FAKE_GH_LOG"); fail "pins: asked upstream for the fork pin"; else ok "pins: asks only the fork"; fi

# The release pins of pi-forge#46 and before.
new_github
run pins "$PINS_COMMIT"
expect_rc 0 "pins: pi-forge#46, with the release pin in shared/pins.json"
has "emeet-pixyd: v0.7.0 (sha256 $EMEET_SHA256)" "pins: emeet-pixyd release pin from pins.json"
has "ok    shared/pins.json and os/nixos/flake.nix both use v0.7.0" "pins: pins.json matches the flake"
has "https://github.com/LarsArtmann/emeet-pixyd/releases/tag/v0.7.0" "pins: links the release"
has "latest release: v0.7.0, published 2026-12-14 (the pin)" "pins: emeet latest release"
has "note  this commit is from before pi-forge#69: since then the images build a commit of NNTin/emeet-pixyd" "pins: says the images now build the fork"
release_pins=$out

# pins_like_release COMMIT NAME: the pins of an older layout are the same pins.
pins_like_release() {
	run pins "$1"
	expect_rc 0 "pins: $2"
	if [[ "$(sed 1d <<<"$out")" == "$(sed -e 1d -e "s|ok    shared/pins.json and os/nixos/flake.nix|$3|" <<<"$release_pins")" ]]; then
		ok "pins: $2 shows the pins as pi-forge#46 does"
	else
		fail "pins: $2 differs from pi-forge#46 beyond the file names"
	fi
}
new_github
pins_like_release v0.3.0 "v0.3.0, with image/ and nixos/" "ok    image/emeet-pixyd.pin and nixos/flake.nix"
has "ok    image/emeet-pixyd.pin and nixos/flake.nix both use v0.7.0" "pins: the pin file in image/ matches the flake in nixos/"
pins_like_release "$OS_COMMIT" "pi-forge#45, with os/raspios/ and os/nixos/" "ok    os/raspios/emeet-pixyd.pin and os/nixos/flake.nix"
has "ok    os/raspios/emeet-pixyd.pin and os/nixos/flake.nix both use v0.7.0" "pins: the pin file in os/raspios/ matches the flake"

new_github
jq '.tag_name = "v0.8.0"' "$fixtures/api/emeet-latest.json" >"$G/api/repos_LarsArtmann_emeet-pixyd_releases_latest.json"
run pins "$PINS_COMMIT"
expect_rc 0 "pins: newer emeet-pixyd release"
has "latest release: v0.8.0" "pins: shows the newer release"
has "https://github.com/LarsArtmann/emeet-pixyd/releases/tag/v0.8.0" "pins: links the newer release"

# The emeet-pixyd pin and the flake differ, in each layout.
new_github
commit_on "$MAIN" sed -i "s|/$EMEET_COMMIT\"|/$AO_PIN\"|" os/nixos/flake.nix
run pins "$CASE"
expect_rc 1 "pins: the fork commit in pins.json and the flake differ"
has "FAIL  shared/pins.json has NNTin/emeet-pixyd/$EMEET_COMMIT, os/nixos/flake.nix has NNTin/emeet-pixyd/$AO_PIN; they must match" "pins: reports the mismatch with pins.json"
commit_on "$MAIN" sed -i "s|NNTin/emeet-pixyd/|LarsArtmann/emeet-pixyd/|" os/nixos/flake.nix
run pins "$CASE"
expect_rc 1 "pins: the flake names upstream"
has "os/nixos/flake.nix has LarsArtmann/emeet-pixyd/$EMEET_COMMIT; they must match" "pins: reports the upstream flake input"
commit_on "$PINS_COMMIT" sed -i 's|/v0.7.0"|/v0.6.0"|' os/nixos/flake.nix
run pins "$CASE"
expect_rc 1 "pins: the release pin in pins.json and the flake differ"
has "FAIL  shared/pins.json has v0.7.0, os/nixos/flake.nix has v0.6.0; they must match" "pins: reports the release mismatch with pins.json"
commit_on "$OS_COMMIT" sed -i 's|^version=.*|version=v0.6.0|' os/raspios/emeet-pixyd.pin
run pins "$CASE"
expect_rc 1 "pins: the pin file in os/raspios/ and the flake differ"
has "FAIL  os/raspios/emeet-pixyd.pin has v0.6.0, os/nixos/flake.nix has v0.7.0; they must match" "pins: reports the mismatch in os/"
commit_on v0.3.0 sed -i 's|/v0.7.0"|/v0.6.0"|' nixos/flake.nix
run pins "$CASE"
expect_rc 1 "pins: the pin file in image/ and the flake differ"
has "FAIL  image/emeet-pixyd.pin has v0.7.0, nixos/flake.nix has v0.6.0; they must match" "pins: reports the mismatch in image/"
commit_on "$MAIN" git rm -q os/nixos/flake.nix
run pins "$CASE"
expect_rc 1 "pins: pins.json without a flake"
has "FAIL  shared/pins.json has NNTin/emeet-pixyd/$EMEET_COMMIT, the NixOS flake has nothing; they must match" "pins: reports the missing flake"
commit_on "$PINS_COMMIT" git rm -q os/nixos/flake.nix
run pins "$CASE"
expect_rc 1 "pins: a release pin without a flake"
has "FAIL  shared/pins.json has v0.7.0, the NixOS flake has nothing; they must match" "pins: reports the missing flake of a release pin"

# Commits from before the EMEET images.
new_github
commit_on v0.2.1 git rm -q image/emeet-pixyd.pin
flake_only=$CASE
run pins "$flake_only"
expect_rc 0 "pins: a commit from before the Raspberry Pi OS EMEET image"
has "NNTin/ao: ${AO_PIN:0:7} ($AO_PIN)" "pins: its NNTin/ao pin"
has "emeet-pixyd: v0.7.0" "pins: its emeet-pixyd version, from the flake"
has "note  only nixos/flake.nix pins emeet-pixyd at this commit, which has no Raspberry Pi OS EMEET image" "pins: says only the flake pins it"
has "latest release: v0.7.0, published 2026-12-14 (the pin)" "pins: still compares with the latest release"
lacks "FAIL" "pins: no failure without a pin file"
commit_on "$flake_only" git rm -q nixos/flake.nix
run pins "$CASE"
expect_rc 0 "pins: a commit from before the EMEET images"
has "pi-gen: ${PIGEN_PIN:0:7} ($PIGEN_PIN)" "pins: its pi-gen pin"
has "note  emeet-pixyd: not pinned at this commit, which has no EMEET image" "pins: says emeet-pixyd is not pinned"
lacks "latest release" "pins: no emeet-pixyd comparison without a pin"

# A missing or unreadable pin.
new_github
commit_on "$MAIN" sed -i 's|"ao"|"a0"|' shared/pins.json
run pins "$CASE"
expect_rc 1 "pins: pins.json without the NNTin/ao pin"
has "FAIL  NNTin/ao: no pin for NNTin/ao in shared/pins.json" "pins: names pins.json"
has "RPi-Distro/pi-gen arm64: identical" "pins: still compares the other pins"
commit_on "$MAIN" sed -i 's|"repository": "NNTin/emeet-pixyd"|"repository": "LarsArtmann/emeet-pixyd"|' shared/pins.json
run pins "$CASE"
expect_rc 1 "pins: a fork pin of another repository"
has "FAIL  emeet-pixyd: shared/pins.json pins it from LarsArtmann/emeet-pixyd, not NNTin/emeet-pixyd" "pins: reports the repository"
commit_on "$MAIN" sed -i 's|"version"|"label"|' shared/pins.json
run pins "$CASE"
expect_rc 1 "pins: a fork pin without its label"
has "FAIL  emeet-pixyd: shared/pins.json lacks the version label of $EMEET_COMMIT" "pins: reports the missing label"
commit_on "$PINS_COMMIT" sed -i 's|"linux_arm64_sha256"|"sha256"|' shared/pins.json
run pins "$CASE"
expect_rc 1 "pins: pins.json without the emeet-pixyd SHA-256"
has "FAIL  emeet-pixyd: shared/pins.json lacks the version or the SHA-256" "pins: reports the incomplete emeet-pixyd pin"
commit_on v0.3.0 sed -i '/repository: RPi-Distro/,/ref:/s|ref: .*|path: pi-gen|' .github/workflows/images.yml
run pins "$CASE"
expect_rc 1 "pins: an old workflow without the pi-gen ref"
has "FAIL  pi-gen: no pin for RPi-Distro/pi-gen in .github/workflows/images.yml" "pins: names images.yml"
commit_on "$MAIN" sh -c 'echo "not JSON" >shared/pins.json'
run pins "$CASE"
expect_rc 2 "pins: pins.json that is not JSON"
has "pins: cannot read shared/pins.json at $CASE" "pins: reports the unreadable file"
run pins no-such-commit
expect_rc 2 "pins: unknown commit"

# The readers also read the real pins of this repository: the fork commit
# with its label, the same commit in flake.nix, and no release SHA-256.
real=$(cd "$here" && git rev-parse --show-toplevel 2>/dev/null) || real=
if [[ -n "$real" && -f "$real/shared/pins.json" ]]; then
	# shellcheck source-path=SCRIPTDIR source=../scripts/common.sh
	out=$(cd "$real" && . "$scripts/common.sh" && ao_pin HEAD && pigen_pin HEAD && emeet_pin_repository HEAD &&
		emeet_pin_commit HEAD && emeet_pin_version HEAD && flake_emeet_input HEAD && echo "sha256=$(emeet_pin_sha256 HEAD)")
	if [[ $(sed -n 1,2p <<<"$out" | grep -cE '^[0-9a-f]{40}$') -eq 2 && $(sed -n 3p <<<"$out") == NNTin/emeet-pixyd &&
		$(sed -n 4p <<<"$out") =~ ^[0-9a-f]{40}$ && $(sed -n 5p <<<"$out") == v* &&
		$(sed -n 6p <<<"$out") == "NNTin/emeet-pixyd/$(sed -n 4p <<<"$out")" && $(sed -n 7p <<<"$out") == "sha256=" ]]; then
		ok "pins: reads this repository's pins and flake.nix"
	else
		fail "pins: cannot read this repository's pins"
	fi
fi

# ------------------------------------------------------------ changes

run changes v0.2.1 v0.3.0
expect_rc 0 "changes: v0.2.1..v0.3.0 has an image change"
has "fix: publish the old Imager URL again (#30)  [hint: misc]" "changes: website change is misc"
has "feat: offer passwordless sudo (#31)  [hint: image]" "changes: manifest change is image"
has "https://github.com/NNTin/pi-forge/pull/31" "changes: PR link"
has "    image/create-imager-manifest.py" "changes: changed paths"
has "2 change(s) since v0.2.1, 1 with image paths." "changes: summary"
if [[ "$(grep -n '(#30)' <<<"$out" | cut -d: -f1)" -lt "$(grep -n '(#31)' <<<"$out" | cut -d: -f1)" ]]; then ok "changes: oldest first"; else fail "changes: order"; fi

run changes "$FORK_COMMIT"
expect_rc 3 "changes: only misc since the fork pin"
has "2 change(s) since $FORK_COMMIT, 0 with image paths." "changes: counts the misc changes"
has "no release is warranted" "changes: says no release is warranted"

run changes v0.3.0 "$LAYOUT_COMMIT"
expect_rc 0 "changes: v0.3.0..LAYOUT_COMMIT has image changes"
has "refactor: shared pins (#46)  [hint: image]" "changes: shared/pins.json change is image"
has "build: emeet-pixyd from the NNTin/emeet-pixyd fork (#69)  [hint: image]" "changes: the fork pin is image"
has "feat: a larger root partition (#34)  [hint: image]" "changes: os/ change is image"
has "fix: sort SHA256SUMS (#35)  [hint: image]" "changes: shared/ change is image"
has "refactor: one build workflow for both OSes (#47)  [hint: image]" "changes: build-os.yml change is image"
has "8 change(s) since v0.3.0, 6 with image paths." "changes: summary in the os/ and shared/ layout"

run changes v0.0.1
expect_rc 2 "changes: unknown tag"

# ------------------------------------------------------------ preflight

new_github
run preflight v0.3.1 origin/main
expect_rc 0 "preflight: v0.3.1 at main"
has "previous tag: v0.3.0" "preflight: previous tag"
has "ok    releases/v0.3.1.md is valid at the commit" "preflight: the notes are valid"
has "ok    releases/v0.3.1.md links the NNTin/ao pin" "preflight: AO pin in the notes"
has "ok    releases/v0.3.1.md links the pi-gen pin" "preflight: pi-gen pin in the notes"
has "ok    releases/v0.3.1.md links the emeet-pixyd pin" "preflight: emeet-pixyd pin in the notes"
has "it is the head of main on GitHub (2026-12-22 10:27 CET)" "preflight: main's time in Europe/Berlin"
read_only_calls preflight

new_github
run preflight v0.3.0 origin/main
expect_rc 1 "preflight: existing tag and release"
has "FAIL  tag v0.3.0 already exists on GitHub" "preflight: existing tag"
has "FAIL  a release for v0.3.0 already exists" "preflight: existing release"

new_github
jq '. + [{"tag_name":"v0.4.0","name":"pi-forge v0.4.0","draft":true,"prerelease":true}]' \
	"$G/api/repos_NNTin_pi-forge_releases_per_page_100.json" >"$G/x" && mv "$G/x" "$G/api/repos_NNTin_pi-forge_releases_per_page_100.json"
run preflight v0.4.0 origin/main
expect_rc 1 "preflight: a draft release without a tag"
has "a release for v0.4.0 already exists: pi-forge v0.4.0 draft=true" "preflight: reports the draft"

new_github
run preflight v0.3.2 origin/main
expect_rc 1 "preflight: no notes for the tag"
has "FAIL  no release notes for v0.3.2: releases/v0.3.2.md does not exist at this commit" "preflight: names the missing notes"

# notes_at_main TEXT: main gets a commit with TEXT as releases/v0.3.1.md.
notes_at_main() {
	commit_notes v0.3.1 "test: other notes" "$1"
	git -C "$REPO_DIR" update-ref refs/remotes/origin/main HEAD
	set_main "$(git -C "$REPO_DIR" rev-parse HEAD)"
}
new_github
emeet_link="[\`$EMEET_LABEL\`](https://github.com/NNTin/emeet-pixyd/commit/$EMEET_COMMIT)"
notes_at_main "$(notes_md d0840767a9c52bdb46552341c6acfc6665e6530a "$PIGEN_PIN" "$EMEET_COMMIT" v0.7.0)"
run preflight v0.3.1 origin/main
expect_rc 1 "preflight: the notes name other pins"
has "FAIL  releases/v0.3.1.md does not link the NNTin/ao pin: https://github.com/NNTin/ao/commit/$AO_PIN" "preflight: wrong AO pin"
has "ok    releases/v0.3.1.md links the pi-gen pin" "preflight: right pi-gen pin"
has "FAIL  releases/v0.3.1.md does not link the emeet-pixyd pin: $emeet_link" "preflight: the fork commit with another label"
notes_at_main "$(notes_md "$AO_PIN" "$PIGEN_PIN" "$AO_PIN" "$EMEET_LABEL")"
run preflight v0.3.1 origin/main
expect_rc 1 "preflight: the notes link another fork commit"
has "FAIL  releases/v0.3.1.md does not link the emeet-pixyd pin: $emeet_link" "preflight: wrong fork commit"
notes_at_main "$(notes_md "$AO_PIN" "$PIGEN_PIN" "$EMEET_COMMIT" "$EMEET_LABEL" |
	sed "s|^- emeet-pixyd .*|- emeet-pixyd [\`v0.7.0\`](https://github.com/LarsArtmann/emeet-pixyd/releases/tag/v0.7.0)|")"
run preflight v0.3.1 origin/main
expect_rc 1 "preflight: the notes link an upstream release"
has "FAIL  releases/v0.3.1.md does not link the emeet-pixyd pin: $emeet_link" "preflight: an upstream release page is not the pin"
notes_at_main "$(notes_md "$AO_PIN" "$PIGEN_PIN" "$EMEET_COMMIT" "$EMEET_LABEL" | sed '/^## Pinned/,/^## Misc/d')"
run preflight v0.3.1 origin/main
expect_rc 1 "preflight: invalid notes"
has "FAIL  releases/v0.3.1.md: the section '## Pinned revisions' is missing" "preflight: reports the invalid notes"
new_github
git -C "$REPO_DIR" checkout -q "$PINS_COMMIT" -- shared/pins.json
notes_at_main "$(notes_md "$AO_PIN" "$PIGEN_PIN" "$EMEET_COMMIT" "$EMEET_LABEL")"
run preflight v0.3.1 origin/main
expect_rc 1 "preflight: a release commit with the upstream release pin"
has "FAIL  shared/pins.json at the commit has no NNTin/emeet-pixyd commit for emeet-pixyd (pi-forge#69)" "preflight: needs the fork pin"
git -C "$REPO_DIR" reset -q --hard "$MAIN"
git -C "$REPO_DIR" update-ref refs/remotes/origin/main "$MAIN"

new_github
run preflight v0.3 origin/main
expect_rc 1 "preflight: not semver"
run preflight v0.2.2 origin/main
expect_rc 1 "preflight: below the previous tag"
has "FAIL  v0.2.2 is not above the previous tag v0.3.0" "preflight: reports the order"
run preflight v0.3.1 v0.3.0
expect_rc 1 "preflight: commit is not main's head"
set_main "$RELEASE_COMMIT"
run preflight v0.3.1 "$RELEASE_COMMIT"
expect_rc 1 "preflight: local origin/main is stale"
has "(git fetch origin)" "preflight: suggests fetching"

# ------------------------------------------------------------ site-check

new_github
run site-check v0.3.0
expect_rc 0 "site-check: v0.3.0"
has "Image build 51029924039: completed success, started 2026-12-22 11:06 CET" "site-check: build run in Europe/Berlin"
has "ok    Pages run 51036315994 (workflow_run) deployed since the build started" "site-check: finds the Pages run"
has "ok    combined: 6 pi-forge entries, all v0.3.0 with passwordless_sudo" "site-check: combined manifest"
has "ok    old-url: 6 pi-forge entries" "site-check: old manifest URL"
has "other entry Raspberry Pi OS Lite (64-bit)" "site-check: shows the official Lite entry"
has "ok    home page links every image of v0.3.0" "site-check: home page"
has "ok    home page shows no feature table: v0.3.0 has no site/features.json" "site-check: no feature table before pi-forge#28"
lacks "skipped workflow_run" "site-check: no skipped runs since the build, no note"
read_only_calls site-check

new_github
# Only Pages runs from before the build, one of them a successful workflow_run
# deploy of an earlier image run: it must not count.
jq '[.[] | select(.event != "workflow_run" or .createdAt < "2026-12-22T10:39:00Z")] +
	[{"databaseId":1,"event":"workflow_run","status":"completed","conclusion":"success","createdAt":"2026-12-22T10:00:00Z","url":"https://example.invalid/1"}]' \
	"$fixtures/api/runs-pages.json" >"$G/api/run-list-pages.yml.json"
sed -i 's|/v0.3.0/pi-forge-emeet|/v0.2.1/pi-forge-emeet|' "$G/site/pi-forge-combined.rpi-imager-manifest" "$G/site/index.html"
run site-check v0.3.0
expect_rc 1 "site-check: not deployed yet"
has "FAIL  no workflow_run or release Pages run since the build started" "site-check: no Pages run"
lacks "Pages run 1 (workflow_run)" "site-check: ignores a deploy from before the build"
has "FAIL  combined: no entry for v0.3.0/pi-forge-emeet.img.xz" "site-check: stale combined manifest"
has "pi-forge EMEET v0.3.0 https://github.com/NNTin/pi-forge/releases/download/v0.2.1/pi-forge-emeet.img.xz" "site-check: names the stale entry"
lacks "FAIL  old-url" "site-check: old URL checked separately"
has "FAIL  home page lacks v0.3.0 links for: pi-forge-emeet.img.xz" "site-check: stale home page"

# pages_since_build JQ: replaces the Pages runs since the build (the v0.3.0
# deploy) with the array JQ builds; the runs from before it stay.
pages_since_build() {
	jq --argjson new "$(jq -n "$1")" '[.[] | select(.createdAt < "2026-12-22T10:06:57Z")] + $new' \
		"$fixtures/api/runs-pages.json" >"$G/api/run-list-pages.yml.json"
}
pages_run() { # ID EVENT STATUS CONCLUSION CREATED_AT
	printf '{"databaseId":%s,"event":"%s","status":"%s","conclusion":"%s","createdAt":"%s","url":"https://example.invalid/%s"}' "$1" "$2" "$3" "$4" "$5" "$1"
}

new_github
# A release published by hand: the image run's Pages run is skipped and the
# release event deploys.
pages_since_build "[$(pages_run 11 workflow_run completed skipped 2026-12-22T10:39:08Z), $(pages_run 12 release completed success 2026-12-22T10:45:00Z)]"
run site-check v0.3.0
expect_rc 0 "site-check: release published by hand"
has "ok    Pages run 12 (release) deployed since the build started" "site-check: finds the release Pages run"
has "note  1 skipped workflow_run Pages run(s) since the build started" "site-check: counts the skipped run"

new_github
# Skipped runs from pull request image builds before the deploy do not count.
pages_since_build "[$(pages_run 21 workflow_run completed skipped 2026-12-22T10:20:00Z), $(pages_run 22 workflow_run completed skipped 2026-12-22T10:30:00Z), $(pages_run 23 workflow_run completed success 2026-12-22T10:39:08Z)]"
run site-check v0.3.0
expect_rc 0 "site-check: skipped runs before the deploy"
has "ok    Pages run 23 (workflow_run) deployed since the build started" "site-check: skips the skipped runs"
has "note  2 skipped workflow_run Pages run(s) since the build started: pull request, manual or nightly image builds, which is normal (pi-forge#25)" "site-check: says skipped runs are normal"

new_github
pages_since_build "[$(pages_run 31 workflow_run completed failure 2026-12-22T10:39:08Z)]"
run site-check v0.3.0
expect_rc 1 "site-check: Pages run failed"
has "FAIL  Pages run 31 (workflow_run) did not deploy: failure" "site-check: reports the failed run"

new_github
pages_since_build "[$(pages_run 41 workflow_run in_progress '' 2026-12-22T10:39:08Z)]"
run site-check v0.3.0
expect_rc 1 "site-check: Pages run still running"
has "FAIL  Pages run 41 (workflow_run) is in_progress; wait and run site-check again" "site-check: says to wait"

new_github
pages_since_build "[$(pages_run 51 workflow_run completed skipped 2026-12-22T10:39:08Z)]"
run site-check v0.3.0
expect_rc 1 "site-check: only a skipped Pages run"
has "FAIL  no workflow_run or release Pages run since the build started" "site-check: a skipped run does not deploy"
has "note  1 skipped workflow_run Pages run(s)" "site-check: still counts it"

new_github
printf '[]\n' >"$G/api/run-list-images.yml.json"
run site-check v0.3.0
expect_rc 1 "site-check: no build run"
has "FAIL  no image workflow run for the tag push of v0.3.0" "site-check: reports the missing build"

new_github
# The Pages run starts within seconds of the build finishing, before the
# build's last update (pull request review of v0.3.0's 3 s margin).
jq '.[0].updatedAt = "2026-12-22T10:39:30Z"' "$fixtures/api/runs-images.json" >"$G/api/run-list-images.yml.json"
run site-check v0.3.0
expect_rc 0 "site-check: Pages run starts before the build's last update"
has "ok    Pages run 51036315994 (workflow_run) deployed since the build started" "site-check: still finds that Pages run"

# The feature table (pi-forge#28): the home page shows what the tag has in
# site/features.json. The test repository's v0.3.0 has no such file; a copy
# of the repository tags a commit with this checkout's file.
new_github
printf '<table><tr><th scope="row">A feature</th></tr></table>\n' >>"$G/site/index.html"
run site-check v0.3.0
expect_rc 1 "site-check: a feature table the tag does not have"
has "FAIL  home page shows a feature table, but v0.3.0 has no site/features.json" "site-check: reports the stray table"

main_repo=$REPO_DIR
REPO_DIR=$tmp_root/with-features
git clone -q "$main_repo" "$REPO_DIR"
mkdir -p "$REPO_DIR/site"
cp "$root/site/features.json" "$REPO_DIR/site/"
git -C "$REPO_DIR" add -A
git -C "$REPO_DIR" commit -q -m "feat: feature table (#28)"
git -C "$REPO_DIR" tag -f -a v0.3.0 -m "pi-forge v0.3.0" >/dev/null
features=$(jq '[.groups[].features[]] | length' "$root/site/features.json")
# render_features: the table and legend of this checkout's file, in the markup
# of site/src/components/Features.astro (one line, text escaped).
render_features() {
	jq -r '.columns as $columns | "<table><caption>Features</caption><thead><tr><th scope=\"col\">Feature</th>" +
		([$columns[] | "<th scope=\"col\">\(.label | @html)</th>"] | add) + "</tr></thead>" +
		([.groups[] | "<tbody><tr><th scope=\"rowgroup\" colspan=\"5\">\(.title | @html)</th></tr>" +
			([.features[] | . as $row | "<tr><th scope=\"row\">\($row.name | @html)</th>" +
				([$columns[] | "<td><span aria-hidden=\"true\">\($row.cells[.id])</span><span class=\"visually-hidden\">Meaning</span></td>"] | add) +
				"</tr>"] | add) + "</tbody>"] | add) +
		"</table><ul class=\"legend\"><li><span aria-hidden=\"true\">✓</span> Included by default</li></ul>"' \
		"$root/site/features.json"
}

new_github
run site-check v0.3.0
expect_rc 1 "site-check: home page without the tag's feature table"
has "FAIL  home page's feature table is not site/features.json of v0.3.0 (< home page, > v0.3.0):" "site-check: reports the missing table"
has '    > ["Base","SSH with a public key","✓","○","✓","○"]' "site-check: lists the rows the page lacks"

new_github
render_features >>"$G/site/index.html"
run site-check v0.3.0
expect_rc 0 "site-check: home page with the tag's feature table"
has "ok    home page shows the feature table of v0.3.0 ($features features)" "site-check: compares the features"

# Row for row, not only their number: a cell, a feature's name and its group.
for change in \
	's|<th scope="row">LAN-only firewall</th><td><span aria-hidden="true">✓</span>|<th scope="row">LAN-only firewall</th><td><span aria-hidden="true">–</span>|' \
	's|<th scope="row">Passwordless sudo</th>|<th scope="row">Sudo without a password</th>|' \
	's|<tbody><tr><th scope="rowgroup" colspan="5">AO host</th></tr>||'; do
	new_github
	render_features | sed "$change" >>"$G/site/index.html"
	run site-check v0.3.0
	expect_rc 1 "site-check: a table with the tag's number of rows but other content"
	has "FAIL  home page's feature table is not site/features.json of v0.3.0" "site-check: reports the difference"
done
has '    < ["Base","NNTin AO daemon","✓","✓","✓","✓"]' "site-check: shows the row as the page has it"
has '    > ["AO host","NNTin AO daemon","✓","✓","✓","✓"]' "site-check: shows the row as the tag has it"
lacks "emeet-pixyd" "site-check: lists only the rows that differ"

# A file at the tag that is not the feature table's JSON.
for content in 'not JSON' '{"groups": 1}'; do
	printf '%s\n' "$content" >"$REPO_DIR/site/features.json"
	git -C "$REPO_DIR" commit -q -a -m "fix: break the feature table"
	git -C "$REPO_DIR" tag -f -a v0.3.0 -m "pi-forge v0.3.0" >/dev/null
	new_github
	render_features >>"$G/site/index.html"
	run site-check v0.3.0
	expect_rc 1 "site-check: unreadable site/features.json at the tag"
	has "FAIL  cannot read site/features.json of v0.3.0: not the feature table's JSON" "site-check: reports the unreadable file"
	has "1 check(s) failed." "site-check: goes on to its summary"
	lacks "jq: error" "site-check: no raw jq error"
done

git -C "$REPO_DIR" tag -d v0.3.0 >/dev/null
run site-check v0.3.0
expect_rc 1 "site-check: tag not in the checkout"
has "FAIL  tag v0.3.0 is not in this checkout, so its feature table is unknown (git fetch --tags origin)" "site-check: suggests fetching the tag"
REPO_DIR=$main_repo

# ------------------------------------------------------------ documented commands
# Step 9 and the correction of published notes in SKILL.md, as written, with
# TAG, COMMIT, <skill> and /tmp replaced.

skill_md=$here/../SKILL.md
# code_block HEADING N: the Nth sh block below the heading line HEADING.
code_block() {
	awk -v h="$1" -v n="$2" '
		$0 == h { on = 1; next }
		on && /^#+ / { exit }
		on && /^```sh$/ { k++; inside = (k == n); next }
		on && /^```$/ { inside = 0; next }
		inside { print }' "$skill_md"
}
step9=$(code_block "### 9. Verify the release" 1)
fetch=$(code_block "## Correcting the published notes" 1)
correct=$(code_block "## Correcting the published notes" 2)
saved=$(grep -o '/tmp/[^ ]*' <<<"$step9")
if [[ "$step9" == "<skill>/scripts/verify-release TAG COMMIT | tee $saved" ]]; then
	ok "SKILL.md: step 9 saves the verification through tee ($saved)"
else
	out=$step9
	fail "SKILL.md: step 9 is not one verify-release | tee command; update these tests"
fi
if [[ "$(tail -1 <<<"$correct")" == "diff $saved "* ]] && grep -qF -- '--body ' <<<"$correct"; then
	ok "SKILL.md: the correction diffs against step 9's file and verifies with --body"
else
	out=$correct
	fail "SKILL.md: the correction does not diff against $saved or lacks --body"
fi

# run_documented TAG COMMIT COMMANDS: runs the commands like a careful shell
# session, with errexit, nounset and pipefail, in the test repository; /tmp
# is replaced by a fresh directory, $docs_tmp. Sets $out and $rc.
run_documented() {
	docs_tmp=$(mktemp -d "$tmp_root/docs.XXXXXX")
	local cmds
	# Placeholders first, on the documented text only; then /tmp, then the
	# skill path, so no replacement rewrites a path inserted earlier (the
	# checkout itself may live under /tmp).
	cmds=$(sed -e "s|TAG|$1|g" -e "s|COMMIT|$2|g" \
		-e "s|/tmp/|$docs_tmp/|g" -e "s|<skill>|$here/..|g" <<<"$3")
	out=$(cd "$REPO_DIR" && bash -c "set -euo pipefail"$'\n'"$cmds" 2>&1)
	rc=$?
}

new_github_current
run_documented v0.4.0 "$V040_COMMIT" "$step9"
expect_rc 0 "SKILL.md: step 9 runs as documented"
has "ok    the body equals the body composed from releases/v0.4.0.md" "SKILL.md: step 9 compares the body"

# The correction, with the maintainer's edit in between. The fake gh refuses
# `gh release edit`; it is replaced by an edit of the fake release.
export FAKE_REL
FAKE_REL=$(REL)
edit='sed -i "s/Offer passwordless sudo/Offer passwordless sudo in Imager/" /tmp/pi-forge-TAG-notes.md'
# shellcheck disable=SC2016 # expanded in the documented session
fake_edit='fake_release_edit() { jq --rawfile b "$3" ".body = \$b" "$FAKE_REL" >"$FAKE_REL.new"; mv "$FAKE_REL.new" "$FAKE_REL"; }'
correct_run=$(sed -e 's|^gh release edit |fake_release_edit |' -e '$s|$| \|\| true|' <<<"$correct")
if grep -q '^gh release edit ' <<<"$correct" && [[ "$correct_run" == *"fake_release_edit TAG --notes-file /tmp/pi-forge-TAG-notes.md"* ]]; then
	ok "SKILL.md: the correction edits the notes with --notes-file only"
else
	out=$correct
	fail "SKILL.md: the correction's gh release edit changed; update these tests"
fi
run_documented v0.4.0 "$V040_COMMIT" "$step9"$'\n'"$fetch"$'\n'"$edit"$'\n'"$fake_edit"$'\n'"$correct_run"
expect_rc 0 "SKILL.md: the correction runs as documented"
if [[ "$(jq -r .body "$FAKE_REL")" == *"- Offer passwordless sudo in Imager ([#31]"* ]]; then
	ok "SKILL.md: the corrected body is published"
else
	out=$(jq -r .body "$FAKE_REL")
	fail "SKILL.md: the corrected body was not published"
fi
if grep -qF "All checks passed." "$docs_tmp/pi-forge-v0.4.0-verify-after.txt"; then
	ok "SKILL.md: verify-release --body passes after the correction"
else
	out=$(cat "$docs_tmp/pi-forge-v0.4.0-verify-after.txt")
	fail "SKILL.md: verify-release --body fails after the correction"
fi
diff_out=$(sed -n '/^[0-9]/,$p' <<<"$out")
has "< ok    the body equals the body composed from releases/v0.4.0.md at the tagged commit" "SKILL.md: the diff shows the old body check"
has "> ok    the body equals $docs_tmp/pi-forge-v0.4.0-notes.md" "SKILL.md: and the new one"
if [[ $(grep -cvE '^([0-9,]+[acd][0-9,]+|---|[<>] ok    the body equals .*)$' <<<"$diff_out") -eq 0 ]]; then
	ok "SKILL.md: the diff shows only the body check"
else
	out=$diff_out
	fail "SKILL.md: the diff shows more than the body check"
fi

# A failing verify-release inside step 9's tee pipeline must fail the run.
new_github
edit_release '.prerelease = false'
run_documented v0.3.0 "$RELEASE_COMMIT" "$step9"
expect_rc 1 "SKILL.md: a failing verify-release in step 9's pipeline fails the run"
has "FAIL  not marked as a prerelease" "SKILL.md: the failure comes from verify-release"
if [[ -s "$docs_tmp/pi-forge-v0.3.0-verify.txt" ]]; then
	ok "SKILL.md: tee still saved the failing output"
else
	fail "SKILL.md: tee saved nothing"
fi

# ------------------------------------------------------------ fakes refuse writes

new_github
if gh release edit v0.3.0 --notes-file x 2>/dev/null; then fail "fake gh accepted release edit"; else ok "fake gh refuses release edit"; fi
if gh api -X DELETE repos/NNTin/pi-forge/git/refs/tags/v0.3.0 2>/dev/null; then fail "fake gh accepted api -X"; else ok "fake gh refuses api -X"; fi

printf '\n%d passed, %d failed\n' "$passes" "$fails"
[[ $fails -eq 0 ]]

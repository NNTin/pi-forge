#!/usr/bin/env bash
# Tests for the pi-forge-release scripts. No network and no real GitHub state:
# gh and curl are fakes (tests/fake-bin) that serve the v0.3.0 data in
# tests/fixtures/v0.3.0 and refuse every call that could change anything, and
# git runs on a temporary repository.
# Needs: bash, git, jq, coreutils.
# Usage: bash tests/run.sh
set -u

here=$(cd "$(dirname "$0")" && pwd)
scripts=$(cd "$here/../scripts" && pwd)
fixtures=$here/fixtures/v0.3.0
PATH="$here/fake-bin:$PATH"
export PATH
export PI_FORGE_REPO=NNTin/pi-forge PI_FORGE_SITE=https://site.test/pi-forge
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid

AO_PIN=1746bc5f95e11ccb17cfc4fc1bb9b6c57bd5d832
PIGEN_PIN=ac7da68984dee90bee0e581a3dd2af067ec824bd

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
# v0.2.1 -> (#30 website) -> (#31 manifest) = v0.3.0 -> (#32 skill) = main

REPO_DIR=$tmp_root/repo
git init -q -b main "$REPO_DIR"
write_pins() { # AO PIGEN EMEET_PIN_VERSION FLAKE_VERSION
	mkdir -p "$REPO_DIR/.github/workflows" "$REPO_DIR/image" "$REPO_DIR/nixos"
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
	printf '# pin\nversion=%s\nsha256=df582d5b495326f2caea0870bcd4635587435c4f135c0492d92bad9071e4061d\n' "$3" >"$REPO_DIR/image/emeet-pixyd.pin"
	printf '{\n  inputs = {\n    emeet-pixyd.url = "github:LarsArtmann/emeet-pixyd/%s";\n  };\n}\n' "$4" >"$REPO_DIR/nixos/flake.nix"
}
commit_file() { # PATH SUBJECT
	mkdir -p "$(dirname "$REPO_DIR/$1")"
	printf '%s\n' "$2" >>"$REPO_DIR/$1"
	git -C "$REPO_DIR" add -A
	git -C "$REPO_DIR" commit -q -m "$2"
}
write_pins "$AO_PIN" "$PIGEN_PIN" v0.7.0 v0.7.0
commit_file README.md "chore: initial"
git -C "$REPO_DIR" tag -a v0.2.1 -m "pi-forge v0.2.1"
commit_file site/build.py "fix: publish the old Imager URL again (#30)"
commit_file image/create-imager-manifest.py "feat: offer passwordless sudo (#31)"
RELEASE_COMMIT=$(git -C "$REPO_DIR" rev-parse HEAD)
git -C "$REPO_DIR" tag -a v0.3.0 -m "pi-forge v0.3.0"
commit_file skills/x/SKILL.md "feat: add an agent skill (#32)"
MAIN=$(git -C "$REPO_DIR" rev-parse HEAD)
git -C "$REPO_DIR" update-ref refs/remotes/origin/main "$MAIN"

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
	cp "$fixtures/api/runs-images.json" "$G/api/run-list-images.yml.json"
	cp "$fixtures/api/runs-pages.json" "$G/api/run-list-pages.yml.json"
	export FAKE_GH_DIR=$G FAKE_CURL_DIR=$G/site FAKE_GH_LOG=$G/calls
	: >"$FAKE_GH_LOG"
	T=v0.3.0
}
# new_github_current: a release after v0.3.0 (v0.4.0), made from the v0.3.0
# data as the workflow now writes it (pi-forge#26): SHA256SUMS with plain
# names and an AO_REVISION line, manifests with image_download_sha256.
new_github_current() {
	new_github
	T=v0.4.0
	jq '.tag_name = "v0.4.0" | .name = "pi-forge v0.4.0"' "$G/api/repos_NNTin_pi-forge_releases_tags_v0.3.0.json" >"$(REL)"
	rm "$G/api/repos_NNTin_pi-forge_releases_tags_v0.3.0.json"
	printf '{"sha":"%s"}\n' "$RELEASE_COMMIT" >"$G/api/repos_NNTin_pi-forge_commits_v0.4.0.json"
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
	if grep -vE '^(api (--paginate )?repos/[^ ]+|run list .*|release download .*|curl .*)$' "$FAKE_GH_LOG" ||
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
has "ok    AO_REVISION $AO_PIN equals the NNTin/ao pin" "verify-release: AO_REVISION vs pin"
has "published: 2026-12-22 11:39 CET" "verify-release: time in Europe/Berlin"
has 'ok    every image is listed once in the manifests' "verify-release: manifests cover the images"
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
run verify-release v0.4.0 "$RELEASE_COMMIT"
expect_rc 0 "verify-release: a release after v0.3.0 passes"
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

# ------------------------------------------------------------ pins

new_github
run pins v0.3.0
expect_rc 0 "pins: v0.3.0"
has "NNTin/ao main: ahead, 1 ahead, 0 behind" "pins: NNTin/ao comparison"
has "d084076 2026-12-21 feat(nntin): run the AO host without a persistent volume" "pins: lists the newer AO commit"
has "RPi-Distro/pi-gen arm64: identical, 0 ahead, 0 behind" "pins: pi-gen comparison"
has "ok    image/emeet-pixyd.pin and nixos/flake.nix both use v0.7.0" "pins: emeet pin matches the flake"
has "latest release: v0.7.0, published 2026-12-14 (the pin)" "pins: emeet latest release"
read_only_calls pins

new_github
jq '.tag_name = "v0.8.0"' "$fixtures/api/emeet-latest.json" >"$G/api/repos_LarsArtmann_emeet-pixyd_releases_latest.json"
run pins v0.3.0
expect_rc 0 "pins: newer emeet-pixyd release"
has "latest release: v0.8.0" "pins: shows the newer release"
has "A bump changes the version and sha256" "pins: explains a bump"

new_github
write_pins "$AO_PIN" "$PIGEN_PIN" v0.7.0 v0.6.0
git -C "$REPO_DIR" add -A && git -C "$REPO_DIR" commit -q -m "test: flake mismatch"
run pins HEAD
expect_rc 1 "pins: pin file and flake differ"
has "FAIL  image/emeet-pixyd.pin has v0.7.0, nixos/flake.nix has v0.6.0" "pins: reports the mismatch"
git -C "$REPO_DIR" reset -q --hard "$MAIN"

# The parser also reads the real workflow of this repository.
real=$(cd "$here" && git rev-parse --show-toplevel 2>/dev/null) || real=
if [[ -n "$real" && -f "$real/.github/workflows/images.yml" ]]; then
	# shellcheck source-path=SCRIPTDIR source=../scripts/common.sh
	out=$(cd "$real" && . "$scripts/common.sh" && for r in NNTin/ao RPi-Distro/pi-gen; do workflow_ref HEAD "$r"; done; emeet_pin_version HEAD; flake_emeet_version HEAD)
	if [[ $(grep -cE '^[0-9a-f]{40}$' <<<"$out") -eq 2 && $(sed -n 3p <<<"$out") == "$(sed -n 4p <<<"$out")" && -n "$(sed -n 3p <<<"$out")" ]]; then
		ok "pins: parses this repository's images.yml, pin file and flake.nix"
	else
		fail "pins: cannot parse this repository's pins"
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

run changes v0.3.0
expect_rc 3 "changes: only misc since v0.3.0"
has "no release is warranted" "changes: says no release is warranted"

run changes v0.0.1
expect_rc 2 "changes: unknown tag"

# ------------------------------------------------------------ preflight

new_github
run preflight v0.3.1 origin/main
expect_rc 0 "preflight: v0.3.1 at main"
has "previous tag: v0.3.0" "preflight: previous tag"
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
has "note  2 skipped workflow_run Pages run(s) since the build started: pull request or manual image builds, which is normal (pi-forge#25)" "site-check: says skipped runs are normal"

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

# ------------------------------------------------------------ documented commands
# Steps 8 and 9 of SKILL.md, as written, with TAG, COMMIT, <skill> and /tmp
# replaced: the saved output must be found again and the diff must be empty.

skill_md=$here/../SKILL.md
step8=$(sed -n '/^### 8\./,/^### 9\./p' "$skill_md" | grep -F 'verify-release TAG COMMIT' | head -1)
step9=$(sed -n '/^### 9\./,/^### 10\./p' "$skill_md" | grep -E '^(<skill>/scripts/verify-release|diff) ')
before=$(grep -o '/tmp/[^ ]*' <<<"$step8")
if [[ -n "$before" ]] && grep -qF -- "diff $before " <<<"$step9"; then
	ok "SKILL.md: step 9 diffs against the file step 8 saves ($before)"
else
	out="$step8"$'\n'"$step9"
	fail "SKILL.md: step 9 does not diff against step 8's file"
fi
if grep -qF -- '| tee ' <<<"$step8"; then
	ok "SKILL.md: step 8 saves its output through tee"
else
	out=$step8
	fail "SKILL.md: step 8 no longer uses tee; update the pipefail case below"
fi

# run_documented COMMANDS: runs the commands like a careful shell session, with
# errexit, nounset and pipefail, in the test repository; /tmp is replaced by
# a fresh directory, $docs_tmp. Sets $out and $rc.
run_documented() {
	docs_tmp=$(mktemp -d "$tmp_root/docs.XXXXXX")
	local cmds
	# Placeholders first, on the documented text only; then /tmp, then the
	# skill path, so no replacement rewrites a path inserted earlier (the
	# checkout itself may live under /tmp).
	cmds=$(sed -e "s|TAG|v0.3.0|g" -e "s|COMMIT|$RELEASE_COMMIT|g" \
		-e "s|/tmp/|$docs_tmp/|g" -e "s|<skill>|$here/..|g" <<<"$1")
	out=$(cd "$REPO_DIR" && bash -c "set -euo pipefail"$'\n'"$cmds" 2>&1)
	rc=$?
}

new_github
run_documented "$step8"$'\n'"$step9"
expect_rc 0 "SKILL.md: steps 8 and 9 run as documented, diff empty"
if [[ -s "$docs_tmp/pi-forge-v0.3.0-verify-before.txt" ]]; then
	ok "SKILL.md: step 8 leaves the saved output at its fixed path"
else
	fail "SKILL.md: no saved output"
fi

# A failing verify-release inside step 8's tee pipeline must fail the run.
# Step 8 runs alone: step 9's second verify-release would fail too and hide a
# missing pipefail.
new_github
edit_release '.prerelease = false'
run_documented "$step8"
expect_rc 1 "SKILL.md: a failing verify-release in step 8's pipeline fails the run"
has "FAIL  not marked as a prerelease" "SKILL.md: the failure comes from verify-release"
if [[ -s "$docs_tmp/pi-forge-v0.3.0-verify-before.txt" ]]; then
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

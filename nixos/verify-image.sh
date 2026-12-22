#!/bin/bash
# Check a built NixOS image before it is published. Run as root.
#
#   verify-image.sh IMAGE.img.xz base|ao|emeet
#
# The image must hold no credentials, SSH host keys or device identity, the
# NNTin AO host only in the ao variant and the emeet-pixyd daemon only in the
# emeet variant. The image's root has no /etc and no system profile: NixOS
# creates them at boot from the system in the Nix store, so the root is checked
# through the store.
set -euo pipefail

if [[ $# != 2 || ( "$2" != base && "$2" != ao && "$2" != emeet ) ]]; then
	echo "Usage: $0 IMAGE.img.xz base|ao|emeet" >&2
	exit 2
fi

image="$(realpath "$1")"
variant="$2"
script_dir="$(dirname "$(realpath "$0")")"
work="$(mktemp -d)"
loop=""
mounted=()
cleanup() {
	# Newest first: some mounts are inside others.
	for ((i = ${#mounted[@]} - 1; i >= 0; i--)); do umount "${mounted[i]}" || true; done
	if [[ -n "$loop" ]]; then losetup -d "$loop" || true; fi
	rm -rf "$work/image.img" "$work/upper" "$work/overlay"
	rmdir "$work/merged" "$work/boot" "$work/root" "$work" 2>/dev/null || true
}
trap cleanup EXIT
fail() { echo "FAIL: $*" >&2; exit 1; }

mkdir "$work/boot" "$work/root"
xz -dc "$image" >"$work/image.img"
loop="$(losetup --find --show --partscan "$work/image.img")"
udevadm settle
mount -o ro "${loop}p1" "$work/boot"
mounted+=("$work/boot")
mount -o ro,noload "${loop}p2" "$work/root"
mounted+=("$work/root")
boot="$work/boot"
root="$work/root"

[[ "$(blkid -s LABEL -o value "${loop}p1")" == FIRMWARE ]] || fail "the firmware partition is not labelled FIRMWARE (cloud-init looks for it)"
[[ -s "$boot/meta-data" ]] || fail "meta-data is missing: cloud-init's NoCloud datasource needs it"
[[ -f "$boot/allowed-subnets" ]] || fail "allowed-subnets is missing"
for customised in user-data network-config vendor-data firstrun.sh rpi-preseed.toml; do
	[[ ! -e "$boot/$customised" ]] || fail "$customised is part of the image: it would hold device settings"
done
[[ -f "$boot/config.txt" ]] || fail "config.txt is missing: the Pi would not boot"

[[ -f "$root/nix-path-registration" ]] || fail "no Nix store registration: this is not a NixOS SD image root"
ls -d "$root"/nix/store/*-nixos-system-* >/dev/null 2>&1 || fail "no NixOS system in the store"

credential="$(find "$root" -xdev \( -name 'ssh_host_*_key*' -o -name authorized_keys -o -name '*.nmconnection' \) -print -quit)"
[[ -z "$credential" ]] || fail "credential or connection file in the image: ${credential#"$root"}"
[[ ! -e "$root/var/lib/pi-forge" ]] || fail "device state (certificates, Wi-Fi hash) is part of the image"

has_pixyd() { compgen -G "$root/nix/store/*-emeet-pixyd-*" >/dev/null; }
if [[ "$variant" == emeet ]]; then
	has_pixyd || fail "emeet-pixyd is missing from the emeet image"
	# shellcheck source=../image/emeet-pixyd.pin
	. "$script_dir/../image/emeet-pixyd.pin"
	for path in "$root"/nix/store/*-emeet-pixyd-*; do
		[[ "$path" == *"-emeet-pixyd-$patched_version" ]] ||
			fail "not the patched emeet-pixyd $patched_version: ${path#"$root"}"
	done
else
	! has_pixyd || fail "emeet-pixyd is present in the $variant image"
fi

# AO's data and identity are created on the device, never in an image.
[[ ! -e "$root/var/lib/ao" ]] || fail "AO data is part of the image"

check_no_ao() {
	local found
	found="$(find "$root/nix/store" -maxdepth 1 \( -name '*-pi-forge-ao-host' -o -name '*-unit-ao.service' \) -print -quit)"
	[[ -z "$found" ]] || fail "AO is present in the $variant image: ${found#"$root"}"
	[[ ! -e "$root/opt/ao-host" && ! -L "$root/opt/ao-host" ]] || fail "/opt/ao-host is in the $variant image"
	echo "ok: no AO bundle or service"
}

check_ao() {
	local bundles systems bundle system path pinned revision ldso opt unit line output
	local merged="$work/merged"
	local environment=()
	shopt -s nullglob
	bundles=("$root"/nix/store/*-pi-forge-ao-host)
	systems=("$root"/nix/store/*-nixos-system-*)
	shopt -u nullglob

	[[ ${#bundles[@]} == 1 ]] || fail "expected one AO bundle in the store, found ${#bundles[@]}"
	bundle="${bundles[0]}"
	for path in resources/daemon/ao resources/acp-runtime/node/bin/node resources/tmux/bin/tmux; do
		[[ -f "$bundle/$path" && -x "$bundle/$path" ]] || fail "the AO bundle lacks an executable $path"
	done
	[[ -s "$bundle/REVISION" ]] || fail "the AO bundle has no REVISION"
	pinned="$(awk '/repository: NNTin\/ao$/ { found = 1 } found && $1 == "ref:" { print $2; exit }' \
		"$script_dir/../.github/workflows/images.yml")"
	[[ "$pinned" =~ ^[0-9a-f]{40}$ ]] || fail "cannot read the pinned NNTin/ao commit from images.yml"
	revision="$(<"$bundle/REVISION")"
	[[ "$revision" == "$pinned" ]] || fail "the AO bundle is from $revision, but images.yml pins $pinned"
	echo "ok: AO bundle present, REVISION is the pinned commit $pinned"

	# The last checks run programs from the image; the runner is ARM64 too. Work
	# on an overlay, and there create what a boot would create.
	[[ ${#systems[@]} == 1 ]] || fail "expected one NixOS system in the store, found ${#systems[@]}"
	system="${systems[0]#"$root"}"
	mkdir "$work/upper" "$work/overlay" "$merged"
	mount -t overlay overlay -o "lowerdir=$root,upperdir=$work/upper,workdir=$work/overlay" "$merged"
	mounted+=("$merged")
	mkdir -p "$merged"/{proc,dev,run,tmp,lib,opt}
	mount -t proc proc "$merged/proc"
	mounted+=("$merged/proc")
	mount --bind /dev "$merged/dev"
	mounted+=("$merged/dev")
	mount -t tmpfs tmpfs "$merged/run"
	mounted+=("$merged/run")
	mount -t tmpfs tmpfs "$merged/tmp"
	mounted+=("$merged/tmp")
	ln -s "$system" "$merged/run/current-system"
	# Inside the chroot, the store's absolute symlinks stay in the image.
	in_image() { chroot "$merged" "$system/sw/bin/env" -i "$@"; }

	# The image's own tmpfiles rules say where its boot links the loader and AO.
	link_target() {
		in_image "$system/sw/bin/cat" "$system/etc/tmpfiles.d/00-nixos.conf" |
			awk -v path="$1" '$1 == "L+" && $2 == path { print $NF }'
	}
	ldso="$(link_target /lib/ld-linux-aarch64.so.1)"
	[[ "$ldso" == /nix/store/*-nix-ld-*/libexec/nix-ld ]] || fail "the standard loader is not nix-ld: '$ldso'"
	opt="$(link_target /opt/ao-host)"
	[[ "$opt" == "${bundle#"$root"}" ]] || fail "/opt/ao-host does not link to the AO bundle: '$opt'"
	ln -sfn "$ldso" "$merged/lib/ld-linux-aarch64.so.1"
	ln -sfn "$opt" "$merged/opt/ao-host"
	echo "ok: /opt/ao-host links to the bundle, the standard loader is nix-ld"

	unit="$(in_image "$system/sw/bin/cat" "$system/etc/systemd/system/ao.service")" ||
		fail "the system has no ao.service"
	in_image "$system/sw/bin/test" -e "$system/etc/systemd/system/multi-user.target.wants/ao.service" ||
		fail "ao.service is not enabled"
	for line in 'User=ao' 'ExecStart=/opt/ao-host/resources/daemon/ao daemon'; do
		grep -qxF "$line" <<<"$unit" || fail "ao.service lacks: $line"
	done
	mapfile -t environment < <(sed -n 's/^Environment="\(.*\)"$/\1/p' <<<"$unit")
	for path in NIX_LD NIX_LD_LIBRARY_PATH; do
		printf '%s\n' "${environment[@]}" | grep -q "^$path=." || fail "ao.service does not set $path"
	done
	echo "ok: ao.service is enabled, runs as ao and sets NIX_LD and NIX_LD_LIBRARY_PATH"

	# Start the programs through the image's loader, with the service's environment.
	for path in "daemon/ao version" "acp-runtime/node/bin/node --version" "tmux/bin/tmux -V"; do
		# shellcheck disable=SC2086 # the program and its argument
		output="$(in_image "${environment[@]}" /opt/ao-host/resources/$path 2>&1)" ||
			fail "$path does not run in the image: $output"
		echo "ok: ran in the image: /opt/ao-host/resources/$path: $output"
	done
}

if [[ "$variant" == ao ]]; then
	check_ao
else
	check_no_ao
fi
echo "$variant image contents verified"

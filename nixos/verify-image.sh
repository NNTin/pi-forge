#!/bin/bash
# Check a built NixOS image before it is published. Run as root.
#
#   verify-image.sh IMAGE.img.xz base|emeet
#
# The image must hold no credentials, SSH host keys or device identity, and the
# emeet-pixyd daemon only in the emeet variant. The image's root has no /etc and
# no system profile: NixOS creates them at boot from the system in the Nix
# store, so the root is checked through the store.
set -euo pipefail

if [[ $# != 2 || ( "$2" != base && "$2" != emeet ) ]]; then
	echo "Usage: $0 IMAGE.img.xz base|emeet" >&2
	exit 2
fi

image="$(realpath "$1")"
variant="$2"
work="$(mktemp -d)"
loop=""
mounted=()
cleanup() {
	for m in "${mounted[@]}"; do umount "$m" || true; done
	if [[ -n "$loop" ]]; then losetup -d "$loop" || true; fi
	rm -f "$work/image.img"
	rmdir "$work/boot" "$work/root" "$work" 2>/dev/null || true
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
else
	! has_pixyd || fail "emeet-pixyd is present in the base image"
fi
echo "$variant image contents verified"

#!/bin/bash
# Check a built Raspberry Pi OS image before it is published. Run as root.
#
#   verify-image.sh IMAGE.img.xz ao|emeet
set -euo pipefail

if [[ $# != 2 || ( "$2" != ao && "$2" != emeet ) ]]; then
	echo "Usage: $0 IMAGE.img.xz ao|emeet" >&2
	exit 2
fi

image="$(realpath "$1")"
variant="$2"
script_dir="$(dirname "$(realpath "$0")")"
work="$(mktemp -d)"
loop=""
mounted=()
cleanup() {
	# Newest first: some mounts are inside the root filesystem.
	for ((i = ${#mounted[@]} - 1; i >= 0; i--)); do umount "${mounted[i]}"; done
	if [[ -n "$loop" ]]; then losetup -d "$loop"; fi
	rm -f "$work/image.img"
	rmdir "$work/root" "$work"
}
trap cleanup EXIT
fail() { echo "FAIL: $*" >&2; exit 1; }

mkdir "$work/root"
xz -dc "$image" > "$work/image.img"
loop="$(losetup --find --show --partscan "$work/image.img")"
udevadm settle
mount -o ro,noload "${loop}p2" "$work/root"
mounted+=("$work/root")
root="$work/root"

test -f "$root/etc/os-release"
if find "$root/etc/ssh" -maxdepth 1 -name 'ssh_host_*_key*' -print -quit | grep -q .; then
	fail "Image contains SSH host keys"
fi
echo "ok: no SSH host keys"

check_ao() {
	test -x "$root/opt/ao-host/resources/daemon/ao"
	test -x "$root/opt/ao-host/resources/acp-runtime/node/bin/node"
	test -x "$root/opt/ao-host/resources/tmux/bin/tmux"
	test -s "$root/opt/ao-host/REVISION"
	test -L "$root/etc/systemd/system/multi-user.target.wants/ao.service"
	grep -q '^ao:' "$root/etc/passwd"

	local stray
	stray="$(find "$root" -xdev -name '*emeet*' -print -quit)"
	[[ -z "$stray" ]] || fail "emeet-pixyd file in the AO image: ${stray#"$root"}"
	! grep -q '^pixy:' "$root/etc/passwd" || fail "the pixy account is in the AO image"
	[[ ! -e "$root/var/lib/systemd/linger/pixy" ]] || fail "pixy lingers in the AO image"
	echo "ok: no emeet-pixyd files or pixy account"
}

check_emeet() {
	local path tool group members password home shell reported
	local binary="$root/usr/bin/emeet-pixyd"
	local unit=/etc/systemd/user/emeet-pixyd.service
	local patched_version
	# shellcheck source=emeet-pixyd.pin
	. "$script_dir/emeet-pixyd.pin"

	for path in opt/ao-host var/lib/ao etc/systemd/system/ao.service \
		etc/systemd/system/multi-user.target.wants/ao.service; do
		[[ ! -e "$root/$path" && ! -L "$root/$path" ]] || fail "AO file in the EMEET image: /$path"
	done
	! grep -q '^ao:' "$root/etc/passwd" || fail "the ao account is in the EMEET image"
	echo "ok: no AO files or ao account"

	[[ -f "$binary" && -x "$binary" ]] || fail "/usr/bin/emeet-pixyd is missing or not executable"
	[[ "$(file -b "$binary")" == *"ARM aarch64"* ]] || fail "/usr/bin/emeet-pixyd is not an ARM64 binary"
	[[ -s "$root/usr/share/doc/emeet-pixyd/copyright" ]] || fail "the emeet-pixyd licence is missing"
	echo "ok: /usr/bin/emeet-pixyd is an executable ARM64 binary with its licence"

	for tool in ffmpeg wireplumber pipewire pipewire-pulse v4l2-ctl wpctl notify-send; do
		[[ -x "$root/usr/bin/$tool" ]] || fail "$tool is missing"
	done
	echo "ok: ffmpeg, wireplumber, pipewire, pipewire-pulse, v4l2-ctl, wpctl and notify-send present"

	for path in sockets.target.wants/pipewire.socket sockets.target.wants/pipewire-pulse.socket \
		pipewire.service.wants/wireplumber.service; do
		[[ -L "$root/etc/systemd/user/$path" ]] || fail "PipeWire is not enabled for users: $path"
	done
	[[ -e "$root/usr/lib/systemd/user/dbus.service" ]] || fail "there is no D-Bus user session for PipeWire"
	echo "ok: PipeWire and WirePlumber enabled for users, D-Bus user session present"

	local ids='ATTRS{idVendor}=="328f", ATTRS{idProduct}=="00c0|0101|0118", GROUP="video", MODE="0660", TAG+="uaccess"'
	local rules="$root/etc/udev/rules.d/70-emeet-pixy.rules"
	grep -qxF "KERNEL==\"hidraw*\", SUBSYSTEM==\"hidraw\", $ids" "$rules" || fail "the hidraw udev rule is missing"
	grep -qxF "SUBSYSTEM==\"video4linux\", $ids" "$rules" || fail "the video4linux udev rule is missing"
	echo "ok: hidraw and video4linux udev rules"

	IFS=: read -r _ _ _ _ _ home shell < <(grep '^pixy:' "$root/etc/passwd") || fail "the pixy account is missing"
	[[ "$shell" == /usr/sbin/nologin ]] || fail "pixy has a login shell: $shell"
	[[ -n "$home" && -d "$root$home" ]] || fail "pixy has no home directory"
	password="$(awk -F: '$1 == "pixy" { print $2 }' "$root/etc/shadow")"
	[[ "$password" == '!'* || "$password" == '*'* ]] || fail "pixy's password is not locked"
	for group in video audio; do
		members="$(awk -F: -v group="$group" '$1 == group { print $4 }' "$root/etc/group")"
		[[ ",$members," == *",pixy,"* ]] || fail "pixy is not in the $group group"
	done
	[[ -f "$root/var/lib/systemd/linger/pixy" ]] || fail "lingering is not enabled for pixy"
	echo "ok: pixy is locked, has no login shell, is in video and audio, and lingers"

	[[ -L "$root/etc/systemd/user/default.target.wants/emeet-pixyd.service" ]] || fail "the unit is not enabled"
	[[ ! -e "$root$unit.d" ]] || fail "the unit has drop-ins"
	grep -qxF 'ConditionUser=pixy' "$root$unit" || fail "the unit lacks ConditionUser=pixy"
	[[ "$(grep EMEET_PIXYD_WEB_ADDR "$root$unit")" == 'Environment=EMEET_PIXYD_WEB_ADDR=127.0.0.1:8090' ]] ||
		fail "the web page does not listen on 127.0.0.1:8090 only"
	echo "ok: unit enabled, ConditionUser=pixy, web page on 127.0.0.1:8090 only"

	# The last checks run programs from the image; the runner is ARM64 too.
	mount -t proc proc "$root/proc"
	mounted+=("$root/proc")
	mount --bind /dev "$root/dev"
	mounted+=("$root/dev")
	mount -t tmpfs tmpfs "$root/run"
	mounted+=("$root/run")
	mount -t tmpfs tmpfs "$root/tmp"
	mounted+=("$root/tmp")
	mkdir -m 700 "$root/tmp/runtime"
	in_image() { chroot "$root" env -i PATH=/usr/bin:/bin HOME=/tmp XDG_RUNTIME_DIR=/tmp/runtime "$@"; }

	# Without --recursive-errors, systemd-analyze exits 0 despite warnings.
	in_image systemd-analyze verify --user --man=no --recursive-errors=no "$unit" ||
		fail "systemd-analyze verify --user rejects the unit"
	echo "ok: systemd-analyze verify --user accepts $unit"

	reported="$(in_image /usr/bin/emeet-pixyd --version)" || fail "emeet-pixyd does not start"
	[[ "$reported" == "emeet-pixyd $patched_version" ]] ||
		fail "expected emeet-pixyd $patched_version, got: $reported"
	echo "ok: started in the image: $reported"
}

"check_$variant"
echo "$variant image contents verified"

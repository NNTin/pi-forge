#!/bin/bash
# Check a built Raspberry Pi OS image before it is published. Run as root.
#
#   verify-image.sh IMAGE.img.xz ao|emeet NAME RELEASE COMMIT
#
# NAME, RELEASE and COMMIT are what the image identity must say: the image's
# name, the release it was built for and the pi-forge commit. The checks that the NixOS images pass too are in shared/image-checks.sh.
set -euo pipefail

if [[ $# != 5 || ( "$2" != ao && "$2" != emeet ) ]]; then
	echo "Usage: $0 IMAGE.img.xz ao|emeet NAME RELEASE COMMIT" >&2
	exit 2
fi

image="$(realpath "$1")"
variant="$2"
name="$3"
release="$4"
commit="$5"
script_dir="$(dirname "$(realpath "$0")")"
# shellcheck source-path=SCRIPTDIR source=../../shared/image-checks.sh
. "$script_dir/../../shared/image-checks.sh"

check_image_size "$image"
open_image "$image"
root="$work/root"
mount_at "$root" -o ro,noload "${loop}p2"

[[ -f "$root/etc/os-release" ]] || fail "no /etc/os-release: this is not a Raspberry Pi OS root"
check_no_device_identity "$root"
check_image_identity "$root" /etc/pi-forge/image.json "$name" "$release" "$commit"
# The agent reads a Pi 4's boot order with it (pi-forge#89).
[[ -f "$root/usr/bin/vcgencmd" && -x "$root/usr/bin/vcgencmd" ]] || fail "vcgencmd is missing"
echo "ok: vcgencmd is in /usr/bin"
check_agent "$root" /usr/bin/pi-forge-agent
# Disabled until configured: nothing wants the service; the path unit, which
# is enabled, starts it once agent.json or enrollment.json is there.
for unit in pi-forge-agent.service pi-forge-agent.path; do
	[[ -f "$root/etc/systemd/system/$unit" ]] || fail "$unit is missing"
done
require_absent "pi-forge-agent.service is enabled" "$root" 'etc/systemd/system/*.wants/pi-forge-agent.service' \
	'usr/lib/systemd/system/*.wants/pi-forge-agent.service'
[[ -L "$root/etc/systemd/system/paths.target.wants/pi-forge-agent.path" ]] || fail "pi-forge-agent.path is not enabled"
echo "ok: pi-forge-agent.service is not enabled, pi-forge-agent.path is"

# require_no_account NAME: the image has no account of that name.
require_no_account() {
	! grep -q "^$1:" "$root/etc/passwd" || fail "the $1 account is in the $variant image"
}

check_ao() {
	check_ao_bundle "$root/opt/ao-host"
	[[ -L "$root/etc/systemd/system/multi-user.target.wants/ao.service" ]] || fail "ao.service is not enabled"
	grep -q '^ao:' "$root/etc/passwd" || fail "the ao account is missing"
	echo "ok: ao.service is enabled and the ao account exists"
}

check_no_ao() {
	require_absent "AO file in the $variant image" "$root" opt/ao-host var/lib/ao \
		etc/systemd/system/ao.service etc/systemd/system/multi-user.target.wants/ao.service
	require_no_account ao
	echo "ok: no AO files or ao account"
}

check_no_emeet() {
	local stray
	stray="$(find "$root" -xdev -name '*emeet*' -print -quit)"
	[[ -z "$stray" ]] || fail "emeet-pixyd file in the $variant image: ${stray#"$root"}"
	require_no_account pixy
	require_absent "pixy lingers in the $variant image" "$root" var/lib/systemd/linger/pixy
	echo "ok: no emeet-pixyd files or pixy account"
}

check_emeet() {
	local path tool group members password home shell reported
	local binary="$root/usr/bin/emeet-pixyd"
	local unit=/etc/systemd/user/emeet-pixyd.service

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

	# The last checks run programs from the image.
	mkdir -m 700 "$root/tmp/runtime"

	# Without --recursive-errors, systemd-analyze exits 0 despite warnings.
	in_image systemd-analyze verify --user --man=no --recursive-errors=no "$unit" ||
		fail "systemd-analyze verify --user rejects the unit"
	echo "ok: systemd-analyze verify --user accepts $unit"

	reported="$(in_image /usr/bin/emeet-pixyd --version)" || fail "emeet-pixyd does not start"
	check_emeet_pixyd_version "$reported"
}

# check_rpi_section: the image applies Imager's rpi: section, the interfaces
# and the USB gadget (pi-forge#114): cloud-init runs cc_raspberry_pi, which
# sets them with raspi-config and rpi-usb-gadget.
check_rpi_section() {
	local program
	for program in /usr/bin/raspi-config /usr/bin/rpi-usb-gadget; do
		[[ -f "$root$program" && -x "$root$program" ]] || fail "$program is missing"
	done
	echo "ok: raspi-config and rpi-usb-gadget are in /usr/bin"
	install -m 644 "$script_dir/cloud-init-check.py" "$root/tmp/cloud-init-check.py"
	in_image python3 /tmp/cloud-init-check.py || fail "the image's cloud-init does not apply the rpi: section"
}

# Some checks run programs from the image; the runner is ARM64 too.
mount_runtime "$root"
in_image() { chroot "$root" env -i PATH=/usr/bin:/bin HOME=/tmp XDG_RUNTIME_DIR=/tmp/runtime "$@"; }

check_components "$variant"
check_rpi_section
echo "$variant image contents verified"

#!/bin/bash
# Check a built NixOS image before it is published. Run as root.
#
#   verify-image.sh IMAGE.img.xz base|ao|emeet NAME RELEASE COMMIT
#
# NAME, RELEASE and COMMIT are what the image identity must say: the image's
# name, the release it was built for and the pi-forge commit.
# The image must hold no credentials, SSH host keys or device identity, the
# NNTin AO host only in the ao variant and the emeet-pixyd daemon and
# emeet-onvif-bridge only in the emeet variant. The image's root has no /etc and no system profile: NixOS
# creates them at boot from the system in the Nix store, so the root is checked
# through the store. The checks that the Raspberry Pi OS images pass too are in
# shared/image-checks.sh.
set -euo pipefail

if [[ $# != 5 || ( "$2" != base && "$2" != ao && "$2" != emeet ) ]]; then
	echo "Usage: $0 IMAGE.img.xz base|ao|emeet NAME RELEASE COMMIT" >&2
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
boot="$work/boot"
root="$work/root"
mount_at "$boot" -o ro "${loop}p1"
mount_at "$root" -o ro,noload "${loop}p2"

[[ "$(blkid -s LABEL -o value "${loop}p1")" == FIRMWARE ]] || fail "the firmware partition is not labelled FIRMWARE (cloud-init looks for it)"
[[ -s "$boot/meta-data" ]] || fail "meta-data is missing: cloud-init's NoCloud datasource needs it"
[[ -f "$boot/allowed-subnets" ]] || fail "allowed-subnets is missing"
for customised in user-data network-config vendor-data firstrun.sh rpi-preseed.toml; do
	[[ ! -e "$boot/$customised" ]] || fail "$customised is part of the image: it would hold device settings"
done
[[ -f "$boot/config.txt" ]] || fail "config.txt is missing: the Pi would not boot"

[[ -f "$root/nix-path-registration" ]] || fail "no Nix store registration: this is not a NixOS SD image root"
ls -d "$root"/nix/store/*-nixos-system-* >/dev/null 2>&1 || fail "no NixOS system in the store"

check_no_device_identity "$root"
[[ ! -e "$root/var/lib/pi-forge" ]] || fail "device state (certificates, Wi-Fi hash) is part of the image"
# AO's data and identity are created on the device, never in an image.
[[ ! -e "$root/var/lib/ao" ]] || fail "AO data is part of the image"

# The one system of the image: its /etc and its programs, as a boot links them.
shopt -s nullglob
systems=("$root"/nix/store/*-nixos-system-*)
shopt -u nullglob
[[ ${#systems[@]} == 1 ]] || fail "expected one NixOS system in the store, found ${#systems[@]}"
system="${systems[0]#"$root"}"
check_image_identity "$root" "$system/etc/pi-forge/image.json" "$name" "$release" "$commit"
# The agent reads a Pi 4's boot order with it (pi-forge#89). The system's
# programs link into the store: the image's own test follows them inside the
# image, as the runner is ARM64 too.
chroot "$root" "$system/sw/bin/test" -x "$system/sw/bin/vcgencmd" || fail "vcgencmd is not in the system's programs"
echo "ok: vcgencmd is in the system's programs"

# The agent (pi-forge#89): the one program of the image's store, which the
# system's programs link to.
shopt -s nullglob
agents=("$root"/nix/store/*-pi-forge-agent-*/bin/pi-forge-agent)
shopt -u nullglob
[[ ${#agents[@]} == 1 ]] || fail "expected one pi-forge-agent program in the store, found ${#agents[@]}"
check_agent "$root" "${agents[0]#"$root"}"
[[ "$(chroot "$root" "$system/sw/bin/readlink" -f "$system/sw/bin/pi-forge-agent")" == "${agents[0]#"$root"}" ]] ||
	fail "the system's programs do not hold pi-forge-agent"
# Disabled until configured: nothing wants the service; the path unit, which
# is enabled, starts it once agent.json or enrollment.json is there.
in_system() { chroot "$root" "$system/sw/bin/$1" "${@:2}"; }
for unit in pi-forge-agent.service pi-forge-agent.path; do
	in_system test -f "$system/etc/systemd/system/$unit" || fail "the system has no $unit"
done
wants="$(in_system find -L "$system/etc/systemd/system" -path '*.wants/pi-forge-agent.service')" ||
	fail "cannot read the system's units"
[[ -z "$wants" ]] || fail "pi-forge-agent.service is enabled: $wants"
in_system test -e "$system/etc/systemd/system/paths.target.wants/pi-forge-agent.path" ||
	fail "pi-forge-agent.path is not enabled"
echo "ok: pi-forge-agent.service is not enabled, pi-forge-agent.path is"

# SSH as Imager's user-data says (pi-forge#115): key-only and root login off
# unless pi-forge-imager's drop-in, included first, allows passwords; sshd
# starts only when pi-forge-imager turned SSH on.
sshd_config="$(in_system cat "$system/etc/ssh/sshd_config")" || fail "the system has no sshd_config"
grep -qxF 'PermitRootLogin no' <<<"$sshd_config" || fail "sshd_config does not turn root login off"
[[ "$(grep -iE '^(Include|PasswordAuthentication) ' <<<"$sshd_config")" == \
	$'Include /run/pi-forge-imager/sshd_config.d/*.conf\nPasswordAuthentication no' ]] ||
	fail "sshd_config does not include pi-forge-imager's drop-in before its key-only default"
sshd_unit="$(in_system cat "$system/etc/systemd/system/sshd.service")" || fail "the system has no sshd.service"
grep -qxF 'ConditionPathExists=/run/pi-forge-imager/ssh-enabled' <<<"$sshd_unit" ||
	fail "sshd.service starts without pi-forge-imager turning SSH on"
in_system test -e "$system/etc/systemd/system/multi-user.target.wants/pi-forge-imager.service" ||
	fail "pi-forge-imager.service is not enabled"
for mutable in localtime vconsole.conf; do
	in_system test ! -e "$system/etc/$mutable" || fail "/etc/$mutable is NixOS's: Imager's setting would not be kept"
done
echo "ok: SSH follows the user-data, key-only by default; /etc/localtime and /etc/vconsole.conf are the device's"

check_emeet() {
	local binaries reported
	compgen -G "$root/nix/store/*-emeet-pixyd-*" >/dev/null || fail "emeet-pixyd is missing from the emeet image"
	compgen -G "$root/nix/store/*-emeet-onvif-bridge-*" >/dev/null || fail "emeet-onvif-bridge is missing from the emeet image"
	compgen -G "$root/nix/store/*-go2rtc-*" >/dev/null || fail "go2rtc is missing from the emeet image"
	echo "ok: emeet-pixyd, emeet-onvif-bridge and go2rtc are in the store"

	# The one emeet-pixyd of the image, started from the image's store: the
	# runner is ARM64 too, and inside the chroot the store paths it links to
	# are those of the image.
	shopt -s nullglob
	binaries=("$root"/nix/store/*-emeet-pixyd-*/bin/emeet-pixyd)
	shopt -u nullglob
	[[ ${#binaries[@]} == 1 ]] || fail "expected one emeet-pixyd program in the store, found ${#binaries[@]}"
	reported="$(chroot "$root" "${binaries[0]#"$root"}" --version)" || fail "emeet-pixyd does not start"
	check_emeet_pixyd_version "$reported"
}

check_no_emeet() {
	require_absent "emeet-pixyd is present in the $variant image" "$root" 'nix/store/*-emeet-pixyd-*'
	require_absent "emeet-onvif-bridge is present in the $variant image" "$root" 'nix/store/*-emeet-onvif-bridge-*'
	echo "ok: no emeet-pixyd or emeet-onvif-bridge"
}

check_no_ao() {
	require_absent "AO is present in the $variant image" "$root" \
		'nix/store/*-pi-forge-ao-host' 'nix/store/*-unit-ao.service' opt/ao-host
	echo "ok: no AO bundle or service"
}

check_ao() {
	local bundles bundle path ldso opt unit line output
	local merged="$work/merged"
	local environment=()
	shopt -s nullglob
	bundles=("$root"/nix/store/*-pi-forge-ao-host)
	shopt -u nullglob

	[[ ${#bundles[@]} == 1 ]] || fail "expected one AO bundle in the store, found ${#bundles[@]}"
	bundle="${bundles[0]}"
	check_ao_bundle "$bundle"

	# The last checks run programs from the image; the runner is ARM64 too. Work
	# on an overlay, and there create what a boot would create.
	mkdir "$work/upper" "$work/overlay"
	mount_at "$merged" -t overlay overlay -o "lowerdir=$root,upperdir=$work/upper,workdir=$work/overlay"
	mount_runtime "$merged"
	mkdir -p "$merged"/{lib,opt}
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
		grep -q "^$path=." < <(printf '%s\n' "${environment[@]}") || fail "ao.service does not set $path"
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

check_components "$variant"
echo "$variant image contents verified"

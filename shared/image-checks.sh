# What os/raspios/verify-image.sh and os/nixos/verify-image.sh share: opening
# a compressed image and the checks that every pi-forge image must pass,
# whatever its operating system. Sourced, not executed.
#
#   check_image_size IMAGE          the compressed image is under 2 GiB
#   check_no_device_identity ROOT   no credentials, SSH host keys or machine ID
#   check_components VARIANT        AO only in the ao image, emeet-pixyd only
#                                   in the emeet image
#   check_ao_bundle DIRECTORY       the AO bundle of the pinned NNTin/ao commit
#   check_emeet_pixyd_version TEXT  TEXT, what `emeet-pixyd --version` printed
#                                   in the image, names the pinned label
#   check_image_identity ROOT FILE NAME RELEASE COMMIT
#                                   the image identity FILE names the image,
#                                   its release and its commit
#   check_agent ROOT PROGRAM        pi-forge-agent is the static ARM64
#                                   PROGRAM of netinstall/agent, it is off,
#                                   and the image holds no state of it
#
# Where a component is in an image depends on the operating system, so each
# script defines check_ao, check_no_ao, check_emeet and check_no_emeet for
# check_components to call.
# shellcheck shell=bash

shared_dir="$(dirname "$(realpath "${BASH_SOURCE[0]}")")"

# GitHub accepts no release asset of 2 GiB or more.
IMAGE_SIZE_LIMIT=$((2 * 1024 * 1024 * 1024))

fail() {
	echo "FAIL: $*" >&2
	exit 1
}

# pin NAME.FIELD: a pin of shared/pins.json, such as ao.revision.
pin() { python3 "$shared_dir/pins.py" get "$1"; }

# ----------------------------------------------------------------- the image

work=""
loop=""
mounted=()

# open_image IMAGE.img.xz: decompress the image and attach it as the loop
# device $loop, with its partitions ${loop}p1, ${loop}p2... $work is an empty
# directory for mount points. Everything is undone when the script exits.
open_image() {
	work="$(mktemp -d)"
	trap close_image EXIT
	xz -dc "$1" >"$work/image.img"
	loop="$(losetup --find --show --partscan "$work/image.img")"
	udevadm settle
}

# mount_at DIRECTORY MOUNT_ARGUMENTS...: mount at DIRECTORY, created if it is
# missing, until the script exits.
mount_at() {
	local directory=$1
	shift
	mkdir -p "$directory"
	mount "$@" "$directory"
	mounted+=("$directory")
}

# mount_runtime ROOT: what a program started with chroot ROOT needs: /proc,
# the devices of this machine, and an empty /run and /tmp.
mount_runtime() {
	mount_at "$1/proc" -t proc proc
	mount_at "$1/dev" --bind /dev
	mount_at "$1/run" -t tmpfs tmpfs
	mount_at "$1/tmp" -t tmpfs tmpfs
}

close_image() {
	local i
	# Newest first: some mounts are inside others.
	for ((i = ${#mounted[@]} - 1; i >= 0; i--)); do umount "${mounted[i]}" || true; done
	if [[ -n "$loop" ]]; then losetup -d "$loop" || true; fi
	# Never into another file system: a mount that is still there, such as
	# this machine's /dev, keeps its files.
	rm -rf --one-file-system "$work" || true
}

# ---------------------------------------------------------------- the checks

# check_image_size IMAGE: the compressed image is not empty and small enough
# to be a release asset.
check_image_size() {
	local size
	[[ -s "$1" ]] || fail "$1 is missing or empty"
	size="$(stat -L -c %s "$1")"
	((size < IMAGE_SIZE_LIMIT)) || fail "$1 is $size bytes: an image must be smaller than 2 GiB"
	echo "ok: the compressed image is smaller than 2 GiB ($size bytes)"
}

# check_no_device_identity ROOT: the root file system has no SSH host key, no
# authorized key, no saved network connection and no machine ID. Each device
# gets its own after it is flashed.
check_no_device_identity() {
	local root=$1 found machine_id=""
	found="$(find "$root" -xdev \
		\( -name 'ssh_host_*_key*' -o -name authorized_keys -o -name '*.nmconnection' \) -print -quit)"
	[[ -z "$found" ]] || fail "credential or connection file in the image: ${found#"$root"}"
	# systemd creates the ID at first boot when the file is missing, empty or
	# says uninitialized.
	if [[ -e "$root/etc/machine-id" ]]; then machine_id="$(<"$root/etc/machine-id")"; fi
	[[ -z "$machine_id" || "$machine_id" == uninitialized ]] || fail "the image has a machine ID"
	echo "ok: no SSH host keys, authorized keys, network connections or machine ID"
}

# check_components VARIANT: the NNTin AO host is in the ao image only and the
# emeet-pixyd daemon in the emeet image only. Calls check_COMPONENT for the
# component the variant is named after and check_no_COMPONENT for every other.
check_components() {
	local component
	for component in ao emeet; do
		if [[ "$1" == "$component" ]]; then
			"check_$component"
		else
			"check_no_$component"
		fi
	done
}

# require_absent WHAT ROOT PATTERN...: fail with "WHAT: /path" if a file
# matches one of the glob patterns, which are relative to ROOT. A dangling
# symlink counts as a file.
require_absent() {
	local what=$1 root=$2 pattern found
	shift 2
	for pattern in "$@"; do
		found="$(compgen -G "$root/$pattern" | head -n 1 || true)"
		[[ -z "$found" ]] || fail "$what: ${found#"$root"}"
	done
}

# check_ao_bundle DIRECTORY: the three programs of the AO host bundle are
# there, and REVISION says it was built from the pinned NNTin/ao commit.
check_ao_bundle() {
	local bundle=$1 program pinned revision
	for program in daemon/ao acp-runtime/node/bin/node tmux/bin/tmux; do
		[[ -f "$bundle/resources/$program" && -x "$bundle/resources/$program" ]] ||
			fail "the AO bundle lacks an executable resources/$program"
	done
	[[ -s "$bundle/REVISION" ]] || fail "the AO bundle has no REVISION"
	pinned="$(pin ao.revision)" || fail "cannot read the pinned NNTin/ao commit"
	revision="$(<"$bundle/REVISION")"
	[[ "$revision" == "$pinned" ]] || fail "the AO bundle is from $revision, but shared/pins.json pins $pinned"
	echo "ok: AO bundle present, REVISION is the pinned commit $pinned"
}

# check_emeet_pixyd_version REPORTED: emeet-pixyd --version printed REPORTED,
# which must be the version label of shared/pins.json. Both image families
# build the pinned commit, so every EMEET image reports the same label.
check_emeet_pixyd_version() {
	local version
	version="$(pin emeet-pixyd.version)" || fail "cannot read the pinned emeet-pixyd version"
	[[ "$1" == "emeet-pixyd $version" ]] || fail "expected emeet-pixyd $version, got: $1"
	echo "ok: emeet-pixyd reports the pinned version: $1"
}

# check_image_identity ROOT FILE NAME RELEASE COMMIT: FILE, a path in the
# image at ROOT, is the image identity of image NAME, built for RELEASE from
# the pi-forge COMMIT, and holds nothing else (shared/image_identity.py). The
# image has it as /etc/pi-forge/image.json; a NixOS image's root has no /etc
# yet, so there FILE is that of the system in the store. Its links are
# followed inside ROOT.
check_image_identity() {
	local output
	output="$(python3 "$shared_dir/image_identity.py" check "$2" --root "$1" \
		--name "$3" --release "$4" --commit "$5" 2>&1)" || fail "the image identity: $output"
	echo "$output"
}

# check_agent ROOT PROGRAM: PROGRAM, a path in the image at ROOT, is
# pi-forge-agent (pi-forge#89): a static ARM64 program that starts in the
# image (the runner is ARM64 too), reports the version of netinstall/agent and
# says that it is off. The image holds no state of it, so no key,
# configuration or enrollment proof: each device makes its own key. Whether
# its service is disabled is up to each OS's script, which knows where the
# units are.
check_agent() {
	local root=$1 program=$2 description version reported status
	[[ -f "$root$program" && -x "$root$program" ]] || fail "pi-forge-agent is missing or not executable: $program"
	description="$(file -b "$root$program")"
	[[ "$description" == *"ARM aarch64"* && "$description" == *static* ]] ||
		fail "pi-forge-agent is not a static ARM64 program: $description"
	version="$(sed -n 's/^const version = "\(.*\)"$/\1/p' "$shared_dir/../netinstall/agent/main.go")"
	[[ -n "$version" ]] || fail "cannot read the agent's version from netinstall/agent/main.go"
	reported="$(chroot "$root" "$program" version)" || fail "pi-forge-agent does not start in the image"
	[[ "$reported" == "pi-forge-agent $version" ]] || fail "expected pi-forge-agent $version, got: $reported"
	status="$(chroot "$root" "$program" status)" || fail "pi-forge-agent status fails in the image: $status"
	grep -qF 'Configuration: none; the agent is off.' <<<"$status" || fail "pi-forge-agent is not off: $status"
	require_absent "agent state in the image" "$root" var/lib/pi-forge-agent
	echo "ok: $program is a static ARM64 program, reports $reported, is off and has no state in the image"
}

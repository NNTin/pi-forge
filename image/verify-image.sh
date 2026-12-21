#!/bin/bash
set -euo pipefail

if [[ $# != 2 || "$2" != ao ]]; then
	echo "Usage: $0 IMAGE.img.xz ao" >&2
	exit 2
fi

image="$(realpath "$1")"
variant="$2"
work="$(mktemp -d)"
loop=""
mounted=false
cleanup() {
	if "$mounted"; then umount "$work/root"; fi
	if [[ -n "$loop" ]]; then losetup -d "$loop"; fi
	rm -f "$work/image.img"
	rmdir "$work/root" "$work"
}
trap cleanup EXIT

mkdir "$work/root"
xz -dc "$image" > "$work/image.img"
loop="$(losetup --find --show --partscan "$work/image.img")"
udevadm settle
mount -o ro,noload "${loop}p2" "$work/root"
mounted=true
root="$work/root"

test -f "$root/etc/os-release"
if find "$root/etc/ssh" -maxdepth 1 -name 'ssh_host_*_key*' -print -quit | grep -q .; then
	echo "Image contains SSH host keys" >&2
	exit 1
fi
test -x "$root/opt/ao-host/resources/daemon/ao"
test -x "$root/opt/ao-host/resources/acp-runtime/node/bin/node"
test -x "$root/opt/ao-host/resources/tmux/bin/tmux"
test -s "$root/opt/ao-host/REVISION"
test -L "$root/etc/systemd/system/multi-user.target.wants/ao.service"
grep -q '^ao:' "$root/etc/passwd"
echo "$variant image contents verified"

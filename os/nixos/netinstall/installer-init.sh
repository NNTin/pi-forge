#!/bin/sh
# The init of the pi-forge network installer (pi-forge#55), PID 1 of its
# initramfs. It loads the disk drivers, gets an address over DHCP and runs
# pi-forge-install, which asks the pod for this device's install, writes the
# image and its cloud-init files and reports to the pod. The server is named
# on the kernel command line, which the pod writes: pi_forge.server=ADDRESS:PORT.
#
# After an install the Pi reboots, and the pod no longer answers it, so it
# boots its new disk. After a failure it stays up and shows the reason on
# the console, so that a broken install cannot loop. It never exits: the
# kernel would panic and restart it (panic=10).
#
# udhcpc runs this same file as its script, with the event as $1.
# installer-initrd.nix sets PATH to busybox and pi-forge-install, and
# MODULES to the kernel modules it loads, in order.
export PATH=@path@
MODULES=@modules@
IFACE=eth0
FAILURE=/run/pi-forge-install.failed

say() {
	# The kernel log reaches every console: serial and HDMI.
	echo "<5>pi-forge-installer: $*" >/dev/kmsg 2>/dev/null || echo "pi-forge-installer: $*"
}

# udhcpc sets interface, ip, mask and router in the environment.
# shellcheck disable=SC2154
dhcp_event() {
	# udhcpc's script: set the lease's address and route.
	case "$1" in
	deconfig)
		ip addr flush dev "$interface"
		ip link set "$interface" up
		;;
	bound | renew)
		ip addr flush dev "$interface"
		ip addr add "$ip/${mask:-24}" dev "$interface"
		if [ -n "$router" ]; then
			ip route replace default via "${router%% *}" dev "$interface"
		fi
		say "address $ip/${mask:-24} on $interface, router ${router:-none}"
		;;
	esac
	exit 0
}

# Stays up for good, and repeats the reason for whoever looks at the console.
failed() {
	while :; do
		say "INSTALL FAILED: $1"
		say "nothing was rebooted; fix the cause, then power the Pi off and on"
		sleep 60
	done
}

case "$1" in
deconfig | bound | renew | leasefail | nak) dhcp_event "$1" ;;
esac

mkdir -p /proc /sys /dev /run /tmp /mnt
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
say "started, kernel $(uname -r)"

server=""
read -r cmdline </proc/cmdline
for word in $cmdline; do
	case "$word" in
	pi_forge.server=*) server=${word#pi_forge.server=} ;;
	esac
done
[ -n "$server" ] || failed "no pi_forge.server= on the kernel command line"

while read -r module; do
	[ -n "$module" ] || continue
	insmod "$MODULES/$module" || failed "cannot load the kernel module $module"
done <"$MODULES/load"

i=0
while [ ! -e "/sys/class/net/$IFACE" ]; do
	i=$((i + 1))
	[ "$i" -gt 20 ] && failed "no network interface $IFACE"
	sleep 1
done
ip link set lo up
ip link set "$IFACE" up

serial=""
if [ -r /proc/device-tree/serial-number ]; then
	serial=$(tr -d '\000' </proc/device-tree/serial-number)
fi
mac=$(cat "/sys/class/net/$IFACE/address")
say "serial ${serial:-unknown}, MAC $mac, server $server"

udhcpc -i "$IFACE" -s /init -f -q -n -t 10 -T 3 || failed "no DHCP lease on $IFACE"

# Its log goes to the kernel log as well; it reports its failures to the
# pod itself and leaves the reason in $FAILURE.
if pi-forge-install -server "$server" -mac "$mac" -serial "$serial" -failure-file "$FAILURE" 2>/dev/kmsg; then
	say "installed; rebooting into the new disk"
	sync
	reboot -f
	failed "the reboot did not happen"
fi
reason="pi-forge-install stopped without a reason"
[ -s "$FAILURE" ] && read -r reason <"$FAILURE"
failed "$reason"

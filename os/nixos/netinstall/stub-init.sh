#!/bin/sh
# The init of the pi-forge stub installer (pi-forge#54), PID 1 of its
# initramfs. It gets an address over DHCP, tells the server it is up, with
# its serial number and MAC, and powers the Pi off. It writes nothing to any
# disk. The server is named on the kernel command line, which the pod writes:
# pi_forge.server=ADDRESS:PORT, and so is what it does at the end:
# pi_forge.after=poweroff (the default) or reboot.
#
# udhcpc runs this same file as its script, with the event as $1.
# stub.nix sets PATH to busybox. The kernel has the network driver built in.
export PATH=@path@
IFACE=eth0

say() {
	# The kernel log reaches every console: serial and HDMI.
	echo "<5>pi-forge-stub: $*" >/dev/kmsg 2>/dev/null || echo "pi-forge-stub: $*"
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

after=poweroff

stop() {
	say "$1; $after"
	sync
	if [ "$after" = reboot ]; then
		reboot -f
	else
		poweroff -f
	fi
	while :; do sleep 60; done
}

case "$1" in
deconfig | bound | renew | leasefail | nak) dhcp_event "$1" ;;
esac

mkdir -p /proc /sys /dev /tmp /run
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
say "started, kernel $(uname -r)"

# First, so that every failure below ends as pi_forge.after says.
server=""
read -r cmdline </proc/cmdline
for word in $cmdline; do
	case "$word" in
	pi_forge.server=*) server=${word#pi_forge.server=} ;;
	pi_forge.after=reboot) after=reboot ;;
	esac
done
[ -n "$server" ] || stop "no pi_forge.server= on the kernel command line"

i=0
while [ ! -e "/sys/class/net/$IFACE" ]; do
	i=$((i + 1))
	[ "$i" -gt 20 ] && stop "no network interface $IFACE"
	sleep 1
done
ip link set lo up
ip link set "$IFACE" up

serial=""
if [ -r /proc/device-tree/serial-number ]; then
	serial=$(tr -d '\000' </proc/device-tree/serial-number)
fi
if [ -z "$serial" ]; then
	serial=$(sed -n 's/^Serial[[:space:]]*:[[:space:]]*//p' /proc/cpuinfo)
fi
mac=$(cat "/sys/class/net/$IFACE/address")
say "serial ${serial:-unknown}, MAC $mac, server $server"

udhcpc -i "$IFACE" -s /init -f -q -n -t 10 -T 3 || stop "no DHCP lease"

i=0
read -r uptime _ </proc/uptime
until wget -q -O /dev/null -T 10 "http://$server/stub-up?serial=$serial&mac=$mac&uptime=$uptime"; do
	i=$((i + 1))
	[ "$i" -ge 5 ] && stop "the server did not take the stub-up report"
	sleep 2
done
stop "reported stub up to $server"

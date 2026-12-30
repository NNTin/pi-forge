"""dnsmasq's configuration, and the file of the devices it answers.

dnsmasq runs as proxyDHCP and TFTP server on one interface (pi-forge#54).
It answers only the devices in its dhcp-hostsfile, each with the tag
pi-forge-install; every other device gets no answer and boots its own disk.
The server rewrites that file whenever the devices with a pending install
change, and dnsmasq rereads it on SIGHUP.
"""
import threading

# The menu entry the Pi 4 bootloader looks for; CSA 0 is what it sends.
PXE_SERVICE = '0,"Raspberry Pi Boot"'
TAG = "pi-forge-install"


def config(network, tftp_root, run_dir, hosts_path):
    """The dnsmasq configuration: proxyDHCP and TFTP on network's address."""
    lines = [
        "# Written by pi_forge_netinstall.py at start; see netinstall/README.md.",
        # No DNS server.
        "port=0",
        # The interface's IPv4 address only: with interface= dnsmasq would
        # also bind TFTP to loopback and to the interface's IPv6 addresses.
        # DHCP still runs on that one interface.
        f"listen-address={network.ip}",
        "bind-interfaces",
        "keep-in-foreground",
        "log-facility=-",
        "log-dhcp",
        # No PID file: dnsmasq would need CHOWN for it.
        "pid-file=",
        # Proxy mode: the router keeps handing out the addresses; dnsmasq
        # only adds the boot server to its answers.
        f"dhcp-range={network.network.network_address},proxy",
        # Proxy mode leases nothing, but dnsmasq opens the file anyway, and
        # the root file system is read-only.
        f"dhcp-leasefile={run_dir}/dnsmasq.leases",
        # Only the devices in this file get the boot server. Everyone else,
        # PCs with network boot included, gets no answer from this pod.
        f"dhcp-hostsfile={hosts_path}",
        # Without this, proxy mode answers every PXE client with an offer
        # that has no boot service, measured on the spare Pi 4 (#54): the
        # untagged ones must get nothing at all.
        f"dhcp-ignore=tag:!{TAG}",
        f"pxe-service=tag:{TAG},{PXE_SERVICE}",
        "enable-tftp",
        # The Pi 4 asks for <serial>/start4.elf first and falls back to the
        # root; log-dhcp and the TFTP log show both requests.
        f"tftp-root={tftp_root}",
    ]
    return "\n".join(lines) + "\n"


def hosts_lines(macs):
    """The dhcp-hostsfile entries of the devices that get the installer."""
    return "".join(f"{mac},set:{TAG}\n" for mac in macs)


class Hosts:
    """The dhcp-hostsfile: the devices dnsmasq answers.

    reload makes dnsmasq reread it: None until dnsmasq runs, which reads
    the file at its start, then SIGHUP. A failed reload is logged and tried
    again with the next call.
    """

    def __init__(self, path, log, reload=None):
        self.path, self.log, self.reload = path, log, reload
        self.macs = None
        # dnsmasq may not have read what the file holds.
        self.stale = False
        self.lock = threading.Lock()

    def started(self, reload):
        """dnsmasq started, and read the file as it is; reload signals it."""
        with self.lock:
            self.reload, self.stale = reload, False

    def set(self, macs):
        """Answer exactly these devices; whether the file changed."""
        macs = tuple(sorted(macs))
        with self.lock:
            changed = macs != self.macs
            if changed:
                # In place: the server runs as dnsmasq's user and cannot
                # create files in the run directory, which root owns.
                self.path.write_text(hosts_lines(macs), encoding="utf-8")
                self.macs = macs
                self.stale = True
            if self.stale and self.reload is not None:
                try:
                    self.reload()
                    self.stale = False
                except OSError as error:
                    self.log("reload-failed", error=str(error))
            return changed

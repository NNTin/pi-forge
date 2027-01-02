# The pi-forge network install server (pi-forge#30, #57): dnsmasq as
# proxyDHCP and TFTP server, the installer it serves, and the HTTP service of
# pi_forge_netinstall.py. It holds no device settings, keys or credentials:
# those come from the cluster at run time. CI copies the installer, built
# from os/nixos, into installer/ first. The device settings' schema and the
# cloud-init rendering come from shared/, as a build context of its own:
#
#   docker build --build-context shared=shared netinstall/server
FROM alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2

# dnsmasq 2.91 is the version whose capabilities were measured
# (NNTin/lair.nntin.xyz#31). The chart's fsGroup is the group of its user.
# py3-cryptography checks the agents' ed25519 signatures.
RUN apk add --no-cache 'dnsmasq~2.91' python3 py3-yaml py3-cryptography \
    && dnsmasq --version | head -n 1 \
    && python3 -c 'from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey' \
    && test "$(id -u dnsmasq):$(id -g dnsmasq)" = 100:101

COPY --chmod=0644 agents.py devices_view.py dnsmasq_config.py http_service.py image_cache.py install_state.py \
    kube_api.py releases.py rollouts.py /usr/lib/pi-forge-netinstall/
COPY --from=shared --chmod=0644 netinstall_devices.py imager_cloudinit.py imager_settings.py /usr/lib/pi-forge-netinstall/
COPY --chmod=0755 pi_forge_netinstall.py /usr/lib/pi-forge-netinstall/
# The root file system is read-only at run time: compile now. Python finds
# the modules next to the script the link points to.
RUN python3 -m compileall -q /usr/lib/pi-forge-netinstall \
    && ln -s /usr/lib/pi-forge-netinstall/pi_forge_netinstall.py /usr/local/bin/pi-forge-netinstall
COPY installer/ /usr/share/pi-forge-netinstall/installer/

LABEL org.opencontainers.image.source="https://github.com/NNTin/pi-forge" \
      org.opencontainers.image.description="pi-forge network install server: proxyDHCP, TFTP and HTTP for Raspberry Pi 4"

# 67, 69 and 4011 over UDP, the HTTP port over TCP; hostNetwork in the chart.
ENTRYPOINT ["/usr/local/bin/pi-forge-netinstall"]
CMD ["serve"]

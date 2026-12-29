# The pi-forge network install server (pi-forge#54): dnsmasq as proxyDHCP and
# TFTP server, and the HTTP endpoint of pi_forge_netinstall.py. It holds no
# device settings, keys or credentials: those come from the cluster at run
# time. CI copies the stub installer, built from os/nixos, into stub/ first.
FROM alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2

# dnsmasq 2.91 is the version whose capabilities were measured
# (NNTin/lair.nntin.xyz#31).
RUN apk add --no-cache 'dnsmasq~2.91' python3 \
    && dnsmasq --version | head -n 1

COPY --chmod=0755 pi_forge_netinstall.py /usr/local/bin/pi-forge-netinstall
COPY stub/ /usr/share/pi-forge-netinstall/stub/

LABEL org.opencontainers.image.source="https://github.com/NNTin/pi-forge" \
      org.opencontainers.image.description="pi-forge network install server: proxyDHCP, TFTP and HTTP for Raspberry Pi 4"

# 67, 69 and 4011 over UDP, the HTTP port over TCP; hostNetwork in the chart.
ENTRYPOINT ["/usr/local/bin/pi-forge-netinstall"]
CMD ["serve"]

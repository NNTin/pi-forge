# The pi-forge control page (pi-forge#88): the page behind Traefik and
# Authentik that lists the Pis and starts rollouts. It holds no device
# settings, keys or credentials: it reads the netinstall chart's ConfigMaps
# and writes the approvals and the rollouts Secret at run time. It reads the
# formats with the netinstall server's modules and the device settings'
# schema, each from a build context of its own:
#
#   docker build --build-context server=netinstall/server --build-context shared=shared netinstall/control
# libxcrypt, whose crypt_rn hashes a typed login password as Imager does
# (pi-forge#118): Alpine has no libxcrypt package, and musl's crypt has no
# yescrypt. A release of its own, checked against its SHA-256, built with
# only the two methods Imager's cryptPassword uses and without the
# glibc-compatible API, so its soname is libcrypt.so.2.
FROM alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2 AS libxcrypt
ARG LIBXCRYPT_VERSION=4.5.2
ARG LIBXCRYPT_SHA256=71513a31c01a428bccd5367a32fd95f115d6dac50fb5b60c779d5c7942aec071
RUN apk add --no-cache build-base linux-headers perl \
    && wget -q -O /tmp/libxcrypt.tar.xz \
        "https://github.com/besser82/libxcrypt/releases/download/v${LIBXCRYPT_VERSION}/libxcrypt-${LIBXCRYPT_VERSION}.tar.xz" \
    && echo "${LIBXCRYPT_SHA256}  /tmp/libxcrypt.tar.xz" | sha256sum -c - \
    && mkdir /tmp/libxcrypt && tar -xJf /tmp/libxcrypt.tar.xz -C /tmp/libxcrypt --strip-components=1 \
    && cd /tmp/libxcrypt \
    && ./configure --prefix=/usr/local --enable-hashes=yescrypt,sha256crypt --enable-obsolete-api=no \
        --disable-static \
    && make -j2 \
    && make check -j2 \
    && make install-strip \
    && test -e /usr/local/lib/libcrypt.so.2

FROM alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2

# PyYAML for the device settings' schema, cryptography for the agents'
# module, which the page reads the agents with.
RUN apk add --no-cache python3 py3-yaml py3-cryptography

COPY --from=server --chmod=0644 agents.py devices_view.py install_state.py kube_api.py releases.py rollouts.py \
    /usr/lib/pi-forge-control/
COPY --from=libxcrypt /usr/local/lib/libcrypt.so.2 /usr/local/lib/
COPY --from=shared --chmod=0644 netinstall_devices.py imager_cloudinit.py imager_password.py imager_settings.py \
    libxcrypt.py /usr/lib/pi-forge-control/
COPY --chmod=0644 control_state.py control_web.py rollout_form.py /usr/lib/pi-forge-control/
COPY --chmod=0755 pi_forge_control.py /usr/lib/pi-forge-control/
# The root file system is read-only at run time: compile now, and check
# that every module the page imports is here, and that a password it hashes
# verifies with libxcrypt for both of Imager's methods.
RUN python3 -m compileall -q /usr/lib/pi-forge-control \
    && ln -s /usr/lib/pi-forge-control/pi_forge_control.py /usr/local/bin/pi-forge-control \
    && python3 -I -c 'import sys; sys.path.insert(0, "/usr/lib/pi-forge-control"); import pi_forge_control' \
    && python3 -I -c 'import sys; sys.path.insert(0, "/usr/lib/pi-forge-control"); \
from imager_password import hash_password; from libxcrypt import crypt; \
hashes = [hash_password("build-check", date) for date in ("2024-01-01", "2022-12-31")]; \
assert hashes[0].startswith("$y$jB5$") and hashes[1].startswith("$5$"); \
assert all(crypt("build-check", h) == h and crypt("other", h) != h for h in hashes)'

LABEL org.opencontainers.image.source="https://github.com/NNTin/pi-forge" \
      org.opencontainers.image.description="pi-forge control page: the Pis of the network install, behind Authentik"

# nobody: the page needs no privilege and no file of its own.
USER 65534:65534
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/pi-forge-control"]
CMD ["serve"]

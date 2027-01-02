# The pi-forge control page (pi-forge#88): the page behind Traefik and
# Authentik that lists the Pis and starts rollouts. It holds no device
# settings, keys or credentials: it reads the netinstall chart's ConfigMaps
# and writes the approvals and the rollouts Secret at run time. It reads the
# formats with the netinstall server's modules and the device settings'
# schema, each from a build context of its own:
#
#   docker build --build-context server=netinstall/server --build-context shared=shared netinstall/control
FROM alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2

# PyYAML for the device settings' schema, cryptography for the agents'
# module, which the page reads the agents with.
RUN apk add --no-cache python3 py3-yaml py3-cryptography

COPY --from=server --chmod=0644 agents.py devices_view.py install_state.py kube_api.py releases.py rollouts.py \
    /usr/lib/pi-forge-control/
COPY --from=shared --chmod=0644 netinstall_devices.py imager_cloudinit.py imager_settings.py /usr/lib/pi-forge-control/
COPY --chmod=0644 control_state.py control_web.py rollout_form.py /usr/lib/pi-forge-control/
COPY --chmod=0755 pi_forge_control.py /usr/lib/pi-forge-control/
# The root file system is read-only at run time: compile now, and check
# that every module the page imports is here.
RUN python3 -m compileall -q /usr/lib/pi-forge-control \
    && ln -s /usr/lib/pi-forge-control/pi_forge_control.py /usr/local/bin/pi-forge-control \
    && python3 -I -c 'import sys; sys.path.insert(0, "/usr/lib/pi-forge-control"); import pi_forge_control'

LABEL org.opencontainers.image.source="https://github.com/NNTin/pi-forge" \
      org.opencontainers.image.description="pi-forge control page: the Pis of the network install, behind Authentik"

# nobody: the page needs no privilege and no file of its own.
USER 65534:65534
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/pi-forge-control"]
CMD ["serve"]

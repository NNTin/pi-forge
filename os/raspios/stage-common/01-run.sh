#!/bin/bash -e
# What every Raspberry Pi OS image gets, whatever its variant: the build
# copies this directory into the variant's stage as 01-pi-forge, with the
# image identity that build-os.yml wrote and the agent it built in files/.

install -D -m 644 files/image.json "${ROOTFS_DIR}/etc/pi-forge/image.json"
# The agent (pi-forge#89) and its units. No state: the agent makes its key on
# the device, and its state directory is made when the service first starts.
install -m 755 files/pi-forge-agent "${ROOTFS_DIR}/usr/bin/pi-forge-agent"
install -m 644 files/pi-forge-agent.service files/pi-forge-agent.path "${ROOTFS_DIR}/etc/systemd/system/"

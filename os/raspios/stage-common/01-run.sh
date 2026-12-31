#!/bin/bash -e
# What every Raspberry Pi OS image gets, whatever its variant: the build
# copies this directory into the variant's stage as 01-pi-forge, with the
# image identity that build-os.yml wrote in files/.

install -D -m 644 files/image.json "${ROOTFS_DIR}/etc/pi-forge/image.json"

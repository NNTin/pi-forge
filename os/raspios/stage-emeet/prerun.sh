#!/bin/bash -e

# Not copy_previous: that copies stage-ao, and this image must not contain AO.
# Start from Raspberry Pi OS Lite (stage2), with the rsync options it uses.
if [ ! -d "${ROOTFS_DIR}" ]; then
	mkdir -p "${ROOTFS_DIR}"
	rsync -aHAXx --numeric-ids --exclude var/cache/apt/archives "${WORK_DIR}/stage2/rootfs/" "${ROOTFS_DIR}/"
fi

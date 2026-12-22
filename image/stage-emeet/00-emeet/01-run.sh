#!/bin/bash -e

install -m 755 files/emeet-pixyd "${ROOTFS_DIR}/usr/bin/emeet-pixyd"
install -D -m 644 files/LICENSE "${ROOTFS_DIR}/usr/share/doc/emeet-pixyd/copyright"
install -D -m 644 files/70-emeet-pixy.rules "${ROOTFS_DIR}/etc/udev/rules.d/70-emeet-pixy.rules"
install -D -m 644 files/emeet-pixyd.service "${ROOTFS_DIR}/etc/systemd/user/emeet-pixyd.service"
# Start the service account's user manager, and so the daemon, at boot.
install -D -m 644 /dev/null "${ROOTFS_DIR}/var/lib/systemd/linger/pixy"

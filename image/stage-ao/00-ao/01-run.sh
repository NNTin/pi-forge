#!/bin/bash -e
set -o pipefail

install -d "${ROOTFS_DIR}/opt/ao-host" "${ROOTFS_DIR}/etc/systemd/system"
tar -xzf files/ao-host-linux-arm64.tar.gz -C "${ROOTFS_DIR}/opt/ao-host"
install -m 644 files/ao.service "${ROOTFS_DIR}/etc/systemd/system/ao.service"
install -m 644 files/ao-revision "${ROOTFS_DIR}/opt/ao-host/REVISION"

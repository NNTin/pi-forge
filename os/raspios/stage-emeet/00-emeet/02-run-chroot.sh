#!/bin/bash -e

# The service account: no password, no login.
useradd --system --user-group --groups video,audio --home-dir /var/lib/pixy --create-home --shell /usr/sbin/nologin pixy
systemctl --global enable emeet-pixyd.service

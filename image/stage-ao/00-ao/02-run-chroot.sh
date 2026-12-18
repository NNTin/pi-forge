#!/bin/bash -e

useradd --system --user-group --home-dir /var/lib/ao --create-home --shell /usr/sbin/nologin ao
systemctl enable ao.service

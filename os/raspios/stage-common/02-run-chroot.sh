#!/bin/bash -e

# Only the path unit: it starts pi-forge-agent.service once the agent is
# configured. Until then nothing runs.
systemctl enable pi-forge-agent.path

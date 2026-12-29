---
name: emeet-pixy-camera
description: Connect this Linux development machine over SSH to Raspberry Pis running the pi-forge EMEET images (Raspberry Pi OS EMEET or NixOS EMEET), which run emeet-pixyd for an EMEET PIXY camera, and use the camera's web UI, HTTP API and command line. Use when the user asks to set up or connect to a camera, an EMEET PIXY or an emeet-pixyd host, to open or close a camera tunnel, to control the camera, or asks what this machine's public key for the cameras is.
---

# EMEET PIXY camera on a pi-forge Pi

The pi-forge EMEET images run emeet-pixyd, built from one pinned commit of the
fork [NNTin/emeet-pixyd](https://github.com/NNTin/emeet-pixyd), as the locked
service account `pixy`. The fork makes no releases: pi-forge keeps the commit
and its version label in `shared/pins.json` (`emeet-pixyd.commit` and
`emeet-pixyd.version`, such as `v0.7.0-721-g4a4352d`), and both image families
report that label in `emeet-pixyd --version`. To move the images to another commit of the fork, run the
**Pin emeet-pixyd** workflow of pi-forge (`.github/workflows/emeet-pixyd-pin.yml`,
see pi-forge's README, "Updating the emeet-pixyd pin"); the change reaches a Pi
with a new image or, on NixOS, a rebuild. This skill changes neither. The daemon listens on the Pi's
`127.0.0.1:8090` only and has no authentication. This skill reaches it from this
machine over SSH with a key of its own.

Scope:

- The skill works on this machine only: its key, `~/.ssh/config` and the tunnels
  it starts. It never changes the Pi, the image or Imager.
- Whoever flashed the Pi chose its authorized SSH keys in Imager. Every
  development machine has its own key, so this machine's public key must be
  authorized on each Pi it connects to. Tell the user the key; do not try to
  install it on the Pi.
- This skill has not been tested with real hardware, a real Pi or a real camera.
  Its tests use a fake ssh.

Run the scripts from this skill's `scripts/` directory (`<skill>` below). They
need Linux and the OpenSSH client.

## The key

`~/.ssh/emeet-pixy-camera_ed25519` (and `.pub`) is this machine's key for the
cameras. Do not use, show or change any other key.

- `<skill>/scripts/pubkey` prints the public key and its fingerprint, creating
  the key first if it is missing (no passphrase, ssh-keygen's default comment
  `user@host`). Use it when the user asks for the public key.

## Set up a camera

`<skill>/scripts/setup USER@HOST[:PORT]`

- `USER` is the login user chosen in Imager. `pixy` is refused: it is the locked
  service account. `PORT` defaults to 22. Use a host name or IPv4 address; IPv6
  literals are not supported.
- Appends, without asking, an entry `Host pixy-HOST` to `~/.ssh/config` between
  marker comments (`# >>> emeet-pixy-camera skill: ...`), with the user, port,
  this key, `IdentitiesOnly yes` and `StrictHostKeyChecking accept-new`.
- Running it again for the same host replaces only that marked entry. If any
  other entry, in `~/.ssh/config` or a file it includes, already names
  `pixy-HOST`, it changes nothing and prints that entry: tell the user and let
  them decide.
- It warns when an earlier entry (such as `Host *`) overrides a value, since ssh
  uses the first value it finds.

After setup, remind the user that this machine's public key (printed by setup)
must be authorized for that user on the Pi. If a reflashed Pi has new host keys,
ssh refuses to connect; remove the old one with the `ssh-keygen -R ...` command
setup prints, after the user confirms the Pi was reflashed.

## See what is configured

`<skill>/scripts/ssh-info` lists the entries this skill wrote: alias, user,
host name, port and identity file as ssh resolves them (`ssh -G`), whether the
key file exists, and the URL of an open tunnel. Entries the user wrote by hand
are not listed.

Test the login: `ssh pixy-HOST true`. "Permission denied (publickey)" means the
key is not authorized on the Pi for that user.

## Tunnels

`<skill>/scripts/tunnel open ALIAS`, `tunnel close ALIAS`, `tunnel list [ALIAS]`

- One tunnel per camera, shared by every worktree and agent on this machine:
  `open` reuses a running tunnel and prints its URL, `http://127.0.0.1:PORT`.
  The local port is chosen when the tunnel opens, so tunnels to several cameras
  do not collide. Always take the URL from `open`, `list` or `ssh-info`; do not
  assume a port.
- A tunnel stays open until `close`. Close a tunnel only when the user asks, or
  when you opened it for a one-off task and nobody else uses it: other agents
  may share it.
- State is kept in `${XDG_STATE_HOME:-~/.local/state}/emeet-pixy-camera/`. Every
  script run removes records of tunnels whose ssh process exited or no longer
  listens; scripts only stop ssh processes they started.
- The tunnel is bound to 127.0.0.1, but the camera API has no authentication:
  any local user or process on this machine can control the camera while it is
  open.

## Using the camera

### Web UI and HTTP API (through the tunnel)

With `URL` from `tunnel open`:

- Web UI: `URL/` (live preview, modes, PTZ, presets). Give the user the URL.
- JSON: `curl -s URL/api/status` (camera state, `online`, `controllable`,
  `auto`, `audio`, `gesture`, `version`, `degraded` and `reasons`) and
  `curl -s URL/api/health`.
- Images: `URL/api/snapshot` (one JPEG), `URL/api/stream` (MJPEG stream). The
  stream answers 503 when no camera is attached.
- Actions (POST, no body): `/api/track`, `/api/idle`, `/api/privacy`,
  `/api/toggle-privacy`, `/api/center`, `/api/sync`, `/api/probe`,
  `/api/gesture` and `/api/auto` (toggles), `/api/audio/{nc|live|org}`,
  `/api/tracking/{face|halfbody|fullbody}`, `/api/preset/{load|delete|push}/NAME`,
  `/api/preset/save/NAME`, `/api/preset/pull`. For example
  `curl -s -X POST URL/api/privacy`. These are the web UI's Datastar endpoints:
  they answer with a server-sent event carrying HTML, not JSON, so read
  `/api/status` afterwards to see the result.
- `/api/ptz/{axis}` and `/api/speed/{axis}` take the UI's Datastar signals; use
  the command line for pan, tilt, zoom and speed instead.
- emeet-pixyd v0.7.0 serves no OpenAPI document (`/openapi.json` does not
  exist). The routes above are from its source (`handlers.go`, `newWebMux`).

### Command line (over SSH)

The control socket belongs to `pixy` (mode 0600), so the command line runs as
`pixy` through sudo. The state directory, and so the socket, differs between
the images. Check which image it is with `ssh ALIAS 'test -e /etc/NIXOS && echo nixos || echo raspios'`.

Raspberry Pi OS EMEET (state in `pixy`'s runtime directory):

```sh
ssh ALIAS 'sudo -n -u pixy env EMEET_PIXYD_STATE_DIR="/run/user/$(id -u pixy)/emeet-pixyd" emeet-pixyd status'
```

NixOS EMEET (the module keeps the daemon's default state directory,
`/run/emeet-pixyd`, and does not put `emeet-pixyd` on the PATH; take the binary
from the running daemon):

```sh
ssh ALIAS 'sudo -n -u pixy sh -c '\''exec "$(readlink /proc/$(pgrep -u pixy -x emeet-pixyd)/exe)" "$@"'\'' - status'
```

Replace `status` with any command, for example `track`, `idle`, `privacy`,
`center`, `audio nc`, `pan 10`, `tilt rel+5`, `zoom 2`, `tracking face`,
`preset list`, `preset save NAME`, `preset load NAME`, `battery`, `device`,
`version`. `emeet-pixyd --help` lists them all. Run whatever camera command the
user asks for. `preset push` moves the camera physically.

On the Pi, `sudo journalctl _SYSTEMD_USER_UNIT=emeet-pixyd.service` shows the
daemon's logs.

sudo may ask for a password. Imager 2.0.11 and later write `sudo: null`, which
removes the default user's passwordless sudo, unless "Enable passwordless sudo"
was ticked when the card was written; the pi-forge entries offer that option.
Without it, sudo asks for the login user's password, and is not possible if the
user set only an SSH key and no password.
`sudo -n` fails instead of waiting for a password; if it reports that a password
is required, use the HTTP API through the tunnel, which needs no sudo, or ask
the user to run the command in their own terminal with `ssh -t ALIAS 'sudo ...'`.
This has not been tested on a real Pi.

### NixOS EMEET: HTTPS on the LAN

The NixOS EMEET image also serves the web UI and API over HTTPS on port 443 to
its LAN allowlist, with a self-signed certificate created on the device. The
tunnel works on both images and is what this skill uses. See
[pi-forge#19](https://github.com/NNTin/pi-forge/issues/19) (the images expose
the UI differently) and
[pi-forge#20](https://github.com/NNTin/pi-forge/issues/20) (the self-signed
certificate).

## Tests

`sh <skill>/tests/run.sh` runs every script with a temporary HOME and a fake ssh
(no network, no Pi). It needs the OpenSSH client tools and perl.

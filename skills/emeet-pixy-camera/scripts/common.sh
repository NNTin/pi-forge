# Shared helpers for the emeet-pixy-camera skill. Sourced, not executed.
# POSIX sh, Linux only (uses /proc).
# shellcheck shell=sh

set -eu
umask 077

SKILL_NAME=emeet-pixy-camera
KEY="$HOME/.ssh/${SKILL_NAME}_ed25519"
# Written into ~/.ssh/config exactly like this; ssh expands the tilde itself.
# Used by setup, which sources this file.
# shellcheck disable=SC2034,SC2088
KEY_CONFIG="~/.ssh/${SKILL_NAME}_ed25519"
SSH_CONFIG="$HOME/.ssh/config"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/$SKILL_NAME"
TUNNEL_DIR="$STATE_DIR/tunnels"
LOCK_DIR="$STATE_DIR/locks"
# Where emeet-pixyd listens on the Pi (loopback only, on both images).
REMOTE_ADDR=127.0.0.1:8090
# Marker lines around every ~/.ssh/config entry this skill writes.
MARK_BEGIN="# >>> $SKILL_NAME skill:"
MARK_END="# <<< $SKILL_NAME skill:"

die() {
	printf '%s: %s\n' "${0##*/}" "$*" >&2
	exit 1
}

say() {
	printf '%s\n' "$*"
}

# An alias, host name or user name this skill handles: letters, digits, dot,
# underscore and hyphen, not starting with a hyphen.
is_name() {
	case "$1" in
	'' | -* | *[!A-Za-z0-9._-]*) return 1 ;;
	*) return 0 ;;
	esac
}

ensure_dirs() {
	mkdir -p "$TUNNEL_DIR" "$LOCK_DIR"
	chmod 700 "$STATE_DIR" "$TUNNEL_DIR" "$LOCK_DIR"
}

ensure_ssh_dir() {
	mkdir -p "$HOME/.ssh"
	chmod 700 "$HOME/.ssh"
}

pid_alive() {
	[ -n "$1" ] && kill -0 "$1" 2>/dev/null
}

# ---- Locks: a directory created with mkdir (atomic), holding the owner's pid.

# lock_acquire NAME [TRIES]: wait up to TRIES seconds (default 60).
lock_acquire() {
	_l="$LOCK_DIR/$1.lock"
	_tries=${2:-60}
	while :; do
		if mkdir "$_l" 2>/dev/null; then
			printf '%s\n' "$$" >"$_l/pid"
			return 0
		fi
		_owner=$(cat "$_l/pid" 2>/dev/null || true)
		if [ -n "$_owner" ] && ! pid_alive "$_owner"; then
			# The owner died without releasing it. Re-read just before removing,
			# so a lock another caller took in the meantime is left alone.
			if [ "$(cat "$_l/pid" 2>/dev/null || true)" = "$_owner" ]; then
				rm -rf "$_l"
				continue
			fi
		elif [ -z "$_owner" ] && [ -n "$(find "$_l" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then
			# Created but never given a pid (the owner died at once).
			rm -rf "$_l"
			continue
		fi
		_tries=$((_tries - 1))
		[ "$_tries" -gt 0 ] || return 1
		sleep 1
	done
}

lock_release() {
	_l="$LOCK_DIR/$1.lock"
	if [ "$(cat "$_l/pid" 2>/dev/null || true)" = "$$" ]; then
		rm -rf "$_l"
	fi
}

# ---- Key ----

# Create the dedicated key if it is missing. Touches no other key.
ensure_key() {
	ensure_ssh_dir
	ensure_dirs
	lock_acquire key || die "another run holds the key lock ($LOCK_DIR/key.lock)"
	if [ ! -f "$KEY" ]; then
		# Default comment (user@host). -N "": the agent uses it unattended.
		ssh-keygen -q -t ed25519 -N "" -f "$KEY" </dev/null >/dev/null ||
			{ lock_release key; die "ssh-keygen failed to create $KEY"; }
		say "Created $KEY"
	elif [ ! -f "$KEY.pub" ]; then
		ssh-keygen -y -f "$KEY" >"$KEY.pub" </dev/null ||
			{ lock_release key; die "cannot derive $KEY.pub from $KEY"; }
	fi
	chmod 600 "$KEY"
	chmod 644 "$KEY.pub"
	lock_release key
}

# ---- ~/.ssh/config: entries this skill wrote ----

# Print the aliases of the marked entries in ~/.ssh/config, one per line.
marked_aliases() {
	[ -f "$SSH_CONFIG" ] || return 0
	awk -v b="$MARK_BEGIN" -v e="$MARK_END" '
		index($0, b " ") == 1 { split(substr($0, length(b) + 2), f, " "); open = f[1]; next }
		index($0, e " ") == 1 { split(substr($0, length(e) + 2), f, " "); if (open != "" && f[1] == open) print open; open = ""; next }
	' "$SSH_CONFIG"
}

is_marked_alias() {
	marked_aliases | grep -qxF -- "$1"
}

# ---- Tunnel records: $TUNNEL_DIR/<alias>, lines of key=value ----

record_get() { # FILE KEY
	sed -n "s/^$2=//p" "$1" 2>/dev/null | head -n 1
}

# The inode of the socket listening on 127.0.0.1:PORT, or nothing.
listen_inode() {
	_hex=$(printf '0100007F:%04X' "$1")
	awk -v a="$_hex" '$2 == a && $4 == "0A" { print $10; exit }' /proc/net/tcp 2>/dev/null
}

# Does process PID hold socket INODE?
pid_has_socket() {
	for _fd in /proc/"$1"/fd/*; do
		[ "$(readlink "$_fd" 2>/dev/null || true)" = "socket:[$2]" ] && return 0
	done
	return 1
}

# The exact ssh command line this skill starts for a tunnel, NUL-separated
# arguments joined with spaces. Used to recognise our own processes.
tunnel_args() { # ALIAS PORT
	printf '%s' "-f -N -o ExitOnForwardFailure=yes -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -o ControlMaster=no -o ControlPath=none -L 127.0.0.1:$2:$REMOTE_ADDR -- $1"
}

# Is PID an ssh process this skill started for ALIAS on PORT?
pid_is_our_ssh() { # PID ALIAS PORT
	[ -r "/proc/$1/cmdline" ] || return 1
	_cmd=$(tr '\0' ' ' <"/proc/$1/cmdline" | sed 's/ *$//')
	_argv0=${_cmd%% *}
	[ "${_argv0##*/}" = ssh ] || return 1
	[ "${_cmd#* }" = "$(tunnel_args "$2" "$3")" ]
}

# Status of a record: live, dead (no such process, or not ours) or deaf (our
# ssh is running but no longer listens on its port).
record_status() { # FILE
	_pid=$(record_get "$1" pid)
	_port=$(record_get "$1" port)
	_alias=$(record_get "$1" alias)
	pid_alive "$_pid" || { echo dead; return; }
	pid_is_our_ssh "$_pid" "$_alias" "$_port" || { echo dead; return; }
	_ino=$(listen_inode "$_port")
	if [ -n "$_ino" ] && pid_has_socket "$_pid" "$_ino"; then echo live; else echo deaf; fi
}

# Stop the ssh process of a record, only after checking it is ours.
record_kill() { # FILE
	_pid=$(record_get "$1" pid)
	_port=$(record_get "$1" port)
	_alias=$(record_get "$1" alias)
	if pid_alive "$_pid" && pid_is_our_ssh "$_pid" "$_alias" "$_port"; then
		kill "$_pid" 2>/dev/null || true
		_n=0
		while pid_alive "$_pid" && [ "$_n" -lt 50 ]; do
			sleep 0.1 2>/dev/null || sleep 1
			_n=$((_n + 1))
		done
	fi
}

# Remove records of tunnels that are gone; stop our ssh if it went deaf.
# Records whose lock is held are being worked on and are skipped.
prune() {
	ensure_dirs
	for _rec in "$TUNNEL_DIR"/*; do
		[ -f "$_rec" ] || continue
		case "$_rec" in
		*.log) continue ;;
		*.tmp.*)
			_tp=${_rec##*.tmp.}
			pid_alive "$_tp" || rm -f "$_rec"
			continue
			;;
		esac
		_a=${_rec##*/}
		lock_acquire "tunnel-$_a" 1 || continue
		case $(record_status "$_rec") in
		dead) rm -f "$_rec" "$_rec.log" ;;
		deaf) record_kill "$_rec"; rm -f "$_rec" "$_rec.log" ;;
		esac
		lock_release "tunnel-$_a"
	done
	# Logs without a record belong to tunnels that are gone.
	for _log in "$TUNNEL_DIR"/*.log; do
		[ -f "$_log" ] || continue
		[ -f "${_log%.log}" ] || {
			_a=${_log##*/}
			_a=${_a%.log}
			lock_acquire "tunnel-$_a" 1 || continue
			[ -f "${_log%.log}" ] || rm -f "$_log"
			lock_release "tunnel-$_a"
		}
	done
	# Locks left by dead processes.
	for _l in "$LOCK_DIR"/*.lock; do
		[ -d "$_l" ] || continue
		_owner=$(cat "$_l/pid" 2>/dev/null || true)
		[ -n "$_owner" ] && ! pid_alive "$_owner" &&
			[ "$(cat "$_l/pid" 2>/dev/null || true)" = "$_owner" ] && rm -rf "$_l"
	done
	return 0
}

# The URL of a live tunnel to ALIAS, or nothing.
tunnel_url() {
	_rec="$TUNNEL_DIR/$1"
	[ -f "$_rec" ] || return 0
	[ "$(record_status "$_rec")" = live ] || return 0
	printf 'http://127.0.0.1:%s\n' "$(record_get "$_rec" port)"
}

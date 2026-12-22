#!/bin/sh
# Tests for the emeet-pixy-camera scripts. Each case runs with a temporary HOME
# and a fake ssh (tests/fake-bin/ssh): no network, no Pi, no real tunnels.
# Needs: OpenSSH client tools (ssh -G and ssh-keygen run locally), perl.
# Usage: sh tests/run.sh
set -u

here=$(cd "$(dirname "$0")" && pwd)
scripts=$(cd "$here/../scripts" && pwd)
REAL_SSH=$(command -v ssh) || { echo "ssh not found" >&2; exit 1; }
export REAL_SSH
PATH="$here/fake-bin:$PATH"
export PATH
unset XDG_STATE_HOME SSH_AUTH_SOCK

fails=0
out=
passes=0
tmp_root=$(mktemp -d)
started_pids=

cleanup() {
	# Stop only fake tunnels these tests started.
	for p in $started_pids; do kill "$p" 2>/dev/null; done
	for r in "$tmp_root"/*/state/emeet-pixy-camera/tunnels/* "$tmp_root"/*/.local/state/emeet-pixy-camera/tunnels/*; do
		[ -f "$r" ] || continue
		p=$(sed -n 's/^pid=//p' "$r")
		[ -n "$p" ] && grep -q 'fake-tunnel\|^ssh' "/proc/$p/cmdline" 2>/dev/null && kill "$p" 2>/dev/null
	done
	rm -rf "$tmp_root"
}
trap cleanup EXIT

new_home() {
	HOME=$(mktemp -d "$tmp_root/home.XXXXXX")
	export HOME
	unset XDG_STATE_HOME
	STATE="$HOME/.local/state/emeet-pixy-camera"
	FAKE_SSH_LOG="$HOME/ssh-calls"
	export FAKE_SSH_LOG
	unset FAKE_SSH_FAIL
}

ok() { passes=$((passes + 1)); printf 'ok   %s\n' "$1"; }
fail() { fails=$((fails + 1)); printf 'FAIL %s\n' "$1"; [ -n "${2:-}" ] && printf '%s\n' "$2" | sed 's/^/     /'; }
mode() { stat -c %a "$1"; }
run() { # SCRIPT ARGS... -> $out, $rc
	_script=$1
	shift
	out=$("$scripts/$_script" "$@" 2>&1)
	rc=$?
}
port_of() { sed -n 's/^port=//p' "$STATE/tunnels/$1"; }
pid_of() { sed -n 's/^pid=//p' "$STATE/tunnels/$1"; }
remember_pid() { started_pids="$started_pids $1"; }

# ---------------------------------------------------------------- key

new_home
run pubkey
if [ "$rc" = 0 ] && [ -f "$HOME/.ssh/emeet-pixy-camera_ed25519" ]; then ok "pubkey creates the key when missing"; else fail "pubkey creates the key when missing" "$out"; fi
if [ "$(mode "$HOME/.ssh")" = 700 ] && [ "$(mode "$HOME/.ssh/emeet-pixy-camera_ed25519")" = 600 ]; then ok ".ssh is 0700, private key 0600"; else fail ".ssh is 0700, private key 0600" "$out"; fi
pub=$(cat "$HOME/.ssh/emeet-pixy-camera_ed25519.pub")
if sh -c 'printf "%s\n" "$1" | grep -qxF -- "$2"' _ "$out" "$pub"; then ok "pubkey prints the public key"; else fail "pubkey prints the public key" "$out"; fi
if sh -c 'printf "%s\n" "$1" | grep -q "^256 SHA256:.*(ED25519)$"' _ "$out"; then ok "pubkey prints the fingerprint"; else fail "pubkey prints the fingerprint" "$out"; fi
comment=${pub#* * }
if [ "$comment" = "$(id -un)@$(hostname)" ]; then ok "key has ssh-keygen's default comment (user@host)"; else fail "key has ssh-keygen's default comment (user@host)" "$out"; fi
fp1=$(ssh-keygen -l -f "$HOME/.ssh/emeet-pixy-camera_ed25519.pub")

chmod 644 "$HOME/.ssh/emeet-pixy-camera_ed25519"
chmod 755 "$HOME/.ssh"
echo "other key" >"$HOME/.ssh/id_ed25519"
chmod 640 "$HOME/.ssh/id_ed25519"
run pubkey
fp2=$(ssh-keygen -l -f "$HOME/.ssh/emeet-pixy-camera_ed25519.pub")
if [ "$fp1" = "$fp2" ] && [ "$rc" = 0 ]; then ok "pubkey does not regenerate an existing key"; else fail "pubkey does not regenerate an existing key" "$out"; fi
if sh -c '! printf "%s" "$1" | grep -q Created' _ "$out"; then ok "pubkey says nothing about creating it the second time"; else fail "pubkey says nothing about creating it the second time" "$out"; fi
if [ "$(mode "$HOME/.ssh")" = 700 ] && [ "$(mode "$HOME/.ssh/emeet-pixy-camera_ed25519")" = 600 ]; then ok "pubkey restores 0700 and 0600"; else fail "pubkey restores 0700 and 0600" "$out"; fi
if [ "$(cat "$HOME/.ssh/id_ed25519")" = "other key" ] && [ "$(mode "$HOME/.ssh/id_ed25519")" = 640 ]; then ok "other keys are left alone"; else fail "other keys are left alone" "$out"; fi

rm "$HOME/.ssh/emeet-pixy-camera_ed25519.pub"
run pubkey
fp3=$(ssh-keygen -l -f "$HOME/.ssh/emeet-pixy-camera_ed25519.pub" | cut -d' ' -f2)
if [ "$fp3" = "$(printf '%s' "$fp1" | cut -d' ' -f2)" ]; then ok "a missing .pub is derived from the existing key"; else fail "a missing .pub is derived from the existing key" "$out"; fi

# ---------------------------------------------------------------- setup

new_home
run setup pi@camera1
if [ "$rc" = 0 ]; then ok "setup succeeds without a config or key"; else fail "setup succeeds without a config or key" "$out"; fi
if [ "$(mode "$HOME/.ssh/config")" = 600 ]; then ok "setup creates ~/.ssh/config 0600"; else fail "setup creates ~/.ssh/config 0600" "$out"; fi
if [ -f "$HOME/.ssh/emeet-pixy-camera_ed25519" ]; then ok "setup creates the key"; else fail "setup creates the key" "$out"; fi
expected='# >>> emeet-pixy-camera skill: pixy-camera1 (written by the emeet-pixy-camera agent skill; its setup script replaces this entry)
Host pixy-camera1
  HostName camera1
  User pi
  Port 22
  IdentityFile ~/.ssh/emeet-pixy-camera_ed25519
  IdentitiesOnly yes
  StrictHostKeyChecking accept-new
# <<< emeet-pixy-camera skill: pixy-camera1'
if [ "$(cat "$HOME/.ssh/config")" = "$expected" ]; then ok "setup writes the marked block, port 22 by default"; else fail "setup writes the marked block, port 22 by default" "$out"; fi
if sh -c 'printf "%s" "$1" | grep -q "must be authorized for pi on the Pi"' _ "$out"; then ok "setup reminds to authorize the key"; else fail "setup reminds to authorize the key" "$out"; fi
if sh -c 'printf "%s" "$1" | grep -qF "ssh-keygen -R '"'"'camera1'"'"'"' _ "$out"; then ok "setup mentions ssh-keygen -R"; else fail "setup mentions ssh-keygen -R" "$out"; fi
set -- "$HOME"/.ssh/config*
if [ "$#" = 1 ]; then ok "setup leaves no temporary files"; else fail "setup leaves no temporary files" "$out"; fi

new_home
mkdir -m 700 "$HOME/.ssh"
printf 'Host github.com\n  User git' >"$HOME/.ssh/config"
chmod 644 "$HOME/.ssh/config"
run setup alice@cam-2.local:2222
if [ "$rc" = 0 ] && [ "$(head -n 2 "$HOME/.ssh/config" | tr '\n' '|')" = "Host github.com|  User git|" ]; then ok "setup appends to an existing config"; else fail "setup appends to an existing config" "$out"; fi
if [ "$(sed -n 3p "$HOME/.ssh/config")" = "" ] && [ "$(sed -n 4p "$HOME/.ssh/config")" = "# >>> emeet-pixy-camera skill: pixy-cam-2.local (written by the emeet-pixy-camera agent skill; its setup script replaces this entry)" ]; then ok "setup ends an unterminated last line and adds a blank line"; else fail "setup ends an unterminated last line and adds a blank line" "$out"; fi
if [ "$(mode "$HOME/.ssh/config")" = 644 ]; then ok "setup keeps the mode of an existing config"; else fail "setup keeps the mode of an existing config" "$out"; fi
if grep -qx '  Port 2222' "$HOME/.ssh/config"; then ok "setup writes the given port"; else fail "setup writes the given port" "$out"; fi
if sh -c 'printf "%s" "$1" | grep -qF "[cam-2.local]:2222"' _ "$out"; then ok "setup shows the known_hosts name for a non-default port"; else fail "setup shows the known_hosts name for a non-default port" "$out"; fi

# Replacement of the skill's own entry, in place.
printf '\nHost after\n  User x\n' >>"$HOME/.ssh/config"
before_other=$(grep -v -e emeet-pixy-camera -e 'pixy-cam-2' -e HostName -e 'User alice' -e Port -e Identit -e StrictHost "$HOME/.ssh/config")
run setup bob@cam-2.local:2200
if [ "$rc" = 0 ] && sh -c 'printf "%s" "$1" | grep -q "^Replaced"' _ "$out"; then ok "setup replaces its own entry"; else fail "setup replaces its own entry" "$out"; fi
if grep -qx '  User bob' "$HOME/.ssh/config" && grep -qx '  Port 2200' "$HOME/.ssh/config" && ! grep -q 'alice\|2222' "$HOME/.ssh/config"; then ok "the replaced entry has the new values"; else fail "the replaced entry has the new values" "$out"; fi
if [ "$(grep -c '^Host pixy-cam-2.local$' "$HOME/.ssh/config")" = 1 ]; then ok "exactly one entry for the alias remains"; else fail "exactly one entry for the alias remains" "$out"; fi
if [ "$(grep -n '^Host ' "$HOME/.ssh/config" | cut -d: -f2 | tr '\n' ' ')" = "Host github.com Host pixy-cam-2.local Host after " ]; then ok "the replacement stays in place, before later entries"; else fail "the replacement stays in place, before later entries" "$out"; fi
after_other=$(grep -v -e emeet-pixy-camera -e 'pixy-cam-2' -e HostName -e 'User bob' -e Port -e Identit -e StrictHost "$HOME/.ssh/config")
if [ "$before_other" = "$after_other" ]; then ok "other entries are unchanged"; else fail "other entries are unchanged" "$out"; fi

# Unmarked duplicates: a Host line with several patterns, case-insensitive.
new_home
mkdir -m 700 "$HOME/.ssh"
cfg='Host foo PIXY-cam3 bar
  HostName 192.0.2.7
  User me

Host other
  User you'
printf '%s\n' "$cfg" >"$HOME/.ssh/config"
run setup pi@cam3
if [ "$rc" != 0 ]; then ok "setup refuses an unmarked entry with the same alias"; else fail "setup refuses an unmarked entry with the same alias" "$out"; fi
if sh -c 'printf "%s" "$1" | grep -q "config:1" && printf "%s" "$1" | grep -q "HostName 192.0.2.7" && ! printf "%s" "$1" | grep -q "User you"' _ "$out"; then ok "the refusal prints the existing entry"; else fail "the refusal prints the existing entry" "$out"; fi
if [ "$(cat "$HOME/.ssh/config")" = "$cfg" ]; then ok "the config is unchanged after a refusal"; else fail "the config is unchanged after a refusal" "$out"; fi

# Unmarked duplicates in Include'd files: relative path, glob, nested Include.
new_home
mkdir -m 700 "$HOME/.ssh" "$HOME/.ssh/conf.d"
printf 'Include "conf.d/*.conf"\n' >"$HOME/.ssh/config"
printf 'Host x\n  User x\n' >"$HOME/.ssh/conf.d/a.conf"
printf 'Include=%s/nested\n' "$HOME/.ssh/conf.d" >"$HOME/.ssh/conf.d/b.conf"
printf 'Host=pixy-cam4\n  Port 2022\n' >"$HOME/.ssh/conf.d/nested"
run setup pi@cam4
if [ "$rc" != 0 ] && sh -c 'printf "%s" "$1" | grep -q "conf.d/nested:1"' _ "$out"; then ok "setup finds a duplicate in nested Include files"; else fail "setup finds a duplicate in nested Include files" "$out"; fi
if [ "$(cat "$HOME/.ssh/config")" = 'Include "conf.d/*.conf"' ]; then ok "setup does not modify the config then"; else fail "setup does not modify the config then" "$out"; fi
run setup pi@cam5
if [ "$rc" = 0 ]; then ok "an Include without the alias does not block setup"; else fail "an Include without the alias does not block setup" "$out"; fi

# A wildcard Host or a negated pattern is not an entry for the alias.
new_home
mkdir -m 700 "$HOME/.ssh"
printf 'Host pixy-* !pixy-cam6\n  ServerAliveInterval 5\n' >"$HOME/.ssh/config"
run setup pi@cam6
if [ "$rc" = 0 ]; then ok "wildcards and negations are not duplicates"; else fail "wildcards and negations are not duplicates" "$out"; fi

# A marked entry plus an unmarked one elsewhere: refuse, change nothing.
new_home
run setup pi@cam7
printf 'Host pixy-cam7\n  User other\n' >>"$HOME/.ssh/config"
cp "$HOME/.ssh/config" "$HOME/before"
run setup pi@cam7:23
if [ "$rc" != 0 ] && cmp -s "$HOME/before" "$HOME/.ssh/config"; then ok "an unmarked twin of a marked entry blocks replacement"; else fail "an unmarked twin of a marked entry blocks replacement" "$out"; fi

# A user-edited block that lost its end marker is not treated as ours.
new_home
run setup pi@cam8
sed -i '/^# <<< /d' "$HOME/.ssh/config"
cp "$HOME/.ssh/config" "$HOME/before"
run setup pi@cam8:23
if [ "$rc" != 0 ] && cmp -s "$HOME/before" "$HOME/.ssh/config"; then ok "a block without its end marker is not replaced"; else fail "a block without its end marker is not replaced" "$out"; fi

new_home
run setup pixy@cam9
if [ "$rc" != 0 ] && [ ! -e "$HOME/.ssh/config" ]; then ok "setup rejects the pixy service account"; else fail "setup rejects the pixy service account" "$out"; fi
for bad in cam9 pi@ @cam9 pi@cam9:0 pi@cam9:65536 pi@cam9:x 'pi@cam 9' 'p;i@cam9' pi@fe80::1 'pi@[fe80::1]:22' pi@-oProxyCommand=x; do
	run setup "$bad"
	if [ "$rc" != 0 ] && [ ! -e "$HOME/.ssh/config" ]; then ok "setup rejects $bad"; else fail "setup rejects $bad" "$out"; fi
done

# An earlier "Host *" overrides values: setup warns.
new_home
mkdir -m 700 "$HOME/.ssh"
printf 'Host *\n  User someone\n' >"$HOME/.ssh/config"
run setup pi@cam10
if [ "$rc" = 0 ] && sh -c 'printf "%s" "$1" | grep -q "resolves user for pixy-cam10 to \"someone\""' _ "$out"; then ok "setup warns when an earlier entry takes precedence"; else fail "setup warns when an earlier entry takes precedence" "$out"; fi

new_home
run setup pi@MixedCase
if [ "$rc" = 0 ] && ! printf '%s' "$out" | grep -q Warning; then ok "no precedence warning for a mixed-case host name"; else fail "no precedence warning for a mixed-case host name" "$out"; fi

# ---------------------------------------------------------------- ssh-info

new_home
run ssh-info
if [ "$rc" = 0 ] && sh -c 'printf "%s" "$1" | grep -q "No camera entries"' _ "$out"; then ok "ssh-info with no entries says so"; else fail "ssh-info with no entries says so" "$out"; fi
mkdir -m 700 "$HOME/.ssh"
printf 'Host pixy-handmade\n  User h\n\n' >"$HOME/.ssh/config"
"$scripts/setup" pi@camA >/dev/null 2>&1
"$scripts/setup" carol@camB:2201 >/dev/null 2>&1
run ssh-info
key="$HOME/.ssh/emeet-pixy-camera_ed25519"
expected="pixy-camA
  user: pi
  hostname: cama
  port: 22
  identity file: $key (exists)
  tunnel: none
pixy-camB
  user: carol
  hostname: camb
  port: 2201
  identity file: $key (exists)
  tunnel: none"
if [ "$out" = "$expected" ]; then ok "ssh-info lists only marked entries, resolved via ssh -G (host names in lower case)"; else fail "ssh-info lists only marked entries, resolved via ssh -G" "$out"; fi
mv "$key" "$key.away"
run ssh-info
if sh -c 'printf "%s" "$1" | grep -qF "$2 (missing)"' _ "$out" "$key"; then ok "ssh-info reports a missing key file"; else fail "ssh-info reports a missing key file" "$out"; fi
mv "$key.away" "$key"

# ---------------------------------------------------------------- tunnel

run tunnel open pixy-camA
if [ "$rc" = 0 ] && sh -c 'printf "%s" "$1" | grep -q "^Opened a tunnel to pixy-camA: http://127.0.0.1:[0-9]*$"' _ "$out"; then ok "tunnel open succeeds"; else fail "tunnel open succeeds" "$out"; fi
pA=$(port_of pixy-camA)
pidA=$(pid_of pixy-camA)
remember_pid "$pidA"
if [ "$pA" -ge 20000 ] && [ "$pA" -le 32767 ]; then ok "the tunnel port is in 20000-32767"; else fail "the tunnel port is in 20000-32767" "$out"; fi
if grep -qF -- "-o ExitOnForwardFailure=yes" "$FAKE_SSH_LOG" && grep -qF -- "-L 127.0.0.1:$pA:127.0.0.1:8090 -- pixy-camA" "$FAKE_SSH_LOG"; then ok "ssh was asked to forward to the Pi's 127.0.0.1:8090 with ExitOnForwardFailure"; else fail "ssh was asked to forward to the Pi's 127.0.0.1:8090 with ExitOnForwardFailure" "$out"; fi
if sh -c 'perl -MIO::Socket::INET -e "IO::Socket::INET->new(q(127.0.0.1:$1)) or exit 1"' _ "$pA"; then ok "the tunnel answers"; else fail "the tunnel answers" "$out"; fi
if [ "$(mode "$STATE")" = 700 ] && [ -f "$STATE/tunnels/pixy-camA" ]; then ok "state dir is ~/.local/state/emeet-pixy-camera, 0700"; else fail "state dir is ~/.local/state/emeet-pixy-camera, 0700" "$out"; fi

touch "$STATE/tunnels/pixy-camA.log"
run tunnel open pixy-camA
if [ -f "$STATE/tunnels/pixy-camA.log" ]; then ok "pruning keeps the log of a live tunnel"; else fail "pruning keeps the log of a live tunnel"; fi
if [ "$rc" = 0 ] && sh -c 'printf "%s" "$1" | grep -q "^Reusing .*:$2$"' _ "$out" "$pA"; then ok "a second open reuses the tunnel"; else fail "a second open reuses the tunnel" "$out"; fi
if [ "$(wc -l <"$FAKE_SSH_LOG")" = 1 ]; then ok "reuse starts no second ssh"; else fail "reuse starts no second ssh" "$out"; fi

run ssh-info
if sh -c 'printf "%s" "$1" | grep -qx "  tunnel: http://127.0.0.1:$2"' _ "$out" "$pA"; then ok "ssh-info shows the tunnel URL"; else fail "ssh-info shows the tunnel URL" "$out"; fi

run tunnel open pixy-camB
pB=$(port_of pixy-camB)
remember_pid "$(pid_of pixy-camB)"
if [ "$rc" = 0 ] && [ -n "$pB" ] && [ "$pA" != "$pB" ]; then ok "a second camera gets its own port"; else fail "a second camera gets its own port" "$out"; fi

run tunnel list
if [ "$(printf '%s\n' "$out" | grep -c 'http://127.0.0.1:')" = 2 ]; then ok "list shows both tunnels"; else fail "list shows both tunnels" "$out"; fi
run tunnel list pixy-camB
if [ "$(printf '%s\n' "$out" | wc -l)" = 1 ] && sh -c 'printf "%s" "$1" | grep -q "^pixy-camB	http://127.0.0.1:$2	pid "' _ "$out" "$pB"; then ok "list ALIAS shows one tunnel"; else fail "list ALIAS shows one tunnel" "$out"; fi

run tunnel close pixy-camA
sleep 0.2
if [ "$rc" = 0 ] && ! kill -0 "$pidA" 2>/dev/null; then ok "close stops the ssh process"; else fail "close stops the ssh process" "$out"; fi
if [ ! -e "$STATE/tunnels/pixy-camA" ] && [ ! -e "$STATE/tunnels/pixy-camA.log" ]; then ok "close removes the record"; else fail "close removes the record" "$out"; fi
run tunnel close pixy-camA
if [ "$rc" = 0 ] && sh -c 'printf "%s" "$1" | grep -q "No tunnel"' _ "$out"; then ok "closing a closed tunnel is harmless"; else fail "closing a closed tunnel is harmless" "$out"; fi

run tunnel open pixy-handmade
if [ "$rc" != 0 ] && [ ! -e "$STATE/tunnels/pixy-handmade" ]; then ok "open refuses entries the skill did not write"; else fail "open refuses entries the skill did not write" "$out"; fi
run tunnel open 'x;y'
if [ "$rc" != 0 ]; then ok "open refuses an invalid alias"; else fail "open refuses an invalid alias" "$out"; fi
run tunnel bogus
if [ "$rc" = 2 ]; then ok "unknown subcommand prints usage"; else fail "unknown subcommand prints usage" "$out"; fi

# Stale: the ssh process died.
pidB=$(pid_of pixy-camB)
kill "$pidB"
sleep 0.2
run pubkey
if [ ! -e "$STATE/tunnels/pixy-camB" ]; then ok "any script prunes a tunnel whose ssh died"; else fail "any script prunes a tunnel whose ssh died" "$out"; fi

# Stale: ssh still runs but no longer listens -> stopped and removed.
run tunnel open pixy-camB
pidB=$(pid_of pixy-camB)
remember_pid "$pidB"
kill -USR1 "$pidB"
sleep 1.2
run tunnel list
if [ ! -e "$STATE/tunnels/pixy-camB" ] && sh -c 'printf "%s" "$1" | grep -q "No tunnels"' _ "$out"; then ok "a tunnel that stopped listening is pruned"; else fail "a tunnel that stopped listening is pruned" "$out"; fi
if ! kill -0 "$pidB" 2>/dev/null; then ok "its ssh process (ours) is stopped"; else fail "its ssh process (ours) is stopped" "$out"; fi

# Stale: the recorded pid now belongs to a process that is not ours.
sleep 300 &
other=$!
printf 'alias=pixy-camA\nport=%s\npid=%s\nremote=127.0.0.1:8090\nstarted=x\n' "$pA" "$other" >"$STATE/tunnels/pixy-camA"
run ssh-info
if [ ! -e "$STATE/tunnels/pixy-camA" ]; then ok "a record whose pid is not our ssh is removed"; else fail "a record whose pid is not our ssh is removed" "$out"; fi
if kill -0 "$other"; then ok "a process that is not ours is never killed"; else fail "a process that is not ours is never killed" "$out"; fi
kill "$other"

# Opening again after pruning picks a working tunnel.
run tunnel open pixy-camA
remember_pid "$(pid_of pixy-camA)"
if [ "$rc" = 0 ]; then ok "open works after pruning"; else fail "open works after pruning" "$out"; fi
"$scripts/tunnel" close pixy-camA >/dev/null 2>&1

# Two callers at once share one tunnel.
: >"$FAKE_SSH_LOG"
"$scripts/tunnel" open pixy-camA >"$HOME/o1" 2>&1 &
j1=$!
"$scripts/tunnel" open pixy-camA >"$HOME/o2" 2>&1 &
j2=$!
wait "$j1"
wait "$j2"
remember_pid "$(pid_of pixy-camA)"
u1=$(grep -o 'http://[0-9.:]*' "$HOME/o1")
u2=$(grep -o 'http://[0-9.:]*' "$HOME/o2")
if [ -n "$u1" ] && [ "$u1" = "$u2" ]; then ok "concurrent opens get the same URL"; else fail "concurrent opens get the same URL" "$out"; fi
if [ "$(wc -l <"$FAKE_SSH_LOG")" = 1 ]; then ok "concurrent opens start one ssh"; else fail "concurrent opens start one ssh" "$out"; fi
"$scripts/tunnel" close pixy-camA >/dev/null 2>&1

# A lock left by a dead process does not block.
sh -c 'exit 0' &
dead=$!
wait "$dead"
mkdir "$STATE/locks/tunnel-pixy-camA.lock"
echo "$dead" >"$STATE/locks/tunnel-pixy-camA.lock/pid"
run tunnel open pixy-camA
remember_pid "$(pid_of pixy-camA)"
if [ "$rc" = 0 ]; then ok "a stale lock is cleared"; else fail "a stale lock is cleared" "$out"; fi
"$scripts/tunnel" close pixy-camA >/dev/null 2>&1

# Port collision: a port picked but taken -> another port is tried.
FAKE_SSH_FAIL=auth
export FAKE_SSH_FAIL
run tunnel open pixy-camA
unset FAKE_SSH_FAIL
if [ "$rc" != 0 ] && sh -c 'printf "%s" "$1" | grep -q "Permission denied"' _ "$out" && [ ! -e "$STATE/tunnels/pixy-camA" ]; then ok "an ssh failure is reported, no record left"; else fail "an ssh failure is reported, no record left" "$out"; fi

# XDG_STATE_HOME is respected.
XDG_STATE_HOME="$HOME/state"
export XDG_STATE_HOME
run tunnel open pixy-camA
if [ "$rc" = 0 ] && [ -f "$HOME/state/emeet-pixy-camera/tunnels/pixy-camA" ]; then ok "XDG_STATE_HOME is used for state"; else fail "XDG_STATE_HOME is used for state" "$out"; fi
remember_pid "$(sed -n 's/^pid=//p' "$HOME/state/emeet-pixy-camera/tunnels/pixy-camA")"
"$scripts/tunnel" close pixy-camA >/dev/null 2>&1
unset XDG_STATE_HOME

printf '\n%d passed, %d failed\n' "$passes" "$fails"
[ "$fails" = 0 ]

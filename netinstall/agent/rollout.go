package main

// The command "reboot for install" of a rollout (netinstall/README.md,
// Rollouts): the server sends it while the rollout is armed, that is while it
// answers the device's network boot. The agent
//
//   - reboots only when the device is on wired Ethernet and its EEPROM boot
//     order is network first; otherwise it refuses and says why, but only
//     once the reason has held for settleTime: at boot, links come up one by
//     one, and a Pi with Wi-Fi and Ethernet is on Wi-Fi only until its
//     Ethernet has its lease. Until then the command stays armed;
//   - records the reboot in rollout.json, then answers "accepted", then
//     reboots: a reboot it can't record it refuses, and one the server
//     hasn't accepted it doesn't do;
//   - when it comes up again on the same system and the rollout is still
//     armed, the Pi skipped its network boot (pi-forge#83): it reboots again,
//     at most twice, and then refuses with the failure.
//
// A network install wipes the disk, rollout.json with it: a device that
// comes up on the same system and gets the same command is one whose
// network boot didn't happen.

import (
	"context"
	"fmt"
	"time"
)

// The reboots for one command: the first and at most two more.
const maxReboots = 3

// How long a reason against an install must hold before the agent refuses
// with it: longer than Ethernet takes to get its lease at boot, and four
// polls of the commands.
const settleTime = 2 * time.Minute

func (a *Agent) handleCommands(ctx context.Context, api API, commands []Command) {
	if a.answered == nil {
		a.answered = map[string]string{}
	}
	var reboot *Command
	for i, command := range commands {
		if command.Command == commandRebootForInstall && commandID.MatchString(command.ID) {
			reboot = &commands[i]
			break
		}
		name := printable(command.Command, 64)
		a.say("command "+name, "ignoring a command the agent does not know: %q", name)
	}
	rollout, err := a.State.Rollout()
	if err != nil {
		a.say("rollout", "rollout.json can't be read, starting over: %v", err)
		rollout = nil
	}
	if reboot == nil {
		// No rollout is armed any more: it is installing, done or cancelled.
		// One armed again later waits the whole settleTime before a refusal.
		a.clearUnready()
		if rollout != nil {
			if err := a.State.RemoveRollout(); err != nil {
				a.say("rollout", "can't delete rollout.json: %v", err)
			}
		}
		return
	}
	a.rebootForInstall(ctx, api, reboot.ID, rollout)
}

func (a *Agent) rebootForInstall(ctx context.Context, api API, id string, rollout *Rollout) {
	boot, err := a.System.BootID()
	if err != nil {
		a.refuse(ctx, api, id, fmt.Sprintf("the agent can't tell this boot from the next: %v", err))
		return
	}
	if rollout == nil || rollout.Command != id {
		rollout = &Rollout{Command: id}
	}
	// This boot recorded its reboot; the server may not have the "accepted".
	recorded := rollout.BootID == boot
	switch {
	case rollout.Failed:
		if !rollout.Reported && a.refuse(ctx, api, id, failure(rollout.Reboots)) {
			rollout.Reported = true
			a.saveRollout(*rollout)
		}
		return
	case recorded && rollout.Accepted:
		// The reboot is under way.
		return
	case !recorded && rollout.Reboots >= maxReboots:
		// Up again on the same system after the last reboot.
		rollout.Failed = true
		rollout.Reported = a.refuse(ctx, api, id, failure(rollout.Reboots))
		a.saveRollout(*rollout)
		a.say("rollout", "%s", failure(rollout.Reboots))
		return
	}
	if reason := a.notInstallable(ctx); reason != "" {
		if a.settled(id, reason) && a.refuse(ctx, api, id, reason) && recorded {
			// The reboot this boot recorded won't happen.
			rollout.Reboots--
			rollout.BootID = ""
			a.saveRollout(*rollout)
		}
		return
	}
	a.clearUnready()
	if !recorded {
		// Recorded before the server hears of it: without the record a
		// reboot would not know it came up again.
		rollout.Reboots++
		rollout.BootID = boot
		// This boot's reboot: the server hasn't accepted it, whatever it
		// accepted for the boot before.
		rollout.Accepted = false
		if err := a.State.SaveRollout(*rollout); err != nil {
			a.refuse(ctx, api, id, fmt.Sprintf("the agent can't record the reboot in rollout.json: %v", err))
			return
		}
	}
	if err := api.Answer(ctx, id, resultAccepted, ""); err != nil {
		// Accepted only once the server has it: the page shows the reboot.
		// The next poll posts it again; a command the server no longer has
		// (409) is gone from it, and its record with it.
		a.say("answer", "the answer to the reboot for install did not reach the server: %v", err)
		return
	}
	rollout.Accepted = true
	// The boot ID already tells the next boot that this one rebooted.
	a.saveRollout(*rollout)
	a.answered[id] = resultAccepted
	if a.Log != nil {
		a.Log("rebooting for the network install (reboot %d of at most %d)", rollout.Reboots, maxReboots)
	}
	if err := a.System.Reboot(ctx); err != nil {
		_ = a.State.RemoveRollout()
		a.refuse(ctx, api, id, fmt.Sprintf("the reboot failed: %v", err))
	}
}

// settled is whether the reason against an install has held for settleTime
// in this run, for this command; until then the agent waits, and the
// command stays armed. Another command, such as one of a new rollout, waits
// the whole time again.
func (a *Agent) settled(id, reason string) bool {
	now := a.Now()
	if reason != a.unready || id != a.unreadyFor {
		a.unready, a.unreadyFor, a.unreadySince = reason, id, now
	}
	if now.Sub(a.unreadySince) < settleTime {
		a.say("refusal", "not ready for the reboot for install yet, waiting: %s", reason)
		return false
	}
	return true
}

func (a *Agent) clearUnready() {
	a.unready, a.unreadyFor, a.unreadySince = "", "", time.Time{}
}

// notInstallable is why the device can't network boot now; "" when it can.
func (a *Agent) notInstallable(ctx context.Context) string {
	links, err := a.System.Links()
	if err != nil {
		return fmt.Sprintf("the network links can't be read: %v", err)
	}
	wired, wifi := false, false
	for _, link := range links {
		if link.Up && link.Address != "" {
			wired = wired || link.Kind == linkWired
			wifi = wifi || link.Kind == linkWiFi
		}
	}
	if !wired {
		if wifi {
			return "the Pi is on Wi-Fi only: a network install needs wired Ethernet"
		}
		return "no wired Ethernet link is up with an address: a network install needs one"
	}
	order, err := a.System.BootOrder(ctx)
	if err != nil {
		return fmt.Sprintf("the EEPROM boot order can't be read: %v", err)
	}
	if order == "" {
		return "the EEPROM boot order is unknown (vcgencmd bootloader_config has no BOOT_ORDER): " +
			"a network install needs network boot first"
	}
	if !networkFirst(order) {
		return fmt.Sprintf("the EEPROM boot order %s does not start with network boot (2)", order)
	}
	return ""
}

func failure(reboots int) string {
	return fmt.Sprintf("the Pi rebooted %d times for the install and came up on the same system each time: "+
		"it did not boot from the network", reboots)
}

// refuse answers the command with a refusal, once per reason in a run;
// it returns whether the server has the answer.
func (a *Agent) refuse(ctx context.Context, api API, id, reason string) bool {
	if a.answered[id] == reason {
		return true
	}
	a.say("refusal", "refusing the reboot for install: %s", reason)
	if err := api.Answer(ctx, id, resultRefused, reason); err != nil {
		a.say("answer", "the refusal did not reach the server: %v", err)
		return false
	}
	a.answered[id] = reason
	return true
}

func (a *Agent) saveRollout(rollout Rollout) bool {
	if err := a.State.SaveRollout(rollout); err != nil {
		a.say("rollout", "can't write rollout.json: %v", err)
		return false
	}
	return true
}

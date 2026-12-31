package main

import (
	"errors"
	"net/http"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"
)

var rolloutID = strings.Repeat("ab", 32)

// armed is an approved agent whose device has an armed rollout.
func armed(t *testing.T) *fixture {
	f := newFixture(t).configured()
	f.api.commands = []Command{{ID: rolloutID, Command: commandRebootForInstall}}
	return f
}

// reboot is the device coming up again on the same system: a new boot,
// the same files, and a new agent.
func (f *fixture) reboot(id string) {
	f.system.bootID = id
	agent := newAgent(f.state, f.system)
	agent.Now, agent.NewAPI, agent.Log = f.agent.Now, f.agent.NewAPI, f.agent.Log
	f.agent = agent
}

func TestItRebootsOnWiredEthernetWithNetworkBootFirst(t *testing.T) {
	f := armed(t)
	f.step()
	if f.system.reboots != 1 {
		t.Fatalf("%d reboots", f.system.reboots)
	}
	if want := []answer{{rolloutID, resultAccepted, ""}}; !reflect.DeepEqual(f.api.answers, want) {
		t.Errorf("answers %v, want %v", f.api.answers, want)
	}
	rollout, _ := f.state.Rollout()
	if rollout == nil || *rollout != (Rollout{Command: rolloutID, BootID: "boot-1", Reboots: 1, Accepted: true}) {
		t.Errorf("rollout.json %+v", rollout)
	}
	// The reboot is under way: the next polls of this boot do nothing.
	f.run(2 * time.Minute)
	if f.system.reboots != 1 || len(f.api.answers) != 1 {
		t.Errorf("%d reboots and %d answers in the same boot", f.system.reboots, len(f.api.answers))
	}
}

func TestItRefusesAndSaysWhyOtherwise(t *testing.T) {
	for name, change := range map[string]struct {
		change func(*fakeSystem)
		reason string
	}{
		"Wi-Fi only": {func(s *fakeSystem) {
			s.links = []Link{{Name: "eth0", Kind: linkWired, MAC: "dc:a6:32:00:00:01"},
				{Name: "wlan0", Kind: linkWiFi, MAC: "dc:a6:32:00:00:02", Up: true, Address: "192.168.1.41"}}
		}, "the Pi is on Wi-Fi only: a network install needs wired Ethernet"},
		"no link": {func(s *fakeSystem) { s.links = nil },
			"no wired Ethernet link is up with an address: a network install needs one"},
		"wired without an address": {func(s *fakeSystem) { s.links[0].Address = "" },
			"no wired Ethernet link is up with an address: a network install needs one"},
		"boot order unknown": {func(s *fakeSystem) { s.bootOrder = "" },
			"the EEPROM boot order is unknown (vcgencmd bootloader_config has no BOOT_ORDER): " +
				"a network install needs network boot first"},
		"SD card first": {func(s *fakeSystem) { s.bootOrder = "0xf41" },
			"the EEPROM boot order 0xf41 does not start with network boot (2)"},
		"USB first": {func(s *fakeSystem) { s.bootOrder = "0xf124" },
			"the EEPROM boot order 0xf124 does not start with network boot (2)"},
		"vcgencmd failing": {func(s *fakeSystem) { s.bootErr = errors.New("exit status 255") },
			"the EEPROM boot order can't be read: exit status 255"},
		"links unreadable": {func(s *fakeSystem) { s.linksErr = errors.New("no /sys") },
			"the network links can't be read: no /sys"},
	} {
		t.Run(name, func(t *testing.T) {
			f := armed(t)
			change.change(f.system)
			f.run(10 * time.Minute)
			if f.system.reboots != 0 {
				t.Errorf("%d reboots", f.system.reboots)
			}
			// Once per reason, not with every poll.
			if want := []answer{{rolloutID, resultRefused, change.reason}}; !reflect.DeepEqual(f.api.answers, want) {
				t.Errorf("answers %v, want %v", f.api.answers, want)
			}
			if len(change.reason) > maxReason {
				t.Errorf("the reason is longer than the server takes")
			}
		})
	}
}

func TestARefusalIsTakenBackWhenThePiCanInstallAfterAll(t *testing.T) {
	f := armed(t)
	f.system.links = nil
	f.run(settleTime + commandInterval)
	if len(f.api.answers) != 1 || f.api.answers[0].Result != resultRefused {
		t.Fatalf("answers %v", f.api.answers)
	}
	// Plugged in: the next poll accepts.
	f.system.links = newFakeSystem().links
	f.run(commandInterval + time.Second)
	if f.system.reboots != 1 || len(f.api.answers) != 2 || f.api.answers[1].Result != resultAccepted {
		t.Errorf("%d reboots, answers %v", f.system.reboots, f.api.answers)
	}
}

func TestOnTheSameSystemItRebootsAtMostTwiceMoreThenReportsTheFailure(t *testing.T) {
	f := armed(t)
	f.step()
	for boot := 2; boot <= 3; boot++ {
		// The Pi skipped its network boot (pi-forge#83), and the rollout is still armed.
		f.reboot("boot-" + string(rune('0'+boot)))
		f.step()
		if f.system.reboots != boot {
			t.Fatalf("boot %d: %d reboots", boot, f.system.reboots)
		}
	}
	f.reboot("boot-4")
	f.step()
	if f.system.reboots != 3 {
		t.Fatalf("%d reboots, want at most 3", f.system.reboots)
	}
	reason := "the Pi rebooted 3 times for the install and came up on the same system each time: " +
		"it did not boot from the network"
	want := []answer{{rolloutID, resultAccepted, ""}, {rolloutID, resultAccepted, ""}, {rolloutID, resultAccepted, ""},
		{rolloutID, resultRefused, reason}}
	if !reflect.DeepEqual(f.api.answers, want) {
		t.Errorf("answers\n%v\nwant\n%v", f.api.answers, want)
	}
	rollout, _ := f.state.Rollout()
	if rollout == nil || !rollout.Failed || !rollout.Reported || rollout.Reboots != 3 {
		t.Errorf("rollout.json %+v", rollout)
	}
	// It gave up: no more reboots or answers, in this boot or the next.
	f.run(time.Hour)
	f.reboot("boot-5")
	f.run(time.Hour)
	if f.system.reboots != 3 || len(f.api.answers) != 4 {
		t.Errorf("%d reboots and %d answers after giving up", f.system.reboots, len(f.api.answers))
	}
}

func TestTheFailureIsReportedOnceTheServerCanBeReached(t *testing.T) {
	f := armed(t)
	if err := f.state.SaveRollout(Rollout{Command: rolloutID, BootID: "boot-0", Reboots: 3}); err != nil {
		t.Fatal(err)
	}
	f.api.answerErr = errors.New("connection refused")
	f.step()
	if rollout, _ := f.state.Rollout(); !rollout.Failed || rollout.Reported {
		t.Errorf("rollout.json %+v", rollout)
	}
	f.api.answerErr = nil
	f.run(time.Minute)
	if len(f.api.answers) != 1 || f.api.answers[0].Result != resultRefused || f.system.reboots != 0 {
		t.Errorf("answers %v, %d reboots", f.api.answers, f.system.reboots)
	}
	if rollout, _ := f.state.Rollout(); !rollout.Reported {
		t.Errorf("rollout.json %+v", rollout)
	}
}

func TestEachRebootIsCheckedAgain(t *testing.T) {
	f := armed(t)
	f.step()
	// After the reboot the Pi is on Wi-Fi: it refuses rather than reboot.
	f.reboot("boot-2")
	f.system.links = []Link{{Name: "wlan0", Kind: linkWiFi, MAC: "dc:a6:32:00:00:02", Up: true, Address: "192.168.1.41"}}
	f.run(settleTime + commandInterval)
	if f.system.reboots != 1 || f.api.answers[len(f.api.answers)-1].Result != resultRefused {
		t.Errorf("%d reboots, answers %v", f.system.reboots, f.api.answers)
	}
}

func TestItNeverRebootsWithoutTheServersAcceptance(t *testing.T) {
	for _, err := range []error{errors.New("connection refused"),
		&APIError{Status: http.StatusConflict, Text: "the command is not that of the device's rollout"}} {
		f := armed(t)
		f.api.answerErr = err
		f.run(5 * time.Minute)
		if f.system.reboots != 0 {
			t.Errorf("%v: %d reboots", err, f.system.reboots)
		}
		// The reboot is recorded, not yet accepted.
		pending := Rollout{Command: rolloutID, BootID: "boot-1", Reboots: 1}
		if rollout, _ := f.state.Rollout(); rollout == nil || *rollout != pending {
			t.Errorf("%v: rollout.json %+v, want %+v", err, rollout, pending)
		}
		f.api.answerErr = nil
		f.run(commandInterval + time.Second)
		if f.system.reboots != 1 {
			t.Errorf("%v: %d reboots once the answer got through", err, f.system.reboots)
		}
		// Posting "accepted" again counts no second reboot.
		accepted := Rollout{Command: rolloutID, BootID: "boot-1", Reboots: 1, Accepted: true}
		if rollout, _ := f.state.Rollout(); rollout == nil || *rollout != accepted {
			t.Errorf("%v: rollout.json %+v, want %+v", err, rollout, accepted)
		}
	}
}

func TestAFailedAcceptanceOnALaterBootIsPostedAgain(t *testing.T) {
	f := armed(t)
	f.step()
	// Up again on the same system, still armed: "accepted" for this boot's
	// reboot doesn't reach the server the first time.
	f.reboot("boot-2")
	f.api.answerErr = errors.New("HTTP 503: not ready")
	f.step()
	if f.system.reboots != 1 {
		t.Fatalf("%d reboots without the server's acceptance", f.system.reboots)
	}
	if rollout, _ := f.state.Rollout(); rollout == nil || rollout.Accepted || rollout.Reboots != 2 {
		t.Errorf("rollout.json %+v", rollout)
	}
	f.api.answerErr = nil
	f.run(commandInterval + time.Second)
	if f.system.reboots != 2 {
		t.Errorf("%d reboots once the answer got through, want 2", f.system.reboots)
	}
	want := []answer{{rolloutID, resultAccepted, ""}, {rolloutID, resultAccepted, ""}}
	if !reflect.DeepEqual(f.api.answers, want) {
		t.Errorf("answers %v, want %v", f.api.answers, want)
	}
	if rollout, _ := f.state.Rollout(); rollout == nil || !rollout.Accepted || rollout.Reboots != 2 || rollout.BootID != "boot-2" {
		t.Errorf("rollout.json %+v", rollout)
	}
}

func TestARebootItCannotRecordIsRefusedAndNotDone(t *testing.T) {
	f := armed(t)
	// rollout.json can't be written: a directory with a file in it is where
	// it would go.
	if err := f.state.ensureDir(); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(f.state.rolloutFile()+"/in-the-way", 0o700); err != nil {
		t.Fatal(err)
	}
	f.step()
	if f.system.reboots != 0 {
		t.Errorf("%d reboots", f.system.reboots)
	}
	// Never "accepted": the page must not show a reboot that won't happen.
	if len(f.api.answers) != 1 || f.api.answers[0].Result != resultRefused ||
		!strings.HasPrefix(f.api.answers[0].Reason, "the agent can't record the reboot in rollout.json: ") {
		t.Errorf("answers %v", f.api.answers)
	}
}

func TestARecordedRebootThatCanNoLongerHappenIsWithdrawn(t *testing.T) {
	f := armed(t)
	f.api.answerErr = errors.New("connection refused")
	f.step()
	// Before "accepted" reaches the server, the Pi loses its Ethernet.
	f.api.answerErr = nil
	f.system.links = nil
	f.run(settleTime + 2*commandInterval)
	if f.system.reboots != 0 || len(f.api.answers) != 1 || f.api.answers[0].Result != resultRefused {
		t.Errorf("%d reboots, answers %v", f.system.reboots, f.api.answers)
	}
	// The reboot it recorded is not counted: back on Ethernet, it is the first.
	if rollout, _ := f.state.Rollout(); rollout == nil || rollout.Reboots != 0 || rollout.BootID != "" {
		t.Errorf("rollout.json %+v", rollout)
	}
	f.system.links = newFakeSystem().links
	f.run(commandInterval + time.Second)
	if rollout, _ := f.state.Rollout(); f.system.reboots != 1 || rollout == nil || rollout.Reboots != 1 || !rollout.Accepted {
		t.Errorf("%d reboots, rollout.json %+v", f.system.reboots, rollout)
	}
}

func TestAtBootItWaitsForTheLinksBeforeItRefuses(t *testing.T) {
	// A Pi with Wi-Fi and Ethernet, at boot: Wi-Fi has its address first.
	f := armed(t)
	wired := newFakeSystem().links[0]
	booting := wired
	booting.Up, booting.Address = false, ""
	wifi := Link{Name: "wlan0", Kind: linkWiFi, MAC: "dc:a6:32:00:00:02", Up: true, Address: "192.168.1.41"}
	f.system.links = []Link{booting, wifi}
	f.run(settleTime - time.Second)
	if len(f.api.answers) != 0 || f.system.reboots != 0 {
		t.Fatalf("answers %v and %d reboots before the links settled", f.api.answers, f.system.reboots)
	}
	if f.logged("not ready for the reboot for install yet") != 1 {
		t.Errorf("logs %q", f.logs)
	}
	// Ethernet has its lease: the command, still armed, is accepted.
	f.system.links = []Link{wired, wifi}
	f.run(commandInterval + time.Second)
	if want := []answer{{rolloutID, resultAccepted, ""}}; !reflect.DeepEqual(f.api.answers, want) || f.system.reboots != 1 {
		t.Errorf("answers %v, %d reboots", f.api.answers, f.system.reboots)
	}
}

func TestOnlyAReasonThatHoldsIsSent(t *testing.T) {
	f := armed(t)
	// The reason changes before it has held: the wait starts again.
	f.system.links = nil
	f.run(settleTime - commandInterval)
	f.system.links = []Link{{Name: "wlan0", Kind: linkWiFi, MAC: "dc:a6:32:00:00:02", Up: true, Address: "192.168.1.41"}}
	f.run(settleTime - commandInterval)
	if len(f.api.answers) != 0 {
		t.Fatalf("answers %v before a reason held", f.api.answers)
	}
	f.run(2 * commandInterval)
	want := []answer{{rolloutID, resultRefused, "the Pi is on Wi-Fi only: a network install needs wired Ethernet"}}
	if !reflect.DeepEqual(f.api.answers, want) {
		t.Errorf("answers %v, want %v", f.api.answers, want)
	}
}

func TestARolloutArmedAgainWaitsTheWholeTimeAgain(t *testing.T) {
	wifiOnly := []Link{{Name: "wlan0", Kind: linkWiFi, MAC: "dc:a6:32:00:00:02", Up: true, Address: "192.168.1.41"}}
	for name, rearm := range map[string]func(f *fixture){
		// The page cancelled the rollout, then armed it again with the same command.
		"disarmed and armed again": func(f *fixture) {
			f.api.commands = nil
			f.run(commandInterval + time.Second)
			f.api.commands = []Command{{ID: rolloutID, Command: commandRebootForInstall}}
		},
		// A new rollout replaced it: another command.
		"another command": func(f *fixture) {
			f.api.commands = []Command{{ID: strings.Repeat("cd", 32), Command: commandRebootForInstall}}
		},
	} {
		t.Run(name, func(t *testing.T) {
			f := armed(t)
			f.system.links = wifiOnly
			// Almost long enough for a refusal, then the rollout is armed anew.
			f.run(settleTime - commandInterval)
			rearm(f)
			f.run(settleTime - commandInterval)
			if len(f.api.answers) != 0 {
				t.Fatalf("answers %v before the reason held for the rollout armed anew", f.api.answers)
			}
			f.run(2 * commandInterval)
			if len(f.api.answers) != 1 || f.api.answers[0].Result != resultRefused {
				t.Errorf("answers %v", f.api.answers)
			}
		})
	}
}

func TestARebootThatFailsIsReported(t *testing.T) {
	f := armed(t)
	f.system.rebootErr = errors.New("systemctl reboot: exit status 1")
	f.step()
	last := f.api.answers[len(f.api.answers)-1]
	if last.Result != resultRefused || last.Reason != "the reboot failed: systemctl reboot: exit status 1" {
		t.Errorf("answers %v", f.api.answers)
	}
	if rollout, _ := f.state.Rollout(); rollout != nil {
		t.Errorf("rollout.json %+v", rollout)
	}
}

func TestARolloutThatIsNoLongerArmedIsForgotten(t *testing.T) {
	f := armed(t)
	f.step()
	f.reboot("boot-2")
	// The network boot happened after all, or the page cancelled the rollout.
	f.api.commands = nil
	f.step()
	if rollout, _ := f.state.Rollout(); rollout != nil {
		t.Errorf("rollout.json %+v", rollout)
	}
	// A new rollout starts from the first reboot.
	f.api.commands = []Command{{ID: strings.Repeat("cd", 32), Command: commandRebootForInstall}}
	f.run(commandInterval + time.Second)
	if rollout, _ := f.state.Rollout(); rollout == nil || rollout.Command != strings.Repeat("cd", 32) || rollout.Reboots != 1 {
		t.Errorf("rollout.json %+v", rollout)
	}
}

func TestOnlyRebootForInstallIsCarriedOut(t *testing.T) {
	f := newFixture(t).configured()
	f.api.commands = []Command{{ID: rolloutID, Command: "run-shell"}, {ID: "not-an-id", Command: commandRebootForInstall}}
	f.run(5 * time.Minute)
	if f.system.reboots != 0 || len(f.api.answers) != 0 {
		t.Errorf("%d reboots, answers %v", f.system.reboots, f.api.answers)
	}
	if f.logged("does not know") != 2 || f.logged(`"run-shell"`) != 1 {
		t.Errorf("logs %q", f.logs)
	}
}

func TestAPendingKeyGetsNoCommands(t *testing.T) {
	f := armed(t)
	f.api.enrollStatus = statusPending
	f.run(time.Hour)
	if f.api.polls != 0 || f.system.reboots != 0 {
		t.Errorf("%d polls, %d reboots", f.api.polls, f.system.reboots)
	}
}

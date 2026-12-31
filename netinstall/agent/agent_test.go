package main

import (
	"context"
	"crypto/ed25519"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"
)

// fakeSystem is a device: a Pi 4 on wired Ethernet with network boot first,
// unless a test changes it.
type fakeSystem struct {
	hostname    string
	model       string
	links       []Link
	linksErr    error
	bootOrder   string
	bootErr     error
	uptime      time.Duration
	bootID      string
	identity    map[string]any
	identityErr error
	reboots     int
	rebootErr   error
}

func newFakeSystem() *fakeSystem {
	return &fakeSystem{
		hostname: "pi-forge-example-1",
		model:    "Raspberry Pi 4 Model B Rev 1.1",
		links: []Link{
			{Name: "eth0", Kind: linkWired, MAC: "dc:a6:32:00:00:01", Up: true, Address: "192.168.1.40"},
			{Name: "wlan0", Kind: linkWiFi, MAC: "dc:a6:32:00:00:02", Up: false},
		},
		bootOrder: "0xf412",
		uptime:    42 * time.Second,
		bootID:    "boot-1",
		identity: map[string]any{"built": "2026-12-31T02:41:07Z", "commit": strings.Repeat("0", 40),
			"name": "pi-forge-ao", "release": "nightly"},
	}
}

func (s *fakeSystem) Hostname() (string, error)                 { return s.hostname, nil }
func (s *fakeSystem) Model() (string, error)                    { return s.model, nil }
func (s *fakeSystem) Links() ([]Link, error)                    { return append([]Link(nil), s.links...), s.linksErr }
func (s *fakeSystem) BootOrder(context.Context) (string, error) { return s.bootOrder, s.bootErr }
func (s *fakeSystem) Uptime() (time.Duration, error)            { return s.uptime, nil }
func (s *fakeSystem) BootID() (string, error)                   { return s.bootID, nil }
func (s *fakeSystem) Identity() (map[string]any, error)         { return s.identity, s.identityErr }
func (s *fakeSystem) Reboot(context.Context) error              { s.reboots++; return s.rebootErr }

type answer struct{ ID, Result, Reason string }

// fakeAPI is the server as the agent sees it.
type fakeAPI struct {
	enrollStatus string
	enrollErr    error
	enrolls      []EnrollRequest
	reportErr    error
	reports      []map[string]any
	commands     []Command
	commandsErr  error
	polls        int
	answerErr    error
	answers      []answer
	// Every server and key the agent made a client for.
	servers []string
	keys    []string
}

func (f *fakeAPI) Enroll(_ context.Context, request EnrollRequest) (string, error) {
	f.enrolls = append(f.enrolls, request)
	return f.enrollStatus, f.enrollErr
}

func (f *fakeAPI) Report(_ context.Context, report map[string]any) error {
	if f.reportErr != nil {
		return f.reportErr
	}
	f.reports = append(f.reports, report)
	return nil
}

func (f *fakeAPI) Commands(context.Context) ([]Command, error) {
	f.polls++
	return f.commands, f.commandsErr
}

func (f *fakeAPI) Answer(_ context.Context, id, result, reason string) error {
	if f.answerErr != nil {
		return f.answerErr
	}
	f.answers = append(f.answers, answer{id, result, reason})
	return nil
}

// requests is how many requests the agent sent, of any kind.
func (f *fakeAPI) requests() int {
	return len(f.enrolls) + len(f.reports) + f.polls + len(f.answers)
}

type clock struct{ now time.Time }

func (c *clock) Now() time.Time          { return c.now }
func (c *clock) advance(d time.Duration) { c.now = c.now.Add(d) }

type fixture struct {
	t      *testing.T
	state  State
	system *fakeSystem
	api    *fakeAPI
	clock  *clock
	agent  *Agent
	logs   []string
}

const testServer = "http://192.168.1.23:8067"

func newFixture(t *testing.T) *fixture {
	f := &fixture{t: t, state: State{Dir: t.TempDir() + "/pi-forge-agent"}, system: newFakeSystem(),
		api: &fakeAPI{enrollStatus: statusApproved}, clock: &clock{now: time.Unix(1_000_000, 0)}}
	f.agent = newAgent(f.state, f.system)
	f.agent.Now = f.clock.Now
	f.agent.NewAPI = func(server *url.URL, key ed25519.PrivateKey) API {
		f.api.servers = append(f.api.servers, server.String())
		f.api.keys = append(f.api.keys, fingerprint(key.Public().(ed25519.PublicKey)))
		return f.api
	}
	f.agent.Log = func(format string, args ...any) { f.logs = append(f.logs, fmt.Sprintf(format, args...)) }
	return f
}

// configured is a device that ran `pi-forge-agent enroll`, with the MACs of
// its first enrollment.
func (f *fixture) configured() *fixture {
	if err := f.state.SaveConfig(Config{Server: testServer, MACs: macsOf(f.system.links)}); err != nil {
		f.t.Fatal(err)
	}
	return f
}

// installed is a device that a network install with the agent enabled
// wrote enrollment.json on.
func (f *fixture) installed(proof string) *fixture {
	if err := f.state.ensureDir(); err != nil {
		f.t.Fatal(err)
	}
	content := fmt.Sprintf(`{"enrollment_proof": %q, "server": "192.168.1.23:8067"}`, proof)
	if err := os.WriteFile(f.state.enrollmentFile(), []byte(content), 0o600); err != nil {
		f.t.Fatal(err)
	}
	return f
}

func (f *fixture) step() time.Duration {
	f.t.Helper()
	return f.agent.Step(context.Background())
}

// run steps for the duration, advancing the clock by each wait.
func (f *fixture) run(d time.Duration) {
	f.t.Helper()
	end := f.clock.now.Add(d)
	for f.clock.now.Before(end) {
		wait := f.step()
		if wait <= 0 {
			wait = time.Second
		}
		f.clock.advance(wait)
	}
}

func (f *fixture) logged(text string) int {
	count := 0
	for _, line := range f.logs {
		if strings.Contains(line, text) {
			count++
		}
	}
	return count
}

func TestAnUnconfiguredAgentSendsNothing(t *testing.T) {
	f := newFixture(t)
	f.run(3 * time.Hour)
	if f.api.requests() != 0 || len(f.api.servers) != 0 {
		t.Errorf("an unconfigured agent sent %d requests to %v", f.api.requests(), f.api.servers)
	}
	if _, err := os.Stat(f.state.keyFile()); !os.IsNotExist(err) {
		t.Errorf("an unconfigured agent made a key: %v", err)
	}
	if f.logged("not configured") != 1 || len(f.logs) != 1 {
		t.Errorf("logs %q, want one line", f.logs)
	}
	if wait := f.step(); wait != unconfiguredInterval {
		t.Errorf("wait %v", wait)
	}
}

func TestAnInstallEnrollsWithItsProofOnceAndDeletesIt(t *testing.T) {
	f := newFixture(t).installed("one-time-proof-" + strings.Repeat("p", 30))
	f.step()
	if len(f.api.enrolls) != 1 || f.api.enrolls[0].Proof != "one-time-proof-"+strings.Repeat("p", 30) {
		t.Fatalf("enrolls %+v", f.api.enrolls)
	}
	if got := f.api.servers[0]; got != testServer {
		t.Errorf("the agent talks to %s, the enrollment names %s", got, testServer)
	}
	if _, err := os.Stat(f.state.enrollmentFile()); !os.IsNotExist(err) {
		t.Errorf("the used proof is still there: %v", err)
	}
	config, _ := f.state.Config()
	if config == nil || config.Server != testServer || !reflect.DeepEqual(config.MACs, []string{"dc:a6:32:00:00:01", "dc:a6:32:00:00:02"}) {
		t.Errorf("agent.json %+v", config)
	}
	// Approved by the proof: it reports at once, and never sends the proof again.
	if len(f.api.reports) != 1 || f.api.polls != 1 {
		t.Errorf("%d reports and %d polls after the approval", len(f.api.reports), f.api.polls)
	}
	f.run(time.Hour)
	if len(f.api.enrolls) != 1 {
		t.Errorf("%d enrollments", len(f.api.enrolls))
	}
	assertMode(t, f.state.keyFile(), 0o600)
}

func TestAProofIsKeptWhileTheServerCantJudgeIt(t *testing.T) {
	for _, err := range []error{
		errors.New("dial tcp 192.168.1.23:8067: connect: connection refused"),
		&APIError{Status: http.StatusServiceUnavailable}, &APIError{Status: http.StatusUnauthorized},
		&APIError{Status: http.StatusTooManyRequests},
	} {
		f := newFixture(t).installed("proof-" + strings.Repeat("p", 30))
		f.api.enrollErr = err
		f.step()
		if _, statErr := os.Stat(f.state.enrollmentFile()); statErr != nil {
			t.Errorf("%v: the proof is gone: %v", err, statErr)
		}
		f.api.enrollErr = nil
		f.run(time.Minute)
		if last := f.api.enrolls[len(f.api.enrolls)-1]; last.Proof == "" {
			t.Errorf("%v: the retry has no proof", err)
		}
		if _, statErr := os.Stat(f.state.enrollmentFile()); !os.IsNotExist(statErr) {
			t.Errorf("%v: the proof stayed after it was used", err)
		}
	}
}

func TestAProofTheServerDidNotTakeIsDeletedAndTheKeyWaits(t *testing.T) {
	f := newFixture(t).installed("proof-" + strings.Repeat("p", 30))
	f.api.enrollStatus = statusPending
	f.step()
	if _, err := os.Stat(f.state.enrollmentFile()); !os.IsNotExist(err) {
		t.Errorf("the proof is still there: %v", err)
	}
	if f.logged("did not take the install's enrollment proof") != 1 {
		t.Errorf("logs %q", f.logs)
	}
	f.run(10 * time.Minute)
	for _, enroll := range f.api.enrolls[1:] {
		if enroll.Proof != "" {
			t.Error("the agent sent the proof again")
		}
	}
}

func TestAPendingKeyAsksEveryMinuteAndReportsNothing(t *testing.T) {
	f := newFixture(t).configured()
	f.api.enrollStatus = statusPending
	if wait := f.step(); wait != pendingInterval {
		t.Errorf("wait %v", wait)
	}
	f.run(time.Hour)
	if len(f.api.reports) != 0 || f.api.polls != 0 || len(f.api.answers) != 0 {
		t.Errorf("a pending key sent %d reports and %d polls", len(f.api.reports), f.api.polls)
	}
	if n := len(f.api.enrolls); n < 59 || n > 62 {
		t.Errorf("%d enrollments in an hour, want one a minute", n)
	}
	if f.logged("is pending") != 1 {
		t.Errorf("logs %q", f.logs)
	}
	for _, enroll := range f.api.enrolls {
		if !reflect.DeepEqual(enroll.MACs, f.api.enrolls[0].MACs) || enroll.Hostname != "pi-forge-example-1" {
			t.Errorf("enrollment %+v", enroll)
		}
	}
	// Approved on the page: it reports at its next question.
	f.api.enrollStatus = statusApproved
	f.run(pendingInterval)
	if len(f.api.reports) != 1 || f.logged("is approved") != 1 {
		t.Errorf("%d reports after the approval; logs %q", len(f.api.reports), f.logs)
	}
}

func TestTheMACsOfAKeyNeverChange(t *testing.T) {
	f := newFixture(t).configured()
	f.api.enrollStatus = statusPending
	f.step()
	// A USB adapter comes and the Wi-Fi goes: the key keeps its first MACs.
	f.system.links = []Link{{Name: "eth1", Kind: linkWired, MAC: "00:e0:4c:00:00:03", Up: true, Address: "192.168.1.50"}}
	f.run(5 * time.Minute)
	for _, enroll := range f.api.enrolls {
		if !reflect.DeepEqual(enroll.MACs, []string{"dc:a6:32:00:00:01", "dc:a6:32:00:00:02"}) {
			t.Fatalf("MACs %v", enroll.MACs)
		}
	}
}

func TestARejectedKeyStopsAndSaysWhatToDo(t *testing.T) {
	f := newFixture(t).configured()
	f.api.enrollStatus = statusRejected
	if wait := f.step(); wait != refusedInterval {
		t.Errorf("wait %v", wait)
	}
	f.run(3 * time.Hour)
	if n := len(f.api.enrolls); n < 3 || n > 4 {
		t.Errorf("%d enrollments in 3 hours, want one an hour", n)
	}
	if f.api.requests() != len(f.api.enrolls) {
		t.Error("a rejected key reported or polled")
	}
	if f.logged("enroll --new-key "+testServer) != 1 {
		t.Errorf("logs %q", f.logs)
	}
}

func TestAKeyTheServerKnowsWithOtherMACsNeedsANewKey(t *testing.T) {
	f := newFixture(t).configured()
	f.api.enrollErr = &APIError{Status: http.StatusConflict, Text: "the MACs of an enrolled key don't change"}
	if wait := f.step(); wait != refusedInterval {
		t.Errorf("wait %v", wait)
	}
	if f.agent.status != keyConflict || f.logged("with other MACs") != 1 {
		t.Errorf("status %q, logs %q", f.agent.status, f.logs)
	}
}

func TestAnApprovedKeyReportsAtStartAndThenEveryFiveMinutes(t *testing.T) {
	f := newFixture(t).configured()
	if wait := f.step(); wait != commandInterval {
		t.Errorf("wait %v", wait)
	}
	if len(f.api.reports) != 1 {
		t.Fatalf("%d reports at start", len(f.api.reports))
	}
	f.run(time.Hour)
	if n := len(f.api.reports); n < 12 || n > 14 {
		t.Errorf("%d reports in an hour, want one every 5 minutes", n)
	}
	if n := f.api.polls; n < 120 || n > 122 {
		t.Errorf("%d polls in an hour, want one every 30 s", n)
	}
	if len(f.api.enrolls) != 1 {
		t.Errorf("%d enrollments", len(f.api.enrolls))
	}
}

func TestTheReportHasWhatThePageReads(t *testing.T) {
	f := newFixture(t).configured()
	f.step()
	want := map[string]any{
		"agent_version": version,
		"image":         f.system.identity,
		"model":         "Raspberry Pi 4 Model B Rev 1.1",
		"links": []map[string]any{
			{"kind": "wired", "name": "eth0", "up": true, "address": "192.168.1.40"},
			{"kind": "wifi", "name": "wlan0", "up": false, "address": nil},
		},
		"boot_order": "0xf412",
		"uptime":     int64(42),
	}
	if got := f.api.reports[0]; !reflect.DeepEqual(got, want) {
		t.Errorf("report\n%s\nwant\n%s", describe(got), describe(want))
	}
	text := describe(f.api.reports[0])
	for _, absent := range []string{"ssid", "SSID", "psk", "password"} {
		if strings.Contains(text, absent) {
			t.Errorf("the report has %q: %s", absent, text)
		}
	}
}

func TestTheReportLeavesOutWhatTheServerWouldRefuse(t *testing.T) {
	f := newFixture(t).configured()
	f.system.model = "Raspberry Pi 4 Model B Rev 1.1 " + strings.Repeat("x", 64)
	f.system.identity = map[string]any{"name": strings.Repeat("x", 201)}
	f.system.bootOrder = ""
	f.step()
	report := f.api.reports[0]
	for _, name := range []string{"model", "image", "boot_order"} {
		if _, found := report[name]; found {
			t.Errorf("the report has %s: %s", name, describe(report))
		}
	}
	if f.logged("board model is not in the report") != 1 || f.logged("image identity is not in the report") != 1 {
		t.Errorf("logs %q", f.logs)
	}
	// A VM: no device tree, no vcgencmd, no identity.
	f = newFixture(t).configured()
	f.system.model, f.system.bootOrder, f.system.identityErr = "", "", os.ErrNotExist
	f.system.identity = nil
	f.step()
	if got := describe(f.api.reports[0]); strings.Contains(got, "model") || strings.Contains(got, "boot_order") ||
		strings.Contains(got, "image") {
		t.Errorf("report %s", got)
	}
}

func TestTheServerUnreachableIsRetriedWithBackoffAndLoggedOnce(t *testing.T) {
	f := newFixture(t).configured()
	f.api.enrollErr = errors.New("dial tcp 192.168.1.23:8067: connect: no route to host")
	var waits []time.Duration
	for i := 0; i < 10; i++ {
		wait := f.step()
		waits = append(waits, wait)
		f.clock.advance(wait)
	}
	want := []time.Duration{10 * time.Second, 20 * time.Second, 40 * time.Second, 80 * time.Second, 160 * time.Second,
		320 * time.Second, backoffMax, backoffMax, backoffMax, backoffMax}
	if !reflect.DeepEqual(waits, want) {
		t.Errorf("waits %v, want %v", waits, want)
	}
	if f.logged("enroll failed") != 1 {
		t.Errorf("logs %q, want the failure once", f.logs)
	}
	f.api.enrollErr = nil
	f.step()
	if f.logged("answers again") != 1 || len(f.api.reports) != 1 {
		t.Errorf("logs %q", f.logs)
	}
	// Approved, and then the server goes away: the same again.
	f.api.reportErr = errors.New("dial tcp 192.168.1.23:8067: i/o timeout")
	f.api.commandsErr = f.api.reportErr
	f.run(24 * time.Hour)
	if requests := f.api.requests(); requests > 160 {
		t.Errorf("%d requests in a day with the server away", requests)
	}
	if f.logged("failed") > 3 {
		t.Errorf("logs %q", f.logs)
	}
}

func TestAKeyTheServerNoLongerApprovesEnrollsAgain(t *testing.T) {
	f := newFixture(t).configured()
	f.step()
	f.api.reportErr = &APIError{Status: http.StatusForbidden, Text: "the key is not approved; enroll it"}
	f.api.enrollStatus = statusPending
	f.clock.advance(reportInterval)
	if wait := f.step(); wait != 0 {
		t.Errorf("wait %v", wait)
	}
	f.step()
	if len(f.api.enrolls) != 2 || f.agent.status != keyPending {
		t.Errorf("%d enrollments, status %q", len(f.api.enrolls), f.agent.status)
	}
}

func TestAnotherServerOrKeyStartsOver(t *testing.T) {
	f := newFixture(t).configured()
	f.step()
	if err := f.state.SaveConfig(Config{Server: "http://192.168.1.24:8067", MACs: []string{"dc:a6:32:00:00:01"}}); err != nil {
		t.Fatal(err)
	}
	f.step()
	if len(f.api.enrolls) != 2 || f.api.servers[len(f.api.servers)-1] != "http://192.168.1.24:8067" {
		t.Errorf("enrollments %d, servers %v", len(f.api.enrolls), f.api.servers)
	}
	if _, err := f.state.NewKey(); err != nil {
		t.Fatal(err)
	}
	f.step()
	if len(f.api.enrolls) != 3 || f.api.keys[len(f.api.keys)-1] == f.api.keys[0] {
		t.Errorf("enrollments %d, keys %v", len(f.api.enrolls), f.api.keys)
	}
}

func TestAnInvalidConfigurationSendsNothing(t *testing.T) {
	f := newFixture(t)
	if err := f.state.writeFile(f.state.configFile(), []byte(`{"server": "https://example.com"}`)); err != nil {
		t.Fatal(err)
	}
	f.run(time.Hour)
	if f.api.requests() != 0 || f.logged("can't be read") != 1 {
		t.Errorf("%d requests; logs %q", f.api.requests(), f.logs)
	}
	f = newFixture(t).installed("proof")
	if err := os.WriteFile(f.state.enrollmentFile(), []byte(`{"enrollment_proof": "p", "server": "http://x/y"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	f.run(time.Hour)
	if f.api.requests() != 0 || f.logged("ignoring the enrollment") != 1 {
		t.Errorf("%d requests; logs %q", f.api.requests(), f.logs)
	}
}

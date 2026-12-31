package main

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"errors"
	"net/url"
	"os"
	"reflect"
	"strings"
	"testing"
)

type commandFixture struct {
	*fixture
	environment Environment
	out, err    bytes.Buffer
	restarts    int
}

func newCommandFixture(t *testing.T) *commandFixture {
	c := &commandFixture{fixture: newFixture(t)}
	c.environment = Environment{
		State:  c.state,
		System: c.system,
		NewAPI: func(server *url.URL, key ed25519.PrivateKey) API {
			c.api.servers = append(c.api.servers, server.String())
			c.api.keys = append(c.api.keys, fingerprint(key.Public().(ed25519.PublicKey)))
			return c.api
		},
		Root:           true,
		RestartService: func(context.Context) error { c.restarts++; return nil },
		Out:            &c.out,
		Err:            &c.err,
	}
	return c
}

func (c *commandFixture) main(args ...string) int {
	c.out.Reset()
	c.err.Reset()
	return c.environment.Main(context.Background(), args)
}

func (c *commandFixture) keyFingerprint() string {
	key, err := c.state.Key()
	if err != nil || key == nil {
		c.t.Fatalf("no key: %v", err)
	}
	return fingerprint(key.Public().(ed25519.PublicKey))
}

func TestEnrollEnablesTheAgentAndPrintsTheFingerprint(t *testing.T) {
	c := newCommandFixture(t)
	c.api.enrollStatus = statusPending
	if code := c.main("enroll", "http://192.168.1.23:8067"); code != 0 {
		t.Fatalf("exit %d: %s%s", code, c.out.String(), c.err.String())
	}
	keyPrint := c.keyFingerprint()
	if !strings.HasPrefix(c.out.String(), "Key fingerprint: "+keyPrint+"\n") || !strings.Contains(c.out.String(), "Status: pending") {
		t.Errorf("output %q", c.out.String())
	}
	if c.api.keys[0] != keyPrint || c.api.servers[0] != testServer {
		t.Errorf("enrolled %v at %v", c.api.keys, c.api.servers)
	}
	// The MACs of the first enrollment are kept with the configuration.
	config, _ := c.state.Config()
	if config == nil || config.Server != testServer ||
		!reflect.DeepEqual(config.MACs, []string{"dc:a6:32:00:00:01", "dc:a6:32:00:00:02"}) {
		t.Errorf("agent.json %+v", config)
	}
	if !reflect.DeepEqual(c.api.enrolls[0].MACs, config.MACs) || c.api.enrolls[0].Proof != "" {
		t.Errorf("enrollment %+v", c.api.enrolls[0])
	}
	if c.restarts != 1 {
		t.Errorf("%d restarts of the service", c.restarts)
	}
	assertMode(t, c.state.Dir, 0o700|os.ModeDir)
	assertMode(t, c.state.keyFile(), 0o600)

	// Run again: the same key and MACs.
	c.api.enrollStatus = statusApproved
	if code := c.main("enroll", "http://192.168.1.23:8067"); code != 0 || !strings.Contains(c.out.String(), "Status: approved") {
		t.Errorf("exit %d: %q", code, c.out.String())
	}
	if c.keyFingerprint() != keyPrint || !reflect.DeepEqual(c.api.enrolls[1].MACs, config.MACs) {
		t.Errorf("the second enrollment changed the key or the MACs")
	}
}

func TestEnrollWithANewKeyReplacesTheKey(t *testing.T) {
	c := newCommandFixture(t)
	c.api.enrollStatus = statusRejected
	if code := c.main("enroll", "http://192.168.1.23:8067"); code != 1 ||
		!strings.Contains(c.out.String(), "sudo pi-forge-agent enroll --new-key http://192.168.1.23:8067") {
		t.Errorf("exit %d: %q", code, c.out.String())
	}
	old := c.keyFingerprint()
	c.system.links = c.system.links[:1]
	c.api.enrollStatus = statusPending
	if code := c.main("enroll", "--new-key", "http://192.168.1.23:8067"); code != 0 {
		t.Fatalf("exit %d: %s", code, c.err.String())
	}
	if c.keyFingerprint() == old {
		t.Error("--new-key kept the key")
	}
	// A new key enrolls with the MACs the device has now.
	if got := c.api.enrolls[1].MACs; !reflect.DeepEqual(got, []string{"dc:a6:32:00:00:01"}) {
		t.Errorf("MACs %v", got)
	}
}

func TestEnrollKeepsAnInstallsProofForItsOwnServerOnly(t *testing.T) {
	c := newCommandFixture(t)
	c.installed("proof-" + strings.Repeat("p", 30))
	if code := c.main("enroll", "http://192.168.1.23:8067"); code != 0 {
		t.Fatalf("exit %d: %s", code, c.err.String())
	}
	if c.api.enrolls[0].Proof != "proof-"+strings.Repeat("p", 30) {
		t.Errorf("enrollment %+v", c.api.enrolls[0])
	}
	if enrollment, _ := c.state.Enrollment(); enrollment != nil {
		t.Error("the used proof is still there")
	}

	c = newCommandFixture(t)
	c.installed("proof-" + strings.Repeat("p", 30))
	if code := c.main("enroll", "http://192.168.1.24:8067"); code != 0 {
		t.Fatalf("exit %d: %s", code, c.err.String())
	}
	if c.api.enrolls[0].Proof != "" {
		t.Error("the proof went to another server")
	}
	if enrollment, _ := c.state.Enrollment(); enrollment != nil {
		t.Error("the other server's proof is still there, and would point the agent at it")
	}
}

func TestEnrollSaysWhenTheServerCantBeReached(t *testing.T) {
	c := newCommandFixture(t)
	c.api.enrollErr = errors.New("dial tcp 192.168.1.23:8067: connect: no route to host")
	if code := c.main("enroll", "http://192.168.1.23:8067"); code != 1 {
		t.Errorf("exit %d", code)
	}
	if !strings.Contains(c.out.String(), "did not answer: dial tcp 192.168.1.23:8067: connect: no route to host. "+
		"The agent is enabled and keeps trying.") {
		t.Errorf("output %q", c.out.String())
	}
	if config, _ := c.state.Config(); config == nil || config.Server != testServer {
		t.Errorf("agent.json %+v", config)
	}
}

func TestEnrollNeedsRootAndAServerAddress(t *testing.T) {
	c := newCommandFixture(t)
	c.environment.Root = false
	if code := c.main("enroll", "http://192.168.1.23:8067"); code != 1 ||
		!strings.Contains(c.err.String(), "sudo pi-forge-agent enroll http://192.168.1.23:8067") {
		t.Errorf("exit %d: %q", code, c.err.String())
	}
	c.environment.Root = true
	for _, args := range [][]string{{"enroll"}, {"enroll", "https://192.168.1.23"}, {"enroll", "a", "b"},
		{"enroll", "--bogus", "http://192.168.1.23"}} {
		if code := c.main(args...); code != 2 {
			t.Errorf("%v: exit %d", args, code)
		}
	}
	if c.api.requests() != 0 {
		t.Errorf("%d requests", c.api.requests())
	}
	if _, err := os.Stat(c.state.Dir); !os.IsNotExist(err) {
		t.Errorf("a refused enroll made the state directory: %v", err)
	}
}

func TestStatusAndVersion(t *testing.T) {
	c := newCommandFixture(t)
	if code := c.main("status"); code != 0 || !strings.Contains(c.out.String(), "Configuration: none; the agent is off.") {
		t.Errorf("exit %d: %q", code, c.out.String())
	}
	c.api.enrollStatus = statusPending
	c.main("enroll", "http://192.168.1.23:8067")
	if err := c.state.SaveRollout(Rollout{Command: rolloutID, BootID: "boot-1", Reboots: 2}); err != nil {
		t.Fatal(err)
	}
	c.main("status")
	for _, want := range []string{"Server: " + testServer + "\n", "Key fingerprint: " + c.keyFingerprint() + "\n",
		"Rollout " + rolloutID + ": rebooted 2 of at most 3 times\n"} {
		if !strings.Contains(c.out.String(), want) {
			t.Errorf("status %q lacks %q", c.out.String(), want)
		}
	}
	if code := c.main("version"); code != 0 || c.out.String() != "pi-forge-agent "+version+"\n" {
		t.Errorf("version: %d %q", code, c.out.String())
	}
	for _, args := range [][]string{{}, {"bogus"}, {"run", "x"}, {"status", "x"}} {
		if code := c.main(args...); code != 2 || !strings.Contains(c.err.String(), "usage:") {
			t.Errorf("%v: exit %d", args, code)
		}
	}
	c.environment.Root = false
	if code := c.main("run"); code != 1 {
		t.Errorf("run without root: exit %d", code)
	}
}

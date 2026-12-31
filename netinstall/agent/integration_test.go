package main

// The agent against the server's own device API: netinstall/server/
// fake_device_api.py, which is the server's HTTP service and device API with
// fakes behind them. CI starts it and names it in PI_FORGE_DEVICE_API
// (os/raspios/actions/check); without it, this test is skipped.

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"
)

type fakeServer struct {
	t    *testing.T
	base string
}

func (s fakeServer) post(path string, body any) map[string]any {
	s.t.Helper()
	data, _ := json.Marshal(body)
	response, err := http.Post(s.base+path, "application/json", bytes.NewReader(data))
	if err != nil {
		s.t.Fatal(err)
	}
	defer response.Body.Close()
	var answer map[string]any
	if err := json.NewDecoder(response.Body).Decode(&answer); err != nil || response.StatusCode != http.StatusOK {
		s.t.Fatalf("POST %s: HTTP %d, %v", path, response.StatusCode, err)
	}
	return answer
}

type serverState struct {
	Agents map[string]struct {
		MACs     []string       `json:"macs"`
		Hostname string         `json:"hostname"`
		Report   map[string]any `json:"report"`
	} `json:"agents"`
	Answers  []struct{ MAC, ID, Result, Reason string } `json:"answers"`
	Requests map[string]int                             `json:"requests"`
}

func (s fakeServer) state() serverState {
	s.t.Helper()
	response, err := http.Get(s.base + "/fake/state")
	if err != nil {
		s.t.Fatal(err)
	}
	defer response.Body.Close()
	var state serverState
	if err := json.NewDecoder(response.Body).Decode(&state); err != nil {
		s.t.Fatal(err)
	}
	return state
}

// device is an agent of the real client, on a fake device whose clock the
// test turns.
func (s fakeServer) device(t *testing.T, system *fakeSystem) (*Agent, *clock) {
	agent := newAgent(State{Dir: t.TempDir() + "/pi-forge-agent"}, system)
	now := &clock{now: time.Unix(1_000_000, 0)}
	agent.Now = now.Now
	agent.Log = t.Logf
	return agent, now
}

func TestAgainstTheServersDeviceAPI(t *testing.T) {
	base := os.Getenv("PI_FORGE_DEVICE_API")
	if base == "" {
		t.Skip("PI_FORGE_DEVICE_API names no fake device API (netinstall/server/fake_device_api.py)")
	}
	server := fakeServer{t: t, base: strings.TrimSuffix(base, "/")}
	address, err := parseServer(server.base)
	if err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()

	t.Run("enrolled over SSH, approved on the page", func(t *testing.T) {
		system := newFakeSystem()
		system.links[0].MAC, system.links[1].MAC = "dc:a6:32:00:01:01", "dc:a6:32:00:01:02"
		agent, now := server.device(t, system)
		if err := agent.State.SaveConfig(Config{Server: address.String()}); err != nil {
			t.Fatal(err)
		}
		agent.Step(ctx)
		key, _ := agent.State.Key()
		keyPrint := fingerprint(key.Public().(ed25519.PublicKey))
		if agent.status != keyPending {
			t.Fatalf("status %q", agent.status)
		}
		stored := server.state().Agents[keyPrint]
		if !reflect.DeepEqual(stored.MACs, []string{"dc:a6:32:00:01:01", "dc:a6:32:00:01:02"}) || stored.Report != nil {
			t.Fatalf("the server has %+v", stored)
		}

		server.post("/fake/approve", map[string]string{"fingerprint": keyPrint})
		now.advance(pendingInterval)
		agent.Step(ctx)
		report := server.state().Agents[keyPrint].Report
		// The server took the report as it is: every field within its limits.
		want := map[string]any{
			"agent_version": version, "boot_order": "0xf412", "model": "Raspberry Pi 4 Model B Rev 1.1",
			"uptime": float64(42), "image": system.identity,
			"links": []any{
				map[string]any{"kind": "wired", "name": "eth0", "up": true, "address": "192.168.1.40"},
				map[string]any{"kind": "wifi", "name": "wlan0", "up": false, "address": nil},
			},
		}
		if !reflect.DeepEqual(report, want) {
			t.Errorf("the server has the report\n%v\nwant\n%v", report, want)
		}

		// A rollout: on wired Ethernet with network boot first, it reboots.
		server.post("/fake/device", map[string]string{"mac": "dc:a6:32:00:01:01"})
		rollout := server.post("/fake/rollout", map[string]string{"mac": "dc:a6:32:00:01:01", "token": strings.Repeat("r", 43)})
		now.advance(commandInterval)
		agent.Step(ctx)
		if system.reboots != 1 {
			t.Fatalf("%d reboots", system.reboots)
		}
		answers := server.state().Answers
		if len(answers) != 1 || answers[0].ID != rollout["id"] || answers[0].Result != resultAccepted {
			t.Errorf("answers %+v", answers)
		}
	})

	t.Run("network installed with a proof, refusing on Wi-Fi", func(t *testing.T) {
		system := newFakeSystem()
		system.links = []Link{{Name: "eth0", Kind: linkWired, MAC: "dc:a6:32:00:02:01"},
			{Name: "wlan0", Kind: linkWiFi, MAC: "dc:a6:32:00:02:02", Up: true, Address: "192.168.1.42"}}
		agent, now := server.device(t, system)
		proof := server.post("/fake/proof", map[string]string{"mac": "dc:a6:32:00:02:01"})["proof"].(string)
		if err := agent.State.ensureDir(); err != nil {
			t.Fatal(err)
		}
		enrollment := fmt.Sprintf(`{"enrollment_proof": %q, "server": %q}`, proof, address.Host)
		if err := os.WriteFile(agent.State.enrollmentFile(), []byte(enrollment), 0o600); err != nil {
			t.Fatal(err)
		}
		agent.Step(ctx)
		if agent.status != keyApproved {
			t.Fatalf("the proof did not approve the key: %q", agent.status)
		}
		if _, err := os.Stat(agent.State.enrollmentFile()); !os.IsNotExist(err) {
			t.Errorf("the proof is still there: %v", err)
		}
		server.post("/fake/rollout", map[string]string{"mac": "dc:a6:32:00:02:01", "token": strings.Repeat("s", 43)})
		// A refusal waits until its reason has held.
		for _, wait := range []time.Duration{commandInterval, settleTime} {
			now.advance(wait)
			agent.Step(ctx)
		}
		var refusal string
		for _, answer := range server.state().Answers {
			if answer.MAC == "dc:a6:32:00:02:01" {
				refusal = answer.Result + ": " + answer.Reason
			}
		}
		if refusal != "refused: the Pi is on Wi-Fi only: a network install needs wired Ethernet" || system.reboots != 0 {
			t.Errorf("answer %q, %d reboots", refusal, system.reboots)
		}
	})

	t.Run("a used proof leaves the key pending", func(t *testing.T) {
		system := newFakeSystem()
		system.links[0].MAC, system.links[1].MAC = "dc:a6:32:00:03:01", "dc:a6:32:00:03:02"
		agent, _ := server.device(t, system)
		if err := agent.State.ensureDir(); err != nil {
			t.Fatal(err)
		}
		enrollment := fmt.Sprintf(`{"enrollment_proof": %q, "server": %q}`, "used-"+strings.Repeat("u", 40), address.Host)
		if err := os.WriteFile(agent.State.enrollmentFile(), []byte(enrollment), 0o600); err != nil {
			t.Fatal(err)
		}
		agent.Step(ctx)
		if agent.status != keyPending {
			t.Errorf("status %q", agent.status)
		}
	})

	t.Run("the server's own client", func(t *testing.T) {
		// Each request had a challenge of its own.
		state := server.state()
		signed := 0
		for request, count := range state.Requests {
			if strings.HasPrefix(request, "POST /agent/") || request == "GET /agent/commands" {
				signed += count
			}
		}
		if state.Requests["GET /agent/challenge"] < signed {
			t.Errorf("%d challenges for %d signed requests", state.Requests["GET /agent/challenge"], signed)
		}
	})
}

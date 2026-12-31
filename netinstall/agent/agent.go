package main

// The agent's work, one step at a time: Step does what is due and returns
// how long to wait before the next step. It only ever talks to the server of
// agent.json, and only once it is configured.

import (
	"context"
	"crypto/ed25519"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"time"
)

const (
	// Without agent.json or enrollment.json the agent sends nothing; it
	// looks for them again after this long.
	unconfiguredInterval = time.Minute
	// A pending key asks for its status this often.
	pendingInterval = time.Minute
	// A rejected key, or one the server knows with other MACs, can't
	// report; it asks again this rarely, in case the page changed its mind.
	refusedInterval = time.Hour
	reportInterval  = 5 * time.Minute
	commandInterval = 30 * time.Second
	// While the server can't be reached: 10 s, then twice as long each
	// time, up to 10 min.
	backoffMin = 10 * time.Second
	backoffMax = 10 * time.Minute
)

// keyStatus is what the agent knows of its key.
type keyStatus string

const (
	keyUnknown  keyStatus = ""
	keyPending  keyStatus = statusPending
	keyApproved keyStatus = statusApproved
	keyRejected keyStatus = statusRejected
	// The server knows the key with other MACs (409): it needs a new key.
	keyConflict keyStatus = "conflict"
)

// Agent is the agent of one device.
type Agent struct {
	State  State
	System System
	// NewAPI is the device API of a server, signed with a key.
	NewAPI func(server *url.URL, key ed25519.PrivateKey) API
	// Now is the time: only ever compared with itself, so the agent needs
	// no set clock (Go's times carry the monotonic clock).
	Now func() time.Time
	Log func(format string, args ...any)

	server  string
	key     string
	status  keyStatus
	retryAt time.Time

	nextReport, nextCommands time.Time
	failures                 int
	lastFailure              string
	// What the log said last of each subject, to say it once.
	said map[string]string
	// The answer posted last per command, in this run.
	answered map[string]string
	// Why the device can't install now for the command unreadyFor, and
	// since when this run has seen that reason without a break: a refusal
	// waits until it holds (settleTime).
	unready, unreadyFor string
	unreadySince        time.Time
}

func newAgent(state State, system System) *Agent {
	return &Agent{
		State:  state,
		System: system,
		NewAPI: func(server *url.URL, key ed25519.PrivateKey) API { return newClient(server, key) },
		Now:    time.Now,
	}
}

// Run steps until ctx ends.
func (a *Agent) Run(ctx context.Context) {
	a.say("start", "pi-forge-agent %s started", version)
	for {
		wait := a.Step(ctx)
		timer := time.NewTimer(wait)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
	}
}

// say logs a message about a subject when it differs from the last one.
func (a *Agent) say(subject, format string, args ...any) {
	message := fmt.Sprintf(format, args...)
	if a.said == nil {
		a.said = map[string]string{}
	}
	if a.said[subject] == message {
		return
	}
	a.said[subject] = message
	if a.Log != nil {
		a.Log("%s", message)
	}
}

// Step does what is due, and returns how long to wait for the next step.
func (a *Agent) Step(ctx context.Context) time.Duration {
	config, proof, err := a.configure()
	if err != nil {
		a.say("config", "the configuration can't be read: %v", err)
		return unconfiguredInterval
	}
	if config == nil {
		a.say("config", "not configured: run `sudo pi-forge-agent enroll http://<server>:8067` to enable the agent")
		return unconfiguredInterval
	}
	server, _ := parseServer(config.Server)
	key, made, err := a.State.KeyOrNew()
	if err != nil {
		a.say("key", "the key can't be read or made: %v", err)
		return unconfiguredInterval
	}
	if made {
		a.say("key", "made a new key, fingerprint %s", fingerprint(key.Public().(ed25519.PublicKey)))
	}
	if keyText := fingerprint(key.Public().(ed25519.PublicKey)); server.String() != a.server || keyText != a.key {
		// Another server or key: start over.
		a.say("config", "reporting to %s with key %s", server, keyText)
		a.server, a.key, a.status = server.String(), keyText, keyUnknown
		a.nextReport, a.nextCommands, a.retryAt = time.Time{}, time.Time{}, time.Time{}
	}
	api := a.NewAPI(server, key)
	now := a.Now()

	if a.status != keyApproved {
		if (a.status == keyRejected || a.status == keyConflict) && proof == "" && now.Before(a.retryAt) {
			return a.retryAt.Sub(now)
		}
		if wait, done := a.enroll(ctx, api, config, proof); !done {
			return wait
		}
		now = a.Now()
	}

	if !now.Before(a.nextReport) {
		if err := api.Report(ctx, a.report(ctx)); err != nil {
			return a.failed("report", err)
		}
		a.succeeded()
		a.say("report", "reports to %s", a.server)
		a.nextReport = now.Add(reportInterval)
	}
	if !now.Before(a.nextCommands) {
		commands, err := api.Commands(ctx)
		if err != nil {
			return a.failed("commands", err)
		}
		a.succeeded()
		a.nextCommands = now.Add(commandInterval)
		a.handleCommands(ctx, api, commands)
	}
	next := a.nextReport
	if a.nextCommands.Before(next) {
		next = a.nextCommands
	}
	return max(next.Sub(a.Now()), 0)
}

// configure reads agent.json, and takes in enrollment.json: its server goes
// into agent.json, and its proof is returned until the server has answered
// it. config is nil when the agent is not configured.
func (a *Agent) configure() (config *Config, proof string, err error) {
	enrollment, enrollmentErr := a.State.Enrollment()
	if enrollmentErr != nil {
		a.say("enrollment", "ignoring the enrollment: %v", enrollmentErr)
		enrollment = nil
	}
	config, err = a.State.Config()
	if err != nil && enrollment == nil {
		return nil, "", err
	}
	if enrollment != nil {
		server, err := serverOfEnrollment(enrollment.Server)
		if err != nil {
			a.say("enrollment", "ignoring the enrollment: %v", err)
			return config, "", nil
		}
		if config == nil || config.Server != server.String() {
			updated := Config{Server: server.String()}
			if config != nil {
				updated.MACs = config.MACs
			}
			if err := a.State.SaveConfig(updated); err != nil {
				return nil, "", err
			}
			config = &updated
		}
		proof = enrollment.Proof
	}
	return config, proof, nil
}

// enroll asks the server for the key's status, with the install's proof
// if there is one. done is whether the key is approved and the agent may
// report; otherwise wait is how long until it asks again.
func (a *Agent) enroll(ctx context.Context, api API, config *Config, proof string) (wait time.Duration, done bool) {
	request, err := a.enrollRequest(config)
	if err != nil {
		a.say("enroll", "can't enroll: %v", err)
		return unconfiguredInterval, false
	}
	request.Proof = proof
	status, err := api.Enroll(ctx, request)
	if err != nil && retryable(err) {
		return a.failed("enroll", err), false
	}
	a.succeeded()
	if proof != "" {
		// The server has judged the proof: it is used, or it never was one.
		if err := a.State.RemoveEnrollment(); err != nil {
			a.say("enrollment", "can't delete the used enrollment proof: %v", err)
		} else if status != statusApproved {
			a.say("enrollment", "the server did not take the install's enrollment proof; approve the key on the control page")
		}
	}
	switch {
	case err != nil && statusOf(err) == http.StatusConflict:
		a.status, a.retryAt = keyConflict, a.Now().Add(refusedInterval)
		a.say("status", "the server knows key %s with other MACs: enroll a new key with "+
			"`sudo pi-forge-agent enroll --new-key %s`", a.key, a.server)
		return refusedInterval, false
	case err != nil:
		a.status, a.retryAt = keyRejected, a.Now().Add(refusedInterval)
		a.say("status", "the server refused the enrollment: %v", err)
		return refusedInterval, false
	case status == statusApproved:
		a.status = keyApproved
		a.say("status", "key %s is approved", a.key)
		return 0, true
	case status == statusRejected:
		a.status, a.retryAt = keyRejected, a.Now().Add(refusedInterval)
		a.say("status", "the control page rejected key %s: enroll a new key with "+
			"`sudo pi-forge-agent enroll --new-key %s`", a.key, a.server)
		return refusedInterval, false
	default:
		a.status = keyPending
		a.say("status", "key %s is pending: approve it on the control page", a.key)
		return pendingInterval, false
	}
}

// enrollRequest is the key's enrollment. Its MACs are those of agent.json:
// the server keeps a key's first MACs, so they are recorded with the first
// enrollment and never change.
func (a *Agent) enrollRequest(config *Config) (EnrollRequest, error) {
	hostname, err := a.System.Hostname()
	if err != nil {
		return EnrollRequest{}, err
	}
	macs := config.MACs
	if len(macs) == 0 {
		links, err := a.System.Links()
		if err != nil {
			return EnrollRequest{}, fmt.Errorf("the network links can't be read: %w", err)
		}
		if macs = macsOf(links); len(macs) == 0 {
			return EnrollRequest{}, errors.New("the device has no Ethernet or Wi-Fi MAC")
		}
		config.MACs = macs
		if err := a.State.SaveConfig(*config); err != nil {
			return EnrollRequest{}, err
		}
	}
	return EnrollRequest{MACs: macs, Hostname: hostname}, nil
}

// failed handles a request that failed, and returns how long to wait. A key
// the server no longer approves (403) enrolls again; anything else is
// retried with backoff, and logged when it changes.
func (a *Agent) failed(what string, err error) time.Duration {
	if statusOf(err) == http.StatusForbidden {
		a.status = keyUnknown
		a.say("status", "the server no longer takes reports of key %s; enrolling again", a.key)
		return 0
	}
	a.failures++
	wait := backoffMin << min(a.failures-1, 16)
	if wait > backoffMax {
		wait = backoffMax
	}
	if message := err.Error(); message != a.lastFailure {
		a.lastFailure = message
		if a.Log != nil {
			a.Log("%s failed, trying again with backoff: %v", what, err)
		}
	}
	return wait
}

func (a *Agent) succeeded() {
	if a.failures > 0 && a.Log != nil {
		a.Log("the server %s answers again", a.server)
	}
	a.failures, a.lastFailure = 0, ""
}

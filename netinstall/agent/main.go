// pi-forge-agent reports a pi-forge Pi to the network install server on the
// LAN, and carries out its rollouts (pi-forge#86, #89). It is in every
// image, and does nothing until its owner enables it:
//
//   - a network install with `agent: {enabled: true}` writes
//     /var/lib/pi-forge-agent/enrollment.json with cloud-init: the agent
//     enrolls with its one-time proof, which approves its key, and deletes it;
//   - on a Pi flashed with Imager, `sudo pi-forge-agent enroll
//     http://<server>:8067` enrolls the key, which the owner approves on the
//     control page by its fingerprint.
//
// The service pi-forge-agent.service starts once either file is there
// (pi-forge-agent.path). It makes its ed25519 key on the device, talks to
// that server only, and needs no internet access and no set clock.
//
//	pi-forge-agent enroll [--new-key] http://ADDRESS:PORT
//	pi-forge-agent run
//	pi-forge-agent status
//	pi-forge-agent version
package main

import (
	"context"
	"crypto/ed25519"
	"flag"
	"fmt"
	"io"
	"log"
	"net/url"
	"os"
	"os/signal"
	"syscall"
)

// version is the agent's, in every report. It changes with what the agent
// does, not with the image.
const version = "0.1.0"

const usage = `usage:
  pi-forge-agent enroll [--new-key] http://ADDRESS:PORT
      Enable the agent: make the device's key if it has none, enroll it with
      the network install server at its LAN address, and print the key's
      fingerprint, to compare on the control page before approving it.
      --new-key replaces the key, such as one the control page rejected.
  pi-forge-agent run
      Run the agent, as pi-forge-agent.service does.
  pi-forge-agent status
      Show the agent's configuration, key fingerprint and rollout.
  pi-forge-agent version
`

// Environment is what the commands need of the device.
type Environment struct {
	State  State
	System System
	NewAPI func(server *url.URL, key ed25519.PrivateKey) API
	// Root is whether the command runs as root.
	Root bool
	// RestartService restarts a running agent service, so that it takes a
	// new configuration at once.
	RestartService func(ctx context.Context) error
	Out, Err       io.Writer
}

func main() {
	system := newLinuxSystem()
	environment := Environment{
		State:  State{Dir: stateDirectory},
		System: system,
		NewAPI: func(server *url.URL, key ed25519.PrivateKey) API { return newClient(server, key) },
		Root:   os.Geteuid() == 0,
		RestartService: func(ctx context.Context) error {
			ctx, cancel := context.WithTimeout(ctx, commandTimeout)
			defer cancel()
			_, err := system.Run(ctx, "systemctl", "try-restart", "pi-forge-agent.service")
			return err
		},
		Out: os.Stdout,
		Err: os.Stderr,
	}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	os.Exit(environment.Main(ctx, os.Args[1:]))
}

// Main runs a command and returns the exit code.
func (e Environment) Main(ctx context.Context, args []string) int {
	if len(args) == 0 {
		fmt.Fprint(e.Err, usage)
		return 2
	}
	switch args[0] {
	case "run":
		if len(args) != 1 {
			break
		}
		return e.run(ctx)
	case "enroll":
		return e.enroll(ctx, args[1:])
	case "status":
		if len(args) != 1 {
			break
		}
		return e.status()
	case "version", "--version":
		if len(args) != 1 {
			break
		}
		fmt.Fprintf(e.Out, "pi-forge-agent %s\n", version)
		return 0
	}
	fmt.Fprint(e.Err, usage)
	return 2
}

func (e Environment) agent(logger *log.Logger) *Agent {
	agent := newAgent(e.State, e.System)
	agent.NewAPI = e.NewAPI
	agent.Log = logger.Printf
	return agent
}

func (e Environment) run(ctx context.Context) int {
	if !e.Root {
		fmt.Fprintln(e.Err, "pi-forge-agent run: run it as root, as pi-forge-agent.service does")
		return 1
	}
	// journald adds the time.
	e.agent(log.New(e.Err, "", 0)).Run(ctx)
	return 0
}

func (e Environment) enroll(ctx context.Context, args []string) int {
	flags := flag.NewFlagSet("enroll", flag.ContinueOnError)
	flags.SetOutput(e.Err)
	newKey := flags.Bool("new-key", false, "replace the device's key")
	if err := flags.Parse(args); err != nil || flags.NArg() != 1 {
		fmt.Fprint(e.Err, usage)
		return 2
	}
	if !e.Root {
		fmt.Fprintln(e.Err, "pi-forge-agent enroll: run it as root: sudo pi-forge-agent enroll "+flags.Arg(0))
		return 1
	}
	server, err := parseServer(flags.Arg(0))
	if err != nil {
		fmt.Fprintf(e.Err, "pi-forge-agent enroll: %v\n", err)
		return 2
	}

	config := Config{Server: server.String()}
	if old, err := e.State.Config(); err == nil && old != nil && !*newKey {
		// The key keeps the MACs of its first enrollment.
		config.MACs = old.MACs
	}
	var key ed25519.PrivateKey
	if *newKey {
		key, err = e.State.NewKey()
	} else {
		key, _, err = e.State.KeyOrNew()
	}
	if err != nil {
		fmt.Fprintf(e.Err, "pi-forge-agent enroll: the key can't be made: %v\n", err)
		return 1
	}
	// An install's proof is for its own server: kept for it, dropped for another.
	proof := ""
	if enrollment, err := e.State.Enrollment(); err == nil && enrollment != nil {
		if from, err := serverOfEnrollment(enrollment.Server); err == nil && from.String() == server.String() && !*newKey {
			proof = enrollment.Proof
		} else if err := e.State.RemoveEnrollment(); err != nil {
			fmt.Fprintf(e.Err, "pi-forge-agent enroll: can't delete the install's enrollment: %v\n", err)
			return 1
		}
	}
	if err := e.State.SaveConfig(config); err != nil {
		fmt.Fprintf(e.Err, "pi-forge-agent enroll: the configuration can't be written: %v\n", err)
		return 1
	}

	keyPrint := fingerprint(key.Public().(ed25519.PublicKey))
	fmt.Fprintf(e.Out, "Key fingerprint: %s\n", keyPrint)
	agent := e.agent(log.New(e.Err, "pi-forge-agent: ", 0))
	agent.server, agent.key = server.String(), keyPrint
	_, _ = agent.enroll(ctx, e.NewAPI(server, key), &config, proof)
	code := 0
	switch agent.status {
	case keyApproved:
		fmt.Fprintln(e.Out, "Status: approved. The agent reports to the server from now on.")
	case keyPending:
		fmt.Fprintln(e.Out, "Status: pending. On the control page, check that this Pi's pending key has this fingerprint, "+
			"and approve it. The agent reports once it is approved.")
	case keyRejected, keyConflict:
		fmt.Fprintf(e.Out, "Status: %s. Enroll a new key with: sudo pi-forge-agent enroll --new-key %s\n", agent.status, server)
		code = 1
	default:
		fmt.Fprintf(e.Out, "The server at %s did not answer: %s. The agent is enabled and keeps trying.\n",
			server, agent.lastFailure)
		code = 1
	}
	if err := e.RestartService(ctx); err != nil {
		fmt.Fprintf(e.Err, "pi-forge-agent enroll: restart pi-forge-agent.service to use the new configuration: %v\n", err)
	}
	return code
}

func (e Environment) status() int {
	if !e.Root {
		fmt.Fprintln(e.Err, "pi-forge-agent status: run it as root: sudo pi-forge-agent status")
		return 1
	}
	fmt.Fprintf(e.Out, "pi-forge-agent %s\n", version)
	config, err := e.State.Config()
	switch {
	case err != nil:
		fmt.Fprintf(e.Out, "Configuration: not valid: %v\n", err)
	case config == nil:
		fmt.Fprintln(e.Out, "Configuration: none; the agent is off. Enable it with: sudo pi-forge-agent enroll http://<server>:8067")
	default:
		fmt.Fprintf(e.Out, "Server: %s\nMACs: %v\n", config.Server, config.MACs)
	}
	if key, err := e.State.Key(); err != nil {
		fmt.Fprintf(e.Out, "Key: not valid: %v\n", err)
	} else if key != nil {
		fmt.Fprintf(e.Out, "Key fingerprint: %s\n", fingerprint(key.Public().(ed25519.PublicKey)))
	}
	if enrollment, err := e.State.Enrollment(); err == nil && enrollment != nil {
		fmt.Fprintf(e.Out, "Enrollment proof of an install: waiting to be used, for %s\n", enrollment.Server)
	}
	if rollout, err := e.State.Rollout(); err == nil && rollout != nil {
		state := fmt.Sprintf("rebooted %d of at most %d times", rollout.Reboots, maxReboots)
		if rollout.Failed {
			state = failure(rollout.Reboots)
		}
		fmt.Fprintf(e.Out, "Rollout %s: %s\n", rollout.Command, state)
	}
	return 0
}

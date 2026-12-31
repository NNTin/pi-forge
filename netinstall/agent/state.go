package main

// The agent's files, in its state directory (/var/lib/pi-forge-agent, mode
// 0700, root's only). None is in an image: each device makes its own.
//
//	key.pem          the device's ed25519 key (PKCS #8), made at enrollment
//	agent.json       {"server": "http://ADDRESS:PORT", "macs": [...]}: the
//	                 configuration. Its MACs are those of the key's first
//	                 enrollment, which the server keeps for the key.
//	enrollment.json  {"enrollment_proof": "...", "server": "ADDRESS:PORT"}, which
//	                 a network install writes with cloud-init's write_files
//	                 (netinstall/README.md, Enrollment proof); deleted once the
//	                 server has answered the enrollment that carries the proof
//	rollout.json     the "reboot for install" the agent carried out: the
//	                 command, the boot it rebooted from, how often, and
//	                 whether it gave up

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
)

const stateDirectory = "/var/lib/pi-forge-agent"

// State is the agent's state directory.
type State struct {
	Dir string
}

func (s State) path(name string) string { return filepath.Join(s.Dir, name) }
func (s State) keyFile() string         { return s.path("key.pem") }
func (s State) configFile() string      { return s.path("agent.json") }
func (s State) enrollmentFile() string  { return s.path("enrollment.json") }
func (s State) rolloutFile() string     { return s.path("rollout.json") }

// Config is agent.json.
type Config struct {
	Server string   `json:"server"`
	MACs   []string `json:"macs"`
}

// Enrollment is an install's enrollment.json.
type Enrollment struct {
	Proof  string `json:"enrollment_proof"`
	Server string `json:"server"`
}

// Rollout is rollout.json: what the agent did for a command "reboot for install".
type Rollout struct {
	Command string `json:"command"`
	// The boot the agent last rebooted from for the command, recorded
	// before it posts "accepted".
	BootID  string `json:"boot_id"`
	Reboots int    `json:"reboots"`
	// Whether the server has "accepted" for that boot's reboot. Until it
	// does, the agent doesn't reboot, and the next poll posts it again.
	Accepted bool `json:"accepted"`
	// The device came up on the same system after every reboot: the agent
	// gave up, and Reported says whether the server has its answer.
	Failed   bool `json:"failed"`
	Reported bool `json:"reported"`
}

// ensureDir makes the state directory root's only, also when cloud-init
// made it for enrollment.json.
func (s State) ensureDir() error {
	if err := os.MkdirAll(s.Dir, 0o700); err != nil {
		return err
	}
	return os.Chmod(s.Dir, 0o700)
}

// writeFile writes a file of the state directory with mode 0600, whole or
// not at all: a power cut leaves the old file or the new one.
func (s State) writeFile(path string, data []byte) error {
	if err := s.ensureDir(); err != nil {
		return err
	}
	temporary, err := os.CreateTemp(s.Dir, "."+filepath.Base(path)+".*")
	if err != nil {
		return err
	}
	defer os.Remove(temporary.Name())
	if err := temporary.Chmod(0o600); err != nil {
		temporary.Close()
		return err
	}
	if _, err := temporary.Write(data); err != nil {
		temporary.Close()
		return err
	}
	if err := temporary.Sync(); err != nil {
		temporary.Close()
		return err
	}
	if err := temporary.Close(); err != nil {
		return err
	}
	if err := os.Rename(temporary.Name(), path); err != nil {
		return err
	}
	directory, err := os.Open(s.Dir)
	if err != nil {
		return err
	}
	defer directory.Close()
	return directory.Sync()
}

func (s State) writeJSON(path string, value any) error {
	data, err := json.MarshalIndent(value, "", "  ")
	if err != nil {
		return err
	}
	return s.writeFile(path, append(data, '\n'))
}

// readJSON reads a JSON file into value; found is false for a missing file.
func readJSON(path string, value any) (found bool, err error) {
	data, err := os.ReadFile(path)
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	if err := json.Unmarshal(data, value); err != nil {
		return true, fmt.Errorf("%s is not valid: %w", path, err)
	}
	return true, nil
}

func removeFile(path string) error {
	if err := os.Remove(path); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	return nil
}

// Config is agent.json, or nil when the agent is not configured.
func (s State) Config() (*Config, error) {
	var config Config
	found, err := readJSON(s.configFile(), &config)
	if err != nil || !found {
		return nil, err
	}
	if _, err := parseServer(config.Server); err != nil {
		return nil, fmt.Errorf("%s: %w", s.configFile(), err)
	}
	return &config, nil
}

func (s State) SaveConfig(config Config) error { return s.writeJSON(s.configFile(), config) }

// Enrollment is enrollment.json, or nil when there is none.
func (s State) Enrollment() (*Enrollment, error) {
	var enrollment Enrollment
	found, err := readJSON(s.enrollmentFile(), &enrollment)
	if err != nil || !found {
		return nil, err
	}
	if enrollment.Proof == "" || enrollment.Server == "" {
		return nil, fmt.Errorf("%s has no enrollment_proof or no server", s.enrollmentFile())
	}
	return &enrollment, nil
}

func (s State) RemoveEnrollment() error { return removeFile(s.enrollmentFile()) }

// Rollout is rollout.json, or nil when there is none.
func (s State) Rollout() (*Rollout, error) {
	var rollout Rollout
	found, err := readJSON(s.rolloutFile(), &rollout)
	if err != nil || !found {
		return nil, err
	}
	return &rollout, nil
}

func (s State) SaveRollout(rollout Rollout) error { return s.writeJSON(s.rolloutFile(), rollout) }
func (s State) RemoveRollout() error              { return removeFile(s.rolloutFile()) }

// Key is the device's key, or nil when it has none yet.
func (s State) Key() (ed25519.PrivateKey, error) {
	info, err := os.Stat(s.keyFile())
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if info.Mode().Perm()&0o077 != 0 {
		// Root's only, whatever made it otherwise.
		if err := os.Chmod(s.keyFile(), 0o600); err != nil {
			return nil, err
		}
	}
	data, err := os.ReadFile(s.keyFile())
	if err != nil {
		return nil, err
	}
	block, _ := pem.Decode(data)
	if block == nil || block.Type != "PRIVATE KEY" {
		return nil, fmt.Errorf("%s is not a PEM private key", s.keyFile())
	}
	parsed, err := x509.ParsePKCS8PrivateKey(block.Bytes)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", s.keyFile(), err)
	}
	key, ok := parsed.(ed25519.PrivateKey)
	if !ok {
		return nil, fmt.Errorf("%s is not an ed25519 key", s.keyFile())
	}
	return key, nil
}

// NewKey makes a new key on the device and keeps it, replacing any other.
func (s State) NewKey() (ed25519.PrivateKey, error) {
	_, key, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return nil, err
	}
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return nil, err
	}
	if err := s.writeFile(s.keyFile(), pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der})); err != nil {
		return nil, err
	}
	return key, nil
}

// KeyOrNew is the device's key, made now if it has none.
func (s State) KeyOrNew() (key ed25519.PrivateKey, made bool, err error) {
	if key, err = s.Key(); err != nil || key != nil {
		return key, false, err
	}
	key, err = s.NewKey()
	return key, err == nil, err
}

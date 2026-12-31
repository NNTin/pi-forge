package main

// The device API of the network install server (netinstall/README.md, The
// device API; netinstall/server/agents.py), as a client:
//
//	GET  /agent/challenge   a one-time challenge; the only unsigned request
//	POST /agent/enroll      the key, MACs and host name, and the optional proof
//	POST /agent/report      what the device runs
//	GET  /agent/commands    the commands for the device
//	POST /agent/commands    the answer to a command
//
// Every request but the challenge carries X-Pi-Forge-Key (the 32 bytes of the
// ed25519 public key, base64), X-Pi-Forge-Challenge and X-Pi-Forge-Signature
// (64 bytes, base64) over
//
//	pi-forge-agent-v1\n<METHOD>\n<PATH>\n<SHA-256 of the body, hex>\n<CHALLENGE>
//
// A challenge is valid for one request, for 60 s by the server's clock: the
// agent needs no clock of its own, and gets a new challenge for each request.

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const (
	signatureContext = "pi-forge-agent-v1"
	apiPrefix        = "/agent/"
	// The network install server's httpPort (netinstall/chart).
	defaultPort = 8067
	// Answers are small; anything larger is not the server.
	maxAnswer      = 64 << 10
	requestTimeout = 20 * time.Second

	statusApproved = "approved"
	statusPending  = "pending"
	statusRejected = "rejected"

	commandRebootForInstall = "reboot-for-install"
	resultAccepted          = "accepted"
	resultRefused           = "refused"
	// The server takes up to 500 printable ASCII characters (rollouts.MAX_REASON).
	maxReason = 500
)

var (
	challengePattern = regexp.MustCompile(`^[A-Za-z0-9_-]{43}$`)
	commandID        = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

// signedMessage is what a request's signature covers.
func signedMessage(method, path string, body []byte, challenge string) []byte {
	sum := sha256.Sum256(body)
	return []byte(strings.Join([]string{signatureContext, method, path, hex.EncodeToString(sum[:]), challenge}, "\n"))
}

// fingerprint is how the server and the control page know a key: the
// SHA-256 of its 32 bytes, in hex.
func fingerprint(public ed25519.PublicKey) string {
	sum := sha256.Sum256(public)
	return hex.EncodeToString(sum[:])
}

// parseServer checks the address of the network install server:
// http://HOST[:PORT], no path, query, fragment or user. It is the server's
// LAN address; nothing else is ever contacted.
func parseServer(text string) (*url.URL, error) {
	parsed, err := url.Parse(strings.TrimSpace(text))
	if err != nil {
		return nil, fmt.Errorf("the server %q is not a URL: %w", text, err)
	}
	if parsed.Scheme != "http" || parsed.Host == "" || parsed.Hostname() == "" {
		return nil, fmt.Errorf("the server must be http://ADDRESS:PORT, the network install server's LAN address, not %q", text)
	}
	if parsed.User != nil || (parsed.Path != "" && parsed.Path != "/") || parsed.RawQuery != "" || parsed.Fragment != "" ||
		parsed.Opaque != "" || parsed.ForceQuery {
		return nil, fmt.Errorf("the server must be http://ADDRESS:PORT, with no path, user or query, not %q", text)
	}
	port := defaultPort
	if text := parsed.Port(); text != "" {
		port, err = strconv.Atoi(text)
		if err != nil || port < 1 || port > 65535 {
			return nil, fmt.Errorf("the server's port is not valid: %q", text)
		}
	}
	return &url.URL{Scheme: "http", Host: net.JoinHostPort(parsed.Hostname(), strconv.Itoa(port))}, nil
}

// serverOfEnrollment is the server of an install's enrollment.json, which
// names it as ADDRESS:PORT.
func serverOfEnrollment(address string) (*url.URL, error) {
	if strings.Contains(address, "/") {
		return nil, fmt.Errorf("the enrollment names the server %q, not ADDRESS:PORT", address)
	}
	return parseServer("http://" + address)
}

// APIError is an answer of the server other than the expected one.
type APIError struct {
	Method, Path string
	Status       int
	Text         string
}

func (e *APIError) Error() string {
	if e.Text == "" {
		return fmt.Sprintf("%s %s: HTTP %d", e.Method, e.Path, e.Status)
	}
	return fmt.Sprintf("%s %s: HTTP %d: %s", e.Method, e.Path, e.Status, e.Text)
}

// Retryable answers say nothing about the request: an expired challenge,
// a rate limit or the server not ready. The others are final.
func (e *APIError) Retryable() bool {
	return e.Status == http.StatusUnauthorized || e.Status == http.StatusTooManyRequests || e.Status >= 500
}

// retryable is whether a failed request may succeed when it is sent again:
// a network failure, or a retryable answer.
func retryable(err error) bool {
	var answer *APIError
	if errors.As(err, &answer) {
		return answer.Retryable()
	}
	return true
}

func statusOf(err error) int {
	var answer *APIError
	if errors.As(err, &answer) {
		return answer.Status
	}
	return 0
}

// Command is a command of GET /agent/commands.
type Command struct {
	ID      string `json:"id"`
	Command string `json:"command"`
}

// EnrollRequest is the body of POST /agent/enroll.
type EnrollRequest struct {
	PublicKey string   `json:"public_key"`
	MACs      []string `json:"macs"`
	Hostname  string   `json:"hostname"`
	Proof     string   `json:"proof,omitempty"`
}

// API is the device API as the agent uses it.
type API interface {
	// Enroll returns the key's status: approved, pending or rejected.
	Enroll(ctx context.Context, request EnrollRequest) (string, error)
	Report(ctx context.Context, report map[string]any) error
	Commands(ctx context.Context) ([]Command, error)
	Answer(ctx context.Context, id, result, reason string) error
}

// Client is the API of one server, signed with one key.
type Client struct {
	server *url.URL
	key    ed25519.PrivateKey
	http   *http.Client
}

func newClient(server *url.URL, key ed25519.PrivateKey) *Client {
	return &Client{server: server, key: key, http: &http.Client{
		Timeout: requestTimeout,
		// The LAN address only: no proxy from the environment, no redirect.
		Transport: &http.Transport{
			Proxy:               nil,
			DialContext:         (&net.Dialer{Timeout: 10 * time.Second}).DialContext,
			TLSHandshakeTimeout: 10 * time.Second,
			MaxIdleConns:        2,
			IdleConnTimeout:     30 * time.Second,
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}
}

func (c *Client) publicKey() string {
	return base64.StdEncoding.EncodeToString(c.key.Public().(ed25519.PublicKey))
}

// challenge gets a one-time challenge for the next request.
func (c *Client) challenge(ctx context.Context) (string, error) {
	var answer struct {
		Challenge string `json:"challenge"`
	}
	if _, err := c.send(ctx, http.MethodGet, apiPrefix+"challenge", nil, false, &answer, http.StatusOK); err != nil {
		return "", err
	}
	if !challengePattern.MatchString(answer.Challenge) {
		return "", fmt.Errorf("GET %schallenge: the answer has no challenge", apiPrefix)
	}
	return answer.Challenge, nil
}

// call sends a signed request with a new challenge, and decodes the answer
// into out if its status is one of want.
func (c *Client) call(ctx context.Context, method, name string, body any, out any, want ...int) (int, error) {
	var data []byte
	if body != nil {
		var err error
		if data, err = json.Marshal(body); err != nil {
			return 0, err
		}
	}
	return c.send(ctx, method, apiPrefix+name, data, true, out, want...)
}

func (c *Client) send(ctx context.Context, method, path string, body []byte, signed bool, out any, want ...int) (int, error) {
	headers := http.Header{}
	if signed {
		challenge, err := c.challenge(ctx)
		if err != nil {
			return 0, err
		}
		signature := ed25519.Sign(c.key, signedMessage(method, path, body, challenge))
		headers.Set("X-Pi-Forge-Key", c.publicKey())
		headers.Set("X-Pi-Forge-Challenge", challenge)
		headers.Set("X-Pi-Forge-Signature", base64.StdEncoding.EncodeToString(signature))
	}
	target := *c.server
	target.Path = path
	var reader io.Reader
	if body != nil {
		reader = bytes.NewReader(body)
		headers.Set("Content-Type", "application/json")
	}
	request, err := http.NewRequestWithContext(ctx, method, target.String(), reader)
	if err != nil {
		return 0, err
	}
	request.Header = headers
	response, err := c.http.Do(request)
	if err != nil {
		return 0, fmt.Errorf("%s %s: %w", method, path, err)
	}
	defer response.Body.Close()
	answer, err := io.ReadAll(io.LimitReader(response.Body, maxAnswer+1))
	if err != nil {
		return response.StatusCode, fmt.Errorf("%s %s: reading the answer: %w", method, path, err)
	}
	if len(answer) > maxAnswer {
		return response.StatusCode, fmt.Errorf("%s %s: the answer is larger than %d bytes", method, path, maxAnswer)
	}
	for _, status := range want {
		if response.StatusCode != status {
			continue
		}
		if out != nil {
			if err := json.Unmarshal(answer, out); err != nil {
				return status, fmt.Errorf("%s %s: the answer is not the JSON expected: %w", method, path, err)
			}
		}
		return status, nil
	}
	return response.StatusCode, &APIError{Method: method, Path: path, Status: response.StatusCode, Text: printable(string(answer), 200)}
}

func (c *Client) Enroll(ctx context.Context, request EnrollRequest) (string, error) {
	request.PublicKey = c.publicKey()
	var answer struct {
		Status string `json:"status"`
	}
	// A rejected key is 403 with {"status": "rejected"}.
	if _, err := c.call(ctx, http.MethodPost, "enroll", request, &answer, http.StatusOK, http.StatusForbidden); err != nil {
		return "", err
	}
	switch answer.Status {
	case statusApproved, statusPending, statusRejected:
		return answer.Status, nil
	}
	return "", fmt.Errorf("POST %senroll: the answer has no status", apiPrefix)
}

func (c *Client) Report(ctx context.Context, report map[string]any) error {
	_, err := c.call(ctx, http.MethodPost, "report", report, nil, http.StatusNoContent)
	return err
}

func (c *Client) Commands(ctx context.Context) ([]Command, error) {
	var answer struct {
		Commands []Command `json:"commands"`
	}
	if _, err := c.call(ctx, http.MethodGet, "commands", nil, &answer, http.StatusOK); err != nil {
		return nil, err
	}
	return answer.Commands, nil
}

func (c *Client) Answer(ctx context.Context, id, result, reason string) error {
	body := map[string]string{"id": id, "result": result}
	if result == resultRefused {
		body["reason"] = printable(reason, maxReason)
	}
	_, err := c.call(ctx, http.MethodPost, "commands", body, nil, http.StatusNoContent)
	return err
}

// printable is text in printable ASCII, at most limit bytes: what the
// server takes for a reason, and what the log shows of an answer.
func printable(text string, limit int) string {
	var out strings.Builder
	for _, r := range text {
		if out.Len() >= limit {
			break
		}
		switch {
		case r >= 0x20 && r <= 0x7e:
			out.WriteRune(r)
		case r == '\n' || r == '\t' || r == '\r':
			out.WriteByte(' ')
		default:
			out.WriteByte('?')
		}
	}
	return strings.TrimSpace(out.String())
}

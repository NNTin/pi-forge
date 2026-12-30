package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// Pod talks to the network install server over the LAN.
type Pod struct {
	// Server is the pod's address, host:port, from the kernel command line.
	Server string
	// MAC is the device key (pi-forge#54); Serial is reported for the log.
	MAC, Serial string
	// Client makes the settings and report requests; Images fetches images.
	Client, Images *http.Client
	// Attempts and Pause: how often and how far apart a request is tried
	// when the pod cannot be reached or answers with a server error.
	Attempts int
	Pause    time.Duration
	Log      func(format string, args ...any)
}

// NewPod is a Pod with the installer's timeouts.
func NewPod(server, mac, serial string, log func(string, ...any)) *Pod {
	dialer := &net.Dialer{Timeout: 10 * time.Second}
	transport := func() *http.Transport {
		return &http.Transport{
			DialContext:           dialer.DialContext,
			ResponseHeaderTimeout: 60 * time.Second,
			// The images are xz already, and the Pi has no proxy.
			DisableCompression: true,
			Proxy:              nil,
		}
	}
	onPod := onlyServer(server)
	return &Pod{
		Server: server,
		MAC:    mac,
		Serial: serial,
		Client: &http.Client{Transport: transport(), Timeout: 30 * time.Second, CheckRedirect: onPod},
		// No overall timeout: a large image takes minutes. WriteImage stops
		// a download that stalls.
		Images:   &http.Client{Transport: transport(), CheckRedirect: onPod},
		Attempts: 5,
		Pause:    3 * time.Second,
		Log:      log,
	}
}

// maxRedirects is as many redirects as net/http follows by default.
const maxRedirects = 10

// onlyServer follows a redirect only to the pod itself: the installer
// fetches nothing from anywhere else, not even when the pod says so.
func onlyServer(server string) func(*http.Request, []*http.Request) error {
	return func(request *http.Request, via []*http.Request) error {
		if request.URL.Scheme != "http" || request.URL.Host != server || request.URL.User != nil {
			return fmt.Errorf("the pod redirected to %s, which is not on the pod (http://%s)", printable(request.URL.Redacted()), server)
		}
		if len(via) >= maxRedirects {
			return fmt.Errorf("the pod redirected %d times", len(via))
		}
		return nil
	}
}

// RequestError is an answer that trying again will not change.
type RequestError struct {
	Status int
	Text   string
}

func (err *RequestError) Error() string {
	if err.Text == "" {
		return fmt.Sprintf("HTTP %d", err.Status)
	}
	return fmt.Sprintf("HTTP %d: %s", err.Status, err.Text)
}

func (pod *Pod) url(path string, query url.Values) string {
	u := url.URL{Scheme: "http", Host: pod.Server, Path: path}
	if query != nil {
		u.RawQuery = query.Encode()
	}
	return u.String()
}

// FetchInstall asks the pod for this device's install.
func (pod *Pod) FetchInstall(ctx context.Context) (*Install, error) {
	query := url.Values{"mac": {pod.MAC}}
	if pod.Serial != "" {
		query.Set("serial", pod.Serial)
	}
	var body []byte
	err := pod.retry(ctx, "ask the pod for the install", func() error {
		request, err := http.NewRequestWithContext(ctx, http.MethodGet, pod.url("/install", query), nil)
		if err != nil {
			return err
		}
		response, err := pod.Client.Do(request)
		if err != nil {
			return err
		}
		defer response.Body.Close()
		if err := statusError(response); err != nil {
			return err
		}
		body, err = io.ReadAll(io.LimitReader(response.Body, maxInstallLength+1))
		if err != nil {
			return err
		}
		if len(body) > maxInstallLength {
			return &RequestError{Status: response.StatusCode, Text: fmt.Sprintf("the install settings are larger than %d bytes", maxInstallLength)}
		}
		return nil
	})
	if err != nil {
		var refused *RequestError
		if errors.As(err, &refused) && refused.Status == http.StatusNotFound {
			return nil, fmt.Errorf("the pod has no install for %s: %w", pod.MAC, err)
		}
		return nil, fmt.Errorf("could not get the install settings from %s: %w", pod.Server, err)
	}
	return ParseInstall(body, pod.Server)
}

// Report is the body of /install/done and /install/failed.
type Report struct {
	MAC    string `json:"mac"`
	Serial string `json:"serial,omitempty"`
	// Token is empty when the installer failed before it had one.
	Token  string `json:"token"`
	Reason string `json:"reason,omitempty"`
}

// Done reports the install's token as done.
func (pod *Pod) Done(ctx context.Context, token string) error {
	return pod.report(ctx, "/install/done", Report{MAC: pod.MAC, Serial: pod.Serial, Token: token})
}

// Failed reports a failed install and why.
func (pod *Pod) Failed(ctx context.Context, token, reason string) error {
	return pod.report(ctx, "/install/failed", Report{MAC: pod.MAC, Serial: pod.Serial, Token: token, Reason: reason})
}

func (pod *Pod) report(ctx context.Context, path string, report Report) error {
	body, err := json.Marshal(report)
	if err != nil {
		return err
	}
	err = pod.retry(ctx, "report to "+path, func() error {
		request, err := http.NewRequestWithContext(ctx, http.MethodPost, pod.url(path, nil), bytes.NewReader(body))
		if err != nil {
			return err
		}
		request.Header.Set("Content-Type", "application/json")
		response, err := pod.Client.Do(request)
		if err != nil {
			return err
		}
		defer response.Body.Close()
		_, _ = io.Copy(io.Discard, io.LimitReader(response.Body, 4096))
		return statusError(response)
	})
	if err != nil {
		return fmt.Errorf("could not report to %s%s: %w", pod.Server, path, err)
	}
	return nil
}

// retry runs request until it succeeds, the pod refuses it with a client
// error, or the attempts are used up.
func (pod *Pod) retry(ctx context.Context, what string, request func() error) error {
	var err error
	for attempt := 1; attempt <= pod.Attempts; attempt++ {
		if err = request(); err == nil {
			return nil
		}
		var refused *RequestError
		if errors.As(err, &refused) && refused.Status < 500 {
			return err
		}
		if attempt < pod.Attempts {
			pod.Log("%s, attempt %d of %d: %v", what, attempt, pod.Attempts, err)
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(pod.Pause):
			}
		}
	}
	return err
}

// statusError is nil for a 2xx answer, else the status and the first line
// of the pod's text.
func statusError(response *http.Response) error {
	if response.StatusCode >= 200 && response.StatusCode < 300 {
		return nil
	}
	text, _ := io.ReadAll(io.LimitReader(response.Body, 512))
	line, _, _ := strings.Cut(strings.TrimSpace(string(text)), "\n")
	return &RequestError{Status: response.StatusCode, Text: printable(line)}
}

// printable keeps a text from the network safe to print on the console.
func printable(text string) string {
	return strings.Map(func(r rune) rune {
		if r < 0x20 || r == 0x7f {
			return -1
		}
		return r
	}, text)
}

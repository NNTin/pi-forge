package main

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strings"
	"sync"
	"testing"
)

// The vector of testdata/signature.json, made with the server's own
// signed_message (netinstall/server/agents.py) and checked against it by
// test_signature.py.
type signatureVector struct {
	Seed        string `json:"seed"`
	PublicKey   string `json:"public_key"`
	Fingerprint string `json:"fingerprint"`
	Cases       []struct {
		Method, Path, Body, Challenge, Message, Signature string
	} `json:"cases"`
}

func TestSignaturesAreTheServersByteForByte(t *testing.T) {
	data, err := os.ReadFile("testdata/signature.json")
	if err != nil {
		t.Fatal(err)
	}
	var vector signatureVector
	if err := json.Unmarshal(data, &vector); err != nil {
		t.Fatal(err)
	}
	seed, _ := hex.DecodeString(vector.Seed)
	key := ed25519.NewKeyFromSeed(seed)
	public := key.Public().(ed25519.PublicKey)
	if got := base64.StdEncoding.EncodeToString(public); got != vector.PublicKey {
		t.Errorf("public key %s, the server's %s", got, vector.PublicKey)
	}
	if got := fingerprint(public); got != vector.Fingerprint {
		t.Errorf("fingerprint %s, the server's %s", got, vector.Fingerprint)
	}
	if len(vector.Cases) < 2 {
		t.Fatal("the vector has no cases")
	}
	for _, c := range vector.Cases {
		message := signedMessage(c.Method, c.Path, []byte(c.Body), c.Challenge)
		if string(message) != c.Message {
			t.Errorf("%s %s: message %q, the server's %q", c.Method, c.Path, message, c.Message)
		}
		if got := base64.StdEncoding.EncodeToString(ed25519.Sign(key, message)); got != c.Signature {
			t.Errorf("%s %s: signature %s, the server's %s", c.Method, c.Path, got, c.Signature)
		}
	}
}

func TestTheServerIsAnHTTPAddressOnly(t *testing.T) {
	for text, want := range map[string]string{
		"http://192.168.1.23:8067":  "http://192.168.1.23:8067",
		"http://192.168.1.23:8067/": "http://192.168.1.23:8067",
		"http://192.168.1.23":       "http://192.168.1.23:8067",
		" http://node.lan:9000 ":    "http://node.lan:9000",
		"http://[fd00::23]:8067":    "http://[fd00::23]:8067",
	} {
		got, err := parseServer(text)
		if err != nil || got.String() != want {
			t.Errorf("parseServer(%q) = %v, %v; want %s", text, got, err, want)
		}
	}
	for _, text := range []string{
		"", "192.168.1.23:8067", "https://192.168.1.23:8067", "http://192.168.1.23:8067/agent/",
		"http://user@192.168.1.23:8067", "http://192.168.1.23:8067?x=1", "http://192.168.1.23:8067#x",
		"http://192.168.1.23:0", "http://192.168.1.23:70000", "http://:8067", "ftp://192.168.1.23",
	} {
		if got, err := parseServer(text); err == nil {
			t.Errorf("parseServer(%q) = %v, want an error", text, got)
		}
	}
	if got, err := serverOfEnrollment("192.168.1.23:8067"); err != nil || got.String() != "http://192.168.1.23:8067" {
		t.Errorf("serverOfEnrollment = %v, %v", got, err)
	}
	for _, text := range []string{"http://192.168.1.23:8067", "192.168.1.23:8067/x", ""} {
		if _, err := serverOfEnrollment(text); err == nil {
			t.Errorf("serverOfEnrollment(%q) is no error", text)
		}
	}
}

// deviceAPI is a server of the device API that checks every request as
// netinstall/server/agents.py does: a challenge used once, the signature
// over method, path, body and challenge, JSON bodies with a length.
type deviceAPI struct {
	t          *testing.T
	mu         sync.Mutex
	challenges map[string]bool
	issued     int
	requests   []recorded
	answer     func(method, path string, body []byte) (int, string)
}

type recorded struct {
	Method, Path, Key string
	Body              []byte
}

func newDeviceAPI(t *testing.T, answer func(method, path string, body []byte) (int, string)) (*deviceAPI, *url.URL) {
	api := &deviceAPI{t: t, challenges: map[string]bool{}, answer: answer}
	server := httptest.NewServer(api)
	t.Cleanup(server.Close)
	address, _ := url.Parse(server.URL)
	return api, address
}

func (d *deviceAPI) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if r.URL.RawQuery != "" {
		http.Error(w, "the device API takes no query", http.StatusBadRequest)
		return
	}
	if r.Method == http.MethodGet && r.URL.Path == "/agent/challenge" {
		d.issued++
		challenge := strings.Repeat("c", 40) + string(rune('A'+d.issued%26)) + string(rune('a'+d.issued/26%26)) + "_"
		d.challenges[challenge] = true
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"challenge": "`+challenge+`", "expires_in": 60}`)
		return
	}
	body, _ := io.ReadAll(r.Body)
	if r.Method == http.MethodPost {
		if r.Header.Get("Content-Type") != "application/json" || r.ContentLength != int64(len(body)) {
			http.Error(w, "the body must be application/json with a Content-Length", http.StatusUnsupportedMediaType)
			return
		}
	} else if len(body) != 0 {
		http.Error(w, "the request has no body", http.StatusBadRequest)
		return
	}
	key, err := base64.StdEncoding.DecodeString(r.Header.Get("X-Pi-Forge-Key"))
	signature, err2 := base64.StdEncoding.DecodeString(r.Header.Get("X-Pi-Forge-Signature"))
	challenge := r.Header.Get("X-Pi-Forge-Challenge")
	if err != nil || err2 != nil || len(key) != 32 || len(signature) != 64 || !d.challenges[challenge] {
		http.Error(w, "the challenge is unknown, used or expired; get a new one", http.StatusUnauthorized)
		return
	}
	delete(d.challenges, challenge)
	if !ed25519.Verify(ed25519.PublicKey(key), signedMessage(r.Method, r.URL.Path, body, challenge), signature) {
		http.Error(w, "the signature does not match the key", http.StatusUnauthorized)
		return
	}
	d.requests = append(d.requests, recorded{Method: r.Method, Path: r.URL.Path, Key: fingerprint(key), Body: body})
	status, text := d.answer(r.Method, r.URL.Path, body)
	if strings.HasPrefix(text, "{") {
		w.Header().Set("Content-Type", "application/json")
	}
	w.WriteHeader(status)
	_, _ = io.WriteString(w, text)
}

func testKey(t *testing.T) ed25519.PrivateKey {
	t.Helper()
	seed := sha256.Sum256([]byte(t.Name()))
	return ed25519.NewKeyFromSeed(seed[:])
}

func TestTheClientSignsEveryRequestWithAChallengeOfItsOwn(t *testing.T) {
	api, address := newDeviceAPI(t, func(method, path string, body []byte) (int, string) {
		switch method + " " + path {
		case "POST /agent/enroll":
			return http.StatusOK, `{"status": "pending"}`
		case "POST /agent/report", "POST /agent/commands":
			return http.StatusNoContent, ""
		case "GET /agent/commands":
			return http.StatusOK, `{"commands": [{"id": "` + strings.Repeat("a", 64) + `", "command": "reboot-for-install"}]}`
		}
		return http.StatusNotFound, "not found"
	})
	key := testKey(t)
	client := newClient(address, key)
	ctx := context.Background()

	status, err := client.Enroll(ctx, EnrollRequest{MACs: []string{"dc:a6:32:00:00:01"}, Hostname: "pi-forge-example-1",
		Proof: "proof"})
	if err != nil || status != statusPending {
		t.Fatalf("Enroll = %q, %v", status, err)
	}
	if err := client.Report(ctx, map[string]any{"uptime": 42}); err != nil {
		t.Fatal(err)
	}
	commands, err := client.Commands(ctx)
	if err != nil || len(commands) != 1 || commands[0].Command != commandRebootForInstall {
		t.Fatalf("Commands = %v, %v", commands, err)
	}
	if err := client.Answer(ctx, commands[0].ID, resultRefused, "on Wi-Fi\nonly"); err != nil {
		t.Fatal(err)
	}
	if err := client.Answer(ctx, commands[0].ID, resultAccepted, "ignored"); err != nil {
		t.Fatal(err)
	}

	if api.issued != 5 || len(api.requests) != 5 {
		t.Fatalf("%d challenges for %d requests, want one each", api.issued, len(api.requests))
	}
	want := fingerprint(key.Public().(ed25519.PublicKey))
	for _, request := range api.requests {
		if request.Key != want {
			t.Errorf("%s %s signed by %s, want %s", request.Method, request.Path, request.Key, want)
		}
	}
	var enroll map[string]any
	_ = json.Unmarshal(api.requests[0].Body, &enroll)
	if enroll["public_key"] != base64.StdEncoding.EncodeToString(key.Public().(ed25519.PublicKey)) ||
		enroll["hostname"] != "pi-forge-example-1" || enroll["proof"] != "proof" {
		t.Errorf("enroll body %s", api.requests[0].Body)
	}
	for i, want := range []string{
		`{"id":"` + commands[0].ID + `","reason":"on Wi-Fi only","result":"refused"}`,
		`{"id":"` + commands[0].ID + `","result":"accepted"}`,
	} {
		if got := string(api.requests[3+i].Body); got != want {
			t.Errorf("answer %d: %s, want %s", i, got, want)
		}
	}
}

func TestAnEnrollmentWithoutAProofHasNoProofField(t *testing.T) {
	api, address := newDeviceAPI(t, func(string, string, []byte) (int, string) {
		return http.StatusOK, `{"status": "approved"}`
	})
	if _, err := newClient(address, testKey(t)).Enroll(context.Background(),
		EnrollRequest{MACs: []string{"dc:a6:32:00:00:01"}, Hostname: "pi"}); err != nil {
		t.Fatal(err)
	}
	var body map[string]any
	_ = json.Unmarshal(api.requests[0].Body, &body)
	if _, found := body["proof"]; found || len(body) != 3 {
		t.Errorf("enroll body %s, want public_key, macs and hostname only", api.requests[0].Body)
	}
}

func TestARejectedKeyIsAStatusAndOtherAnswersAreErrors(t *testing.T) {
	answers := map[string][2]any{}
	_, address := newDeviceAPI(t, func(method, path string, body []byte) (int, string) {
		answer := answers[method+" "+path]
		return answer[0].(int), answer[1].(string)
	})
	client := newClient(address, testKey(t))
	ctx := context.Background()

	answers["POST /agent/enroll"] = [2]any{http.StatusForbidden, `{"status": "rejected"}`}
	if status, err := client.Enroll(ctx, EnrollRequest{}); err != nil || status != statusRejected {
		t.Errorf("a rejection: %q, %v", status, err)
	}
	for status, retry := range map[int]bool{
		http.StatusConflict: false, http.StatusBadRequest: false, http.StatusForbidden: false,
		http.StatusTooManyRequests: true, http.StatusServiceUnavailable: true, http.StatusInternalServerError: true,
	} {
		answers["POST /agent/report"] = [2]any{status, "refused\x01 by the server"}
		err := client.Report(ctx, map[string]any{})
		var answer *APIError
		if !errors.As(err, &answer) || answer.Status != status || retryable(err) != retry {
			t.Errorf("HTTP %d: %v, retryable %v; want retryable %v", status, err, retryable(err), retry)
		}
		if answer != nil && answer.Text != "refused? by the server" {
			t.Errorf("HTTP %d: text %q", status, answer.Text)
		}
	}
	answers["GET /agent/commands"] = [2]any{http.StatusOK, `{"commands": `}
	if _, err := client.Commands(ctx); err == nil || retryable(err) != true {
		t.Errorf("a broken answer: %v", err)
	}
}

func TestAnUnreachableServerIsRetryable(t *testing.T) {
	server := httptest.NewServer(http.NotFoundHandler())
	address, _ := url.Parse(server.URL)
	server.Close()
	_, err := newClient(address, testKey(t)).Enroll(context.Background(), EnrollRequest{})
	if err == nil || !retryable(err) || statusOf(err) != 0 {
		t.Errorf("an unreachable server: %v", err)
	}
}

func TestTheClientFollowsNoRedirectAndUsesNoProxy(t *testing.T) {
	elsewhere := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("the client went to %s", r.URL)
	}))
	defer elsewhere.Close()
	// HTTP_PROXY and the like never apply: the transport has no proxy.
	if transport := newClient(&url.URL{Scheme: "http", Host: "192.168.1.23:8067"}, testKey(t)).http.Transport.(*http.Transport); transport.Proxy != nil {
		t.Error("the client's transport has a proxy")
	}
	_, address := newDeviceAPI(t, func(string, string, []byte) (int, string) { return http.StatusFound, "" })
	redirect := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, elsewhere.URL+r.URL.Path, http.StatusFound)
	}))
	defer redirect.Close()
	redirectAddress, _ := url.Parse(redirect.URL)

	if err := newClient(address, testKey(t)).Report(context.Background(), map[string]any{}); statusOf(err) != http.StatusFound {
		t.Errorf("a redirect: %v", err)
	}
	if _, err := newClient(redirectAddress, testKey(t)).challenge(context.Background()); statusOf(err) != http.StatusFound {
		t.Errorf("a redirected challenge: %v", err)
	}
}

func TestALargeAnswerIsRefused(t *testing.T) {
	_, address := newDeviceAPI(t, func(string, string, []byte) (int, string) {
		return http.StatusOK, `{"commands": [], "x": "` + strings.Repeat("x", maxAnswer) + `"}`
	})
	if _, err := newClient(address, testKey(t)).Commands(context.Background()); err == nil ||
		!strings.Contains(err.Error(), "larger than") {
		t.Errorf("a large answer: %v", err)
	}
}

func TestPrintableIsWhatTheServerTakesForAReason(t *testing.T) {
	for text, want := range map[string]string{
		"on Wi-Fi only":          "on Wi-Fi only",
		" two\nlines\t":          "two lines",
		"bell\x07 and é":         "bell? and ?",
		strings.Repeat("x", 600): strings.Repeat("x", maxReason),
	} {
		if got := printable(text, maxReason); got != want {
			t.Errorf("printable(%q) = %q, want %q", text, got, want)
		}
	}
}

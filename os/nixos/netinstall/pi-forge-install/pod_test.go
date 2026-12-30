package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakePod is the pod's HTTP service as the installer sees it.
type fakePod struct {
	t       *testing.T
	server  *httptest.Server
	mu      sync.Mutex
	install func(w http.ResponseWriter, r *http.Request)
	images  map[string][]byte
	queries []url.Values
	reports map[string][]Report
}

func newFakePod(t *testing.T) *fakePod {
	pod := &fakePod{t: t, images: map[string][]byte{}, reports: map[string][]Report{}}
	mux := http.NewServeMux()
	mux.HandleFunc("GET /install", func(w http.ResponseWriter, r *http.Request) {
		pod.mu.Lock()
		pod.queries = append(pod.queries, r.URL.Query())
		handler := pod.install
		pod.mu.Unlock()
		handler(w, r)
	})
	mux.HandleFunc("GET /images/{name}", func(w http.ResponseWriter, r *http.Request) {
		image, ok := pod.images[r.PathValue("name")]
		if !ok {
			http.NotFound(w, r)
			return
		}
		_, _ = w.Write(image)
	})
	for _, path := range []string{"/install/done", "/install/failed"} {
		mux.HandleFunc("POST "+path, func(w http.ResponseWriter, r *http.Request) {
			if r.Header.Get("Content-Type") != "application/json" {
				http.Error(w, "not JSON", http.StatusUnsupportedMediaType)
				return
			}
			var report Report
			if err := json.NewDecoder(r.Body).Decode(&report); err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			pod.mu.Lock()
			pod.reports[path] = append(pod.reports[path], report)
			pod.mu.Unlock()
			w.WriteHeader(http.StatusNoContent)
		})
	}
	pod.server = httptest.NewServer(mux)
	t.Cleanup(pod.server.Close)
	return pod
}

func (pod *fakePod) address() string { return strings.TrimPrefix(pod.server.URL, "http://") }

func (pod *fakePod) answer(status int, body string) {
	pod.mu.Lock()
	defer pod.mu.Unlock()
	pod.install = func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(status)
		_, _ = io.WriteString(w, body)
	}
}

func (pod *fakePod) client(t *testing.T) *Pod {
	client := NewPod(pod.address(), "dc:a6:32:04:aa:0e", "10000000ad0e968c", t.Logf)
	client.Pause = time.Millisecond
	return client
}

func TestFetchInstall(t *testing.T) {
	pod := newFakePod(t)
	pod.answer(http.StatusOK, string(encode(t, validInstall())))
	install, err := pod.client(t).FetchInstall(context.Background())
	if err != nil {
		t.Fatal(err)
	}
	if install.Token != "2026-12-29.1" {
		t.Errorf("install %+v", install)
	}
	query := pod.queries[0]
	if query.Get("mac") != "dc:a6:32:04:aa:0e" || query.Get("serial") != "10000000ad0e968c" {
		t.Errorf("query %v", query)
	}
}

func TestFetchInstallNotFound(t *testing.T) {
	pod := newFakePod(t)
	pod.answer(http.StatusNotFound, "no pending install for dc:a6:32:04:aa:0e\nmore")
	_, err := pod.client(t).FetchInstall(context.Background())
	want := "the pod has no install for dc:a6:32:04:aa:0e: HTTP 404: no pending install for dc:a6:32:04:aa:0e"
	if err == nil || err.Error() != want {
		t.Errorf("error %v, want %q", err, want)
	}
	if len(pod.queries) != 1 {
		t.Errorf("asked %d times; a 404 is not tried again", len(pod.queries))
	}
}

func TestFetchInstallRetriesServerErrors(t *testing.T) {
	pod := newFakePod(t)
	calls := 0
	pod.install = func(w http.ResponseWriter, r *http.Request) {
		calls++
		if calls < 3 {
			http.Error(w, "the image is downloading", http.StatusServiceUnavailable)
			return
		}
		_, _ = w.Write(encode(t, validInstall()))
	}
	if _, err := pod.client(t).FetchInstall(context.Background()); err != nil {
		t.Fatal(err)
	}
	if calls != 3 {
		t.Errorf("%d calls", calls)
	}
	pod.answer(http.StatusInternalServerError, "broken")
	client := pod.client(t)
	_, err := client.FetchInstall(context.Background())
	if err == nil || !strings.Contains(err.Error(), "HTTP 500: broken") {
		t.Errorf("error %v", err)
	}
}

func TestFetchInstallUnreachable(t *testing.T) {
	pod := newFakePod(t)
	client := pod.client(t)
	pod.server.Close()
	client.Attempts = 2
	_, err := client.FetchInstall(context.Background())
	if err == nil || !strings.Contains(err.Error(), "could not get the install settings from "+pod.address()) {
		t.Errorf("error %v", err)
	}
}

func TestReports(t *testing.T) {
	pod := newFakePod(t)
	client := pod.client(t)
	if err := client.Done(context.Background(), "token-1"); err != nil {
		t.Fatal(err)
	}
	if err := client.Failed(context.Background(), "", "refused: no USB drive"); err != nil {
		t.Fatal(err)
	}
	done := pod.reports["/install/done"]
	failed := pod.reports["/install/failed"]
	if len(done) != 1 || done[0] != (Report{MAC: "dc:a6:32:04:aa:0e", Serial: "10000000ad0e968c", Token: "token-1"}) {
		t.Errorf("done %+v", done)
	}
	if len(failed) != 1 || failed[0].Reason != "refused: no USB drive" || failed[0].Token != "" {
		t.Errorf("failed %+v", failed)
	}
}

func TestPrintable(t *testing.T) {
	if got := printable("a\x1b[2Jb\tc\x7f"); got != "a[2Jbc" {
		t.Errorf("%q", got)
	}
}

// runInstall runs the installer against the fake pod, with a fake /sys/block
// whose disks are regular files in dev.
func runInstall(t *testing.T, pod *fakePod, sys *fakeSys, dev string) (int, string) {
	t.Helper()
	failure := filepath.Join(t.TempDir(), "failed")
	config := Config{
		Server:      pod.address(),
		MAC:         "dc:a6:32:04:aa:0e",
		FailureFile: failure,
		SysBlock:    sys.block,
		Dev:         dev,
		Boot:        filepath.Join(t.TempDir(), "boot"),
		Decompress:  []string{"cat"},
		DiskWait:    DiskWait{Settle: 10 * time.Millisecond, Timeout: 100 * time.Millisecond, Poll: 5 * time.Millisecond},
		Stall:       5 * time.Second,
	}
	status := run(context.Background(), config, t.Logf)
	reason, _ := os.ReadFile(failure)
	return status, strings.TrimSpace(string(reason))
}

func installFor(t *testing.T, image []byte, disk string) string {
	value := validInstall()
	value["disk"] = disk
	value["image"] = map[string]any{
		"url":            "/images/test.img.xz",
		"extract_sha256": sha256Of(image),
		"extract_size":   len(image),
	}
	return string(encode(t, value))
}

func TestRunReportsEveryFailure(t *testing.T) {
	image := testImage(64 << 10)
	cases := []struct {
		name     string
		install  string
		disks    func(*fakeSys)
		token    string
		reason   string
		mutation func(pod *fakePod)
	}{
		{
			name:    "no install",
			install: "",
			disks:   func(*fakeSys) {},
			reason:  "the pod has no install for dc:a6:32:04:aa:0e: HTTP 404: no pending install",
		},
		{
			name:    "missing disk",
			install: installFor(t, image, "usb"),
			disks:   func(s *fakeSys) { s.addSD("mmcblk0", 1024) },
			token:   "2026-12-29.1",
			reason:  "refused: the settings name the USB drive, but there is no USB drive",
		},
		{
			name:    "two disks",
			install: installFor(t, image, "usb"),
			disks:   func(s *fakeSys) { s.addUSB("sda", 1024); s.addUSB("sdb", 1024) },
			token:   "2026-12-29.1",
			reason:  "refused: there are 2 USB drives (sda, sdb); leave only the target USB drive connected",
		},
		{
			name:    "small disk",
			install: installFor(t, image, "sd"),
			disks:   func(s *fakeSys) { s.addSD("mmcblk0", 64) },
			token:   "2026-12-29.1",
			reason:  "refused: the SD card mmcblk0 holds 32768 bytes, but the image needs 65536",
		},
		{
			name:    "missing image",
			install: installFor(t, image, "sd"),
			disks:   func(s *fakeSys) { s.addSD("mmcblk0", 1024) },
			token:   "2026-12-29.1",
			reason:  "cannot download the image: HTTP 404: 404 page not found",
			mutation: func(pod *fakePod) {
				delete(pod.images, "test.img.xz")
			},
		},
		{
			name:    "other bytes",
			install: installFor(t, image, "sd"),
			disks:   func(s *fakeSys) { s.addSD("mmcblk0", 1024) },
			token:   "2026-12-29.1",
			reason:  "the bytes on ",
			mutation: func(pod *fakePod) {
				corrupt := append([]byte(nil), image...)
				corrupt[1000] ^= 1
				pod.images["test.img.xz"] = corrupt
			},
		},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			pod := newFakePod(t)
			if c.install == "" {
				pod.answer(http.StatusNotFound, "no pending install")
			} else {
				pod.answer(http.StatusOK, c.install)
			}
			pod.images["test.img.xz"] = image
			if c.mutation != nil {
				c.mutation(pod)
			}
			sys := newFakeSys(t)
			c.disks(sys)
			dev := t.TempDir()
			for _, name := range []string{"mmcblk0", "sda", "sdb"} {
				if err := os.WriteFile(filepath.Join(dev, name), make([]byte, 128<<10), 0o600); err != nil {
					t.Fatal(err)
				}
			}
			status, reason := runInstall(t, pod, sys, dev)
			if status != 1 || !strings.Contains(reason, c.reason) {
				t.Errorf("status %d, reason %q; want 1 and %q", status, reason, c.reason)
			}
			failed := pod.reports["/install/failed"]
			if len(failed) != 1 || failed[0].Reason != reason || failed[0].Token != c.token {
				t.Errorf("reports %+v", pod.reports)
			}
			if len(pod.reports["/install/done"]) != 0 {
				t.Error("reported done")
			}
			// A refused disk is not touched.
			if strings.HasPrefix(reason, "refused") {
				for _, name := range []string{"mmcblk0", "sda", "sdb"} {
					data, _ := os.ReadFile(filepath.Join(dev, name))
					if strings.Trim(string(data), "\x00") != "" {
						t.Errorf("%s was written", name)
					}
				}
			}
		})
	}
}

func TestParseFlags(t *testing.T) {
	config, err := parseFlags([]string{"-server", "192.168.0.152:8067", "-mac", "DC:A6:32:04:AA:0E", "-serial", "10000000ad0e968c"})
	if err != nil || config.MAC != "dc:a6:32:04:aa:0e" || config.Decompress[0] != "xzcat" {
		t.Errorf("%+v, %v", config, err)
	}
	for _, args := range [][]string{
		{"-server", "192.168.0.152", "-mac", "dc:a6:32:04:aa:0e"},
		{"-server", "192.168.0.152:8067", "-mac", "unknown"},
		{"-server", "192.168.0.152:8067", "-mac", "dc:a6:32:04:aa:0e", "extra"},
	} {
		if _, err := parseFlags(args); err == nil {
			t.Errorf("%v was accepted", args)
		}
	}
}

func TestRedirectsStayOnThePod(t *testing.T) {
	elsewhere := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("the installer fetched %s from another host", r.URL)
	}))
	defer elsewhere.Close()
	pod := newFakePod(t)
	mux := http.NewServeMux()
	mux.Handle("/", pod.server.Config.Handler)
	mux.HandleFunc("GET /images/moved.img.xz", func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "/images/test.img.xz", http.StatusFound)
	})
	mux.HandleFunc("GET /images/away.img.xz", func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, elsewhere.URL+"/images/test.img.xz", http.StatusFound)
	})
	pod.server.Config.Handler = mux
	pod.images["test.img.xz"] = []byte("image")
	client := pod.client(t)

	response, err := client.Images.Get("http://" + pod.address() + "/images/moved.img.xz")
	if err != nil {
		t.Fatalf("a redirect on the pod: %v", err)
	}
	body, _ := io.ReadAll(response.Body)
	response.Body.Close()
	if string(body) != "image" {
		t.Errorf("body %q", body)
	}

	for name, get := range map[string]*http.Client{"Images": client.Images, "Client": client.Client} {
		_, err := get.Get("http://" + pod.address() + "/images/away.img.xz")
		if err == nil || !strings.Contains(err.Error(), "the pod redirected to "+elsewhere.URL+"/images/test.img.xz, which is not on the pod") {
			t.Errorf("%s: a redirect to another host: %v", name, err)
		}
	}
	pod.install = func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, elsewhere.URL+"/install", http.StatusFound)
	}
	if _, err := client.FetchInstall(context.Background()); err == nil || !strings.Contains(err.Error(), "which is not on the pod") {
		t.Errorf("FetchInstall followed a redirect to another host: %v", err)
	}
}

func TestRunRefusesAnImageRedirectedElsewhere(t *testing.T) {
	elsewhere := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("the installer fetched %s from another host", r.URL)
	}))
	defer elsewhere.Close()
	image := testImage(64 << 10)
	pod := newFakePod(t)
	mux := http.NewServeMux()
	mux.Handle("/", pod.server.Config.Handler)
	mux.HandleFunc("GET /images/test.img.xz", func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, elsewhere.URL+"/test.img.xz", http.StatusFound)
	})
	pod.server.Config.Handler = mux
	pod.answer(http.StatusOK, installFor(t, image, "sd"))
	sys := newFakeSys(t)
	sys.addSD("mmcblk0", 1024)
	dev := t.TempDir()
	if err := os.WriteFile(filepath.Join(dev, "mmcblk0"), make([]byte, 128<<10), 0o600); err != nil {
		t.Fatal(err)
	}
	status, reason := runInstall(t, pod, sys, dev)
	if status != 1 || !strings.Contains(reason, "cannot download the image") || !strings.Contains(reason, "which is not on the pod") {
		t.Errorf("status %d, reason %q", status, reason)
	}
	if failed := pod.reports["/install/failed"]; len(failed) != 1 || failed[0].Reason != reason {
		t.Errorf("reports %+v", pod.reports)
	}
	data, _ := os.ReadFile(filepath.Join(dev, "mmcblk0"))
	if strings.Trim(string(data), "\x00") != "" {
		t.Error("the disk was written")
	}
}

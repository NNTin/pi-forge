package main

import (
	"encoding/json"
	"strings"
	"testing"
)

const testServer = "192.168.0.152:8067"

func validInstall() map[string]any {
	return map[string]any{
		"token": "2026-12-29.1",
		"image": map[string]any{
			"url":            "/images/pi-forge-nixos-ao-rpi4.img.xz",
			"extract_sha256": strings.Repeat("ab", 32),
			"extract_size":   4096,
		},
		"disk":       "usb",
		"cloud_init": map[string]any{"user-data": "#cloud-config\n", "network-config": "network:\n  version: 2\n"},
	}
}

func encode(t *testing.T, value any) []byte {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestParseInstall(t *testing.T) {
	install, err := ParseInstall(encode(t, validInstall()), testServer)
	if err != nil {
		t.Fatal(err)
	}
	if install.Token != "2026-12-29.1" || install.Disk != DiskUSB || install.Image.ExtractSize != 4096 {
		t.Errorf("parsed %+v", install)
	}
	if got := strings.Join(install.CloudInitNames(), " "); got != "network-config user-data" {
		t.Errorf("cloud-init names %q", got)
	}
}

func TestParseInstallCmdlineAppend(t *testing.T) {
	for _, value := range []string{"", " cfg80211.ieee80211_regdom=DE", " cfg80211.ieee80211_regdom=gb"} {
		install := validInstall()
		install["cmdline_append"] = value
		parsed, err := ParseInstall(encode(t, install), testServer)
		if err != nil || parsed.CmdlineAppend != value {
			t.Errorf("cmdline_append %q: %+v, %v", value, parsed, err)
		}
	}
	// Left out, it is empty: nothing is appended.
	parsed, err := ParseInstall(encode(t, validInstall()), testServer)
	if err != nil || parsed.CmdlineAppend != "" {
		t.Errorf("without cmdline_append: %+v, %v", parsed, err)
	}
}

func TestParseInstallRefusesOtherKernelParameters(t *testing.T) {
	for _, value := range []string{
		"cfg80211.ieee80211_regdom=DE",
		"  cfg80211.ieee80211_regdom=DE",
		" cfg80211.ieee80211_regdom=DEU",
		" cfg80211.ieee80211_regdom=D",
		" cfg80211.ieee80211_regdom=",
		" cfg80211.ieee80211_regdom=DE init=/bin/sh",
		" cfg80211.ieee80211_regdom=DE\n",
		" cfg80211.ieee80211_regdom=ÄÖ",
		" init=/bin/sh",
		" cfg80211xieee80211_regdom=DE",
	} {
		install := validInstall()
		install["cmdline_append"] = value
		_, err := ParseInstall(encode(t, install), testServer)
		if err == nil || !strings.Contains(err.Error(), "cmdline_append must be empty or") {
			t.Errorf("cmdline_append %q: error %v", value, err)
			continue
		}
		// The error names no value.
		if strings.Contains(err.Error(), "init=") || strings.Contains(err.Error(), "regdom=D") {
			t.Errorf("cmdline_append %q: the error holds the value: %v", value, err)
		}
	}
}

func TestParseInstallRefuses(t *testing.T) {
	cases := []struct {
		name   string
		change func(map[string]any)
		reason string
	}{
		{"no token", func(v map[string]any) { delete(v, "token") }, "no token"},
		{"token with a space", func(v map[string]any) { v["token"] = "a b" }, "printable ASCII"},
		{"long token", func(v map[string]any) { v["token"] = strings.Repeat("x", 129) }, "1 to 128"},
		{"unknown disk", func(v map[string]any) { v["disk"] = "nvme" }, `disk must be "sd" or "usb", not "nvme"`},
		{"no disk", func(v map[string]any) { delete(v, "disk") }, `not ""`},
		{"upper-case sha256", func(v map[string]any) {
			v["image"].(map[string]any)["extract_sha256"] = strings.Repeat("AB", 32)
		}, "extract_sha256 must be 64 lower-case hex digits"},
		{"zero size", func(v map[string]any) { v["image"].(map[string]any)["extract_size"] = 0 }, "extract_size must be positive"},
		{"no url", func(v map[string]any) { delete(v["image"].(map[string]any), "url") }, "no image.url"},
		{"image elsewhere", func(v map[string]any) {
			v["image"].(map[string]any)["url"] = "https://github.com/NNTin/pi-forge/releases/download/v1/x.img.xz"
		}, "is not on the pod"},
		{"unknown cloud-init file", func(v map[string]any) {
			v["cloud_init"].(map[string]any)["../cmdline.txt"] = "x"
		}, `cloud_init has "../cmdline.txt"`},
		{"huge cloud-init file", func(v map[string]any) {
			v["cloud_init"].(map[string]any)["user-data"] = strings.Repeat("x", maxCloudInitLength+1)
		}, "more than"},
		{"unknown field", func(v map[string]any) { v["disks"] = "usb" }, `unknown field "disks"`},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			value := validInstall()
			c.change(value)
			_, err := ParseInstall(encode(t, value), testServer)
			if err == nil || !strings.Contains(err.Error(), c.reason) {
				t.Errorf("error %v, want one with %q", err, c.reason)
			}
		})
	}
	if _, err := ParseInstall([]byte(`{} {}`), testServer); err == nil {
		t.Error("two JSON values were accepted")
	}
	if _, err := ParseInstall([]byte(`not json`), testServer); err == nil || !strings.Contains(err.Error(), "not valid JSON") {
		t.Errorf("error %v", err)
	}
}

func TestImageURL(t *testing.T) {
	good := map[string]string{
		"/images/a.img.xz":                         "http://192.168.0.152:8067/images/a.img.xz",
		"images/a.img.xz":                          "http://192.168.0.152:8067/images/a.img.xz",
		"http://192.168.0.152:8067/x/a.img.xz?v=1": "http://192.168.0.152:8067/x/a.img.xz?v=1",
		"/images/a.img.xz#part":                    "http://192.168.0.152:8067/images/a.img.xz",
	}
	for raw, want := range good {
		got, err := ImageURL(raw, testServer)
		if err != nil || got.String() != want {
			t.Errorf("ImageURL(%q) = %v, %v; want %s", raw, got, err, want)
		}
	}
	for _, raw := range []string{
		"http://192.168.0.152/a.img.xz",
		"http://192.168.0.153:8067/a.img.xz",
		"https://192.168.0.152:8067/a.img.xz",
		"//example.com/a.img.xz",
		"http://user@192.168.0.152:8067/a.img.xz",
		"file:///dev/sda",
	} {
		if got, err := ImageURL(raw, testServer); err == nil {
			t.Errorf("ImageURL(%q) = %v, want an error", raw, got)
		}
	}
}

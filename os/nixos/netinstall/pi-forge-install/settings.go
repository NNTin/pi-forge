package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"regexp"
	"sort"
	"strings"
)

// Install is what the pod answers to GET /install: one device's install.
// netinstall/README.md describes it for the server (pi-forge#57).
type Install struct {
	// Token identifies this install. The installer sends it back with
	// /install/done and /install/failed; the pod records it.
	Token string `json:"token"`
	Image Image  `json:"image"`
	// Disk is the target disk: "sd" or "usb".
	Disk string `json:"disk"`
	// CloudInit maps the name of each file the installer writes to the
	// image's boot partition to its contents.
	CloudInit map[string]string `json:"cloud_init"`
	// CmdlineAppend is what Raspberry Pi Imager appends to the boot
	// partition's cmdline.txt for the device's Wi-Fi country (pi-forge#112):
	// " cfg80211.ieee80211_regdom=" and a country code, or empty for none.
	CmdlineAppend string `json:"cmdline_append"`
}

// Image is the release image to write, with the Imager manifest's values.
type Image struct {
	// URL is where the pod serves the image (.img.xz): an http URL on the
	// pod, or a path on it.
	URL string `json:"url"`
	// ExtractSHA256 and ExtractSize describe the decompressed image.
	ExtractSHA256 string `json:"extract_sha256"`
	ExtractSize   int64  `json:"extract_size"`
}

// The target disks the settings may name.
const (
	DiskSD  = "sd"
	DiskUSB = "usb"
)

// CloudInitFiles are the files the installer writes to the boot partition:
// those Raspberry Pi Imager writes for cloudinit and cloudinit-rpi, and
// meta-data for NoCloud.
var CloudInitFiles = []string{"user-data", "network-config", "meta-data"}

const (
	maxTokenLength     = 128
	maxCloudInitLength = 1 << 20
	// maxInstallLength bounds the whole answer, which is held in RAM.
	maxInstallLength = 4 << 20
)

var (
	sha256Hex = regexp.MustCompile(`^[0-9a-f]{64}$`)
	tokenText = regexp.MustCompile(`^[\x21-\x7e]+$`)
	// regulatoryDomain is the only parameter the installer appends to the
	// kernel command line: Imager's, with a two-letter country code, so
	// that nothing else reaches cmdline.txt (init=, for one).
	regulatoryDomain = regexp.MustCompile(`^ cfg80211\.ieee80211_regdom=[A-Za-z]{2}$`)
)

// ParseInstall decodes and checks the pod's answer. server is the pod's
// address (host:port); the image must be served by it.
func ParseInstall(data []byte, server string) (*Install, error) {
	decoder := json.NewDecoder(bytes.NewReader(data))
	// The installer and the server ship in one image: a field the installer
	// does not know is a mistake, not a newer server.
	decoder.DisallowUnknownFields()
	var install Install
	if err := decoder.Decode(&install); err != nil {
		return nil, fmt.Errorf("the pod's install settings are not valid JSON: %w", err)
	}
	if decoder.More() {
		return nil, errors.New("the pod's install settings hold more than one JSON value")
	}
	if err := install.check(server); err != nil {
		return nil, fmt.Errorf("the pod's install settings are not valid: %w", err)
	}
	return &install, nil
}

func (install *Install) check(server string) error {
	if install.Token == "" {
		return errors.New("no token")
	}
	if len(install.Token) > maxTokenLength || !tokenText.MatchString(install.Token) {
		return fmt.Errorf("the token must be 1 to %d printable ASCII characters without spaces", maxTokenLength)
	}
	if install.Disk != DiskSD && install.Disk != DiskUSB {
		return fmt.Errorf("disk must be %q or %q, not %q", DiskSD, DiskUSB, install.Disk)
	}
	if !sha256Hex.MatchString(install.Image.ExtractSHA256) {
		return fmt.Errorf("image.extract_sha256 must be 64 lower-case hex digits, not %q", install.Image.ExtractSHA256)
	}
	if install.Image.ExtractSize <= 0 {
		return fmt.Errorf("image.extract_size must be positive, not %d", install.Image.ExtractSize)
	}
	if _, err := ImageURL(install.Image.URL, server); err != nil {
		return err
	}
	for name, content := range install.CloudInit {
		if !isCloudInitFile(name) {
			return fmt.Errorf("cloud_init has %q; the installer writes only %s", name, strings.Join(CloudInitFiles, ", "))
		}
		if len(content) > maxCloudInitLength {
			return fmt.Errorf("cloud_init %q is %d bytes, more than %d", name, len(content), maxCloudInitLength)
		}
	}
	if install.CmdlineAppend != "" && !regulatoryDomain.MatchString(install.CmdlineAppend) {
		// The value is not named: it is the pod's, and not to be echoed.
		return errors.New(`cmdline_append must be empty or " cfg80211.ieee80211_regdom=" and a two-letter country code`)
	}
	return nil
}

func isCloudInitFile(name string) bool {
	for _, known := range CloudInitFiles {
		if name == known {
			return true
		}
	}
	return false
}

// CloudInitNames are the names of the install's cloud-init files, sorted.
func (install *Install) CloudInitNames() []string {
	names := make([]string, 0, len(install.CloudInit))
	for name := range install.CloudInit {
		names = append(names, name)
	}
	sort.Strings(names)
	return names
}

// ImageURL resolves the image's URL against the pod and checks that the pod
// serves it: the installer fetches nothing from anywhere else.
func ImageURL(raw, server string) (*url.URL, error) {
	if raw == "" {
		return nil, errors.New("no image.url")
	}
	base := &url.URL{Scheme: "http", Host: server, Path: "/"}
	ref, err := url.Parse(raw)
	if err != nil {
		return nil, fmt.Errorf("image.url %q is not a URL: %w", raw, err)
	}
	resolved := base.ResolveReference(ref)
	if resolved.Scheme != "http" || resolved.Host != server || resolved.User != nil {
		return nil, fmt.Errorf("image.url %q is not on the pod (http://%s)", raw, server)
	}
	resolved.Fragment = ""
	return resolved, nil
}

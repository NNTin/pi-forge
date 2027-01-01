package main

import (
	"context"
	"crypto/ed25519"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

// fakeRoot is a device's /sys, /proc and /etc in a directory.
type fakeRoot struct {
	t    *testing.T
	root string
}

func newFakeRoot(t *testing.T) *fakeRoot {
	return &fakeRoot{t: t, root: t.TempDir()}
}

func (f *fakeRoot) write(path, content string) {
	f.t.Helper()
	full := filepath.Join(f.root, path)
	if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
		f.t.Fatal(err)
	}
	if err := os.WriteFile(full, []byte(content), 0o644); err != nil {
		f.t.Fatal(err)
	}
}

// link adds a network interface; device says whether it is hardware.
func (f *fakeRoot) link(name, kind, mac, operstate string, device, wireless bool) {
	base := "/sys/class/net/" + name
	f.write(base+"/type", kind+"\n")
	f.write(base+"/address", mac+"\n")
	f.write(base+"/operstate", operstate+"\n")
	if device {
		f.write(base+"/device/uevent", "")
	}
	if wireless {
		f.write(base+"/phy80211/name", "phy0\n")
	}
}

func (f *fakeRoot) system(addresses map[string][]string, run func(name string, args ...string) ([]byte, error)) *linuxSystem {
	return &linuxSystem{
		Root:      f.root,
		Addresses: func(name string) ([]string, error) { return addresses[name], nil },
		Run: func(_ context.Context, name string, args ...string) ([]byte, error) {
			if run == nil {
				return nil, exec.ErrNotFound
			}
			return run(name, args...)
		},
	}
}

func TestLinksAreTheWiredAndWiFiHardwareOnly(t *testing.T) {
	root := newFakeRoot(t)
	root.link("wlan0", "1", "DC:A6:32:00:00:02", "up", true, true)
	root.link("eth0", "1", "dc:a6:32:00:00:01", "up", true, false)
	root.link("eth1", "1", "00:e0:4c:00:00:03", "down", true, false)
	root.link("lo", "772", "00:00:00:00:00:00", "unknown", false, false)
	root.link("docker0", "1", "02:42:00:00:00:04", "up", false, false)
	root.link("tailscale0", "65534", "", "unknown", false, false)
	system := root.system(map[string][]string{"eth0": {"192.168.1.40"}, "wlan0": {"192.168.1.41", "10.0.0.2"},
		"eth1": {"169.254.0.1"}}, nil)

	links, err := system.Links()
	if err != nil {
		t.Fatal(err)
	}
	want := []Link{
		{Name: "eth0", Kind: linkWired, MAC: "dc:a6:32:00:00:01", Up: true, Address: "192.168.1.40"},
		// A link that is down has no address in the report.
		{Name: "eth1", Kind: linkWired, MAC: "00:e0:4c:00:00:03"},
		{Name: "wlan0", Kind: linkWiFi, MAC: "dc:a6:32:00:00:02", Up: true, Address: "192.168.1.41"},
	}
	if !reflect.DeepEqual(links, want) {
		t.Errorf("links\n%+v\nwant\n%+v", links, want)
	}
	if macs := macsOf(links); !reflect.DeepEqual(macs, []string{"dc:a6:32:00:00:01", "00:e0:4c:00:00:03", "dc:a6:32:00:00:02"}) {
		t.Errorf("MACs %v", macs)
	}
}

// As on the spare Pi 4 of pi-forge#90: NetworkManager had set wlan0 a random
// address for its scans, addr_assign_type 3, while the hardware's was
// dc:a6:32:04:aa:0f.
func TestAnAddressThatIsNotTheHardwaresGivesWayToThePermanentOne(t *testing.T) {
	root := newFakeRoot(t)
	root.link("eth0", "1", "dc:a6:32:00:00:01", "up", true, false)
	root.write("/sys/class/net/eth0/addr_assign_type", "0\n")
	root.link("wlan0", "1", "fa:59:2b:fb:fe:11", "down", true, true)
	root.write("/sys/class/net/wlan0/addr_assign_type", "3\n")
	// NET_ADDR_RANDOM, from a driver without an address of its own.
	root.link("eth1", "1", "2e:00:00:00:00:03", "down", true, false)
	root.write("/sys/class/net/eth1/addr_assign_type", "1\n")
	// NET_ADDR_STOLEN: another device's, which is hardware all the same.
	root.link("eth2", "1", "00:e0:4c:00:00:04", "down", true, false)
	root.write("/sys/class/net/eth2/addr_assign_type", "2\n")
	system := root.system(map[string][]string{"eth0": {"192.168.1.40"}}, nil)
	var asked []string
	system.PermanentMAC = func(name string) (string, error) {
		asked = append(asked, name)
		switch name {
		case "wlan0":
			return "DC:A6:32:00:00:02", nil
		case "eth1":
			return "00:00:00:00:00:00", nil
		}
		return "", errors.New("unexpected")
	}

	links, err := system.Links()
	if err != nil {
		t.Fatal(err)
	}
	macs := map[string]string{}
	for _, link := range links {
		macs[link.Name] = link.MAC
	}
	want := map[string]string{"eth0": "dc:a6:32:00:00:01", "eth1": "", "eth2": "00:e0:4c:00:00:04",
		"wlan0": "dc:a6:32:00:00:02"}
	if !reflect.DeepEqual(macs, want) {
		t.Errorf("MACs %v, want %v", macs, want)
	}
	if !reflect.DeepEqual(asked, []string{"eth1", "wlan0"}) {
		t.Errorf("asked for the permanent address of %v", asked)
	}
	if got := macsOf(links); !reflect.DeepEqual(got, []string{"dc:a6:32:00:00:01", "00:e0:4c:00:00:04", "dc:a6:32:00:00:02"}) {
		t.Errorf("the key's MACs %v", got)
	}

	// Without the permanent address, the link has no MAC rather than a
	// passing one.
	system.PermanentMAC = func(string) (string, error) { return "", errors.New("not supported") }
	links, _ = system.Links()
	for _, link := range links {
		if link.Name == "wlan0" && link.MAC != "" {
			t.Errorf("wlan0's MAC %q without its permanent address", link.MAC)
		}
	}
	system.PermanentMAC = nil
	if got := macsOf(mustLinks(t, system)); !reflect.DeepEqual(got, []string{"dc:a6:32:00:00:01", "00:e0:4c:00:00:04"}) {
		t.Errorf("the key's MACs %v without permanent addresses", got)
	}
}

func mustLinks(t *testing.T, system *linuxSystem) []Link {
	t.Helper()
	links, err := system.Links()
	if err != nil {
		t.Fatal(err)
	}
	return links
}

// On the machine that runs the tests: loopback has no permanent address
// but zeros, a missing interface none, and every hardware interface that
// has one a MAC.
func TestThePermanentAddressOfThisMachine(t *testing.T) {
	if mac, err := permanentMAC("lo"); err == nil && mac != "00:00:00:00:00:00" {
		t.Errorf("loopback's permanent address %q", mac)
	}
	if _, err := permanentMAC("pf90-none0"); err == nil {
		t.Error("a missing interface has a permanent address")
	}
	if _, err := permanentMAC(strings.Repeat("x", 16)); err == nil {
		t.Error("a name longer than IFNAMSIZ has a permanent address")
	}
	entries, _ := os.ReadDir("/sys/class/net")
	for _, entry := range entries {
		if _, err := os.Stat("/sys/class/net/" + entry.Name() + "/device"); err != nil {
			continue
		}
		if mac, err := permanentMAC(entry.Name()); err == nil && !macPattern.MatchString(mac) {
			t.Errorf("%s: permanent address %q", entry.Name(), mac)
		}
	}
}

func TestALinkOfUnknownStateIsUpWithItsCarrier(t *testing.T) {
	// A driver that doesn't track the operstate, as QEMU's USB Ethernet:
	// the carrier says whether it carries traffic. Without a carrier file
	// (the interface is down) or with carrier 0 it is not up.
	for _, c := range []struct {
		carrier string
		up      bool
	}{{"1", true}, {"0", false}, {"", false}} {
		root := newFakeRoot(t)
		root.link("eth0", "1", "52:54:00:12:34:57", "unknown", true, false)
		if c.carrier != "" {
			root.write("/sys/class/net/eth0/carrier", c.carrier+"\n")
		}
		links, err := root.system(map[string][]string{"eth0": {"10.0.2.15"}}, nil).Links()
		if err != nil {
			t.Fatal(err)
		}
		want := Link{Name: "eth0", Kind: linkWired, MAC: "52:54:00:12:34:57"}
		if c.up {
			want.Up, want.Address = true, "10.0.2.15"
		}
		if !reflect.DeepEqual(links, []Link{want}) {
			t.Errorf("carrier %q: links %+v, want %+v", c.carrier, links, want)
		}
	}
	// Any other state is not up, whatever the carrier.
	for _, state := range []string{"down", "dormant", "lowerlayerdown", "notpresent", "testing"} {
		root := newFakeRoot(t)
		root.link("eth0", "1", "52:54:00:12:34:57", state, true, false)
		root.write("/sys/class/net/eth0/carrier", "1\n")
		if links, _ := root.system(nil, nil).Links(); len(links) != 1 || links[0].Up {
			t.Errorf("%s: links %+v", state, links)
		}
	}
}

func TestAWiFiLinkIsUpOnlyWhenAssociated(t *testing.T) {
	root := newFakeRoot(t)
	// wpa_supplicant leaves an interface that is not associated dormant.
	root.link("wlan0", "1", "dc:a6:32:00:00:02", "dormant", true, true)
	links, _ := root.system(map[string][]string{"wlan0": {"192.168.1.41"}}, nil).Links()
	if len(links) != 1 || links[0].Kind != linkWiFi || links[0].Up || links[0].Address != "" {
		t.Errorf("links %+v", links)
	}
}

func TestMACsAreAtMostEightValidOnes(t *testing.T) {
	var links []Link
	for i := 0; i < 12; i++ {
		links = append(links, Link{MAC: "dc:a6:32:00:00:0" + string(rune('0'+i%10))})
	}
	links = append([]Link{{MAC: "00:00:00:00:00:00"}, {MAC: "not a mac"}}, links...)
	macs := macsOf(links)
	if len(macs) != maxMACs || macs[0] != "dc:a6:32:00:00:00" {
		t.Errorf("MACs %v", macs)
	}
	for i, mac := range macs {
		for _, other := range macs[:i] {
			if mac == other {
				t.Errorf("MAC %s twice", mac)
			}
		}
	}
}

func TestTheModelIsExactlyTheDeviceTrees(t *testing.T) {
	root := newFakeRoot(t)
	system := root.system(nil, nil)
	if model, err := system.Model(); model != "" || err != nil {
		t.Errorf("without a device tree: %q, %v", model, err)
	}
	root.write("/proc/device-tree/model", "Raspberry Pi 4 Model B Rev 1.1\x00")
	if model, err := system.Model(); model != "Raspberry Pi 4 Model B Rev 1.1" || err != nil {
		t.Errorf("model %q, %v", model, err)
	}
	root.write("/proc/device-tree/model", "Raspberry Pi 3 Model B Rev 1.2 \x00")
	if model, _ := system.Model(); model != "Raspberry Pi 3 Model B Rev 1.2 " {
		t.Errorf("model %q: only the NUL goes", model)
	}
}

func TestTheHostnameIsOneTheServerTakes(t *testing.T) {
	root := newFakeRoot(t)
	system := root.system(nil, nil)
	for text, want := range map[string]string{"pi-forge-example-1\n": "pi-forge-example-1", "Pi-Forge-2\n": "pi-forge-2"} {
		root.write("/proc/sys/kernel/hostname", text)
		if got, err := system.Hostname(); got != want || err != nil {
			t.Errorf("hostname %q: %q, %v", text, got, err)
		}
	}
	for _, text := range []string{"", "pi_forge", "-pi", "pi.lan", strings.Repeat("a", 64)} {
		root.write("/proc/sys/kernel/hostname", text+"\n")
		if got, err := system.Hostname(); err == nil {
			t.Errorf("hostname %q: %q, want an error", text, got)
		}
	}
}

func TestTheBootOrderComesFromVcgencmd(t *testing.T) {
	root := newFakeRoot(t)
	var asked []string
	config := "[all]\nBOOT_UART=0\nWAKE_ON_GPIO=1\nPOWER_OFF_ON_HALT=0\nDHCP_TIMEOUT=10000\nBOOT_ORDER=0xF412\n"
	system := root.system(nil, func(name string, args ...string) ([]byte, error) {
		asked = append(asked, name+" "+strings.Join(args, " "))
		return []byte(config), nil
	})
	order, err := system.BootOrder(context.Background())
	if order != "0xf412" || err != nil || !reflect.DeepEqual(asked, []string{"vcgencmd bootloader_config"}) {
		t.Errorf("boot order %q, %v, asked %v", order, err, asked)
	}
	config = "[all]\nBOOT_UART=0\n"
	if order, err := system.BootOrder(context.Background()); order != "" || err != nil {
		t.Errorf("without BOOT_ORDER: %q, %v", order, err)
	}
	if order, err := root.system(nil, nil).BootOrder(context.Background()); order != "" || err != nil {
		t.Errorf("without vcgencmd: %q, %v", order, err)
	}
	failing := root.system(nil, func(string, ...string) ([]byte, error) { return nil, errors.New("exit status 255") })
	if _, err := failing.BootOrder(context.Background()); err == nil {
		t.Error("a failing vcgencmd is no error")
	}
}

func TestNetworkFirstIsALowestDigitOfTwo(t *testing.T) {
	for order, want := range map[string]bool{
		"0xf412": true, "0xf2": true, "0x2": true, "0xf21": false, "0xf41": false, "0xf14": false,
		"0x12": true, "": false, "f412": false, "0xg2": false, "0x123456782": false,
	} {
		if got := networkFirst(order); got != want {
			t.Errorf("networkFirst(%q) = %v", order, got)
		}
	}
}

func TestUptimeBootIDAndIdentity(t *testing.T) {
	root := newFakeRoot(t)
	system := root.system(nil, nil)
	root.write("/proc/uptime", "12345.67 40000.00\n")
	if uptime, err := system.Uptime(); uptime != 12345670*time.Millisecond || err != nil {
		t.Errorf("uptime %v, %v", uptime, err)
	}
	root.write("/proc/uptime", "x\n")
	if _, err := system.Uptime(); err == nil {
		t.Error("a broken uptime is no error")
	}
	root.write("/proc/sys/kernel/random/boot_id", "8a2c4f6e-0000-4000-8000-000000000001\n")
	if id, err := system.BootID(); id != "8a2c4f6e-0000-4000-8000-000000000001" || err != nil {
		t.Errorf("boot ID %q, %v", id, err)
	}
	if _, err := system.Identity(); err == nil {
		t.Error("a missing identity is no error")
	}
	root.write(identityPath, `{"built": "2026-12-31T02:41:07Z", "commit": "`+strings.Repeat("0", 40)+
		`", "name": "pi-forge-ao", "release": "nightly"}`+"\n")
	identity, err := system.Identity()
	if err != nil || identity["name"] != "pi-forge-ao" || identity["release"] != "nightly" || len(identity) != 4 {
		t.Errorf("identity %v, %v", identity, err)
	}
	root.write(identityPath, `["pi-forge-ao"]`)
	if _, err := system.Identity(); err == nil {
		t.Error("an identity that is no object is no error")
	}
}

func TestRebootAsksSystemd(t *testing.T) {
	root := newFakeRoot(t)
	var asked []string
	system := root.system(nil, func(name string, args ...string) ([]byte, error) {
		asked = append(asked, name+" "+strings.Join(args, " "))
		return nil, nil
	})
	if err := system.Reboot(context.Background()); err != nil || !reflect.DeepEqual(asked, []string{"systemctl reboot"}) {
		t.Errorf("reboot: %v, asked %v", err, asked)
	}
}

func TestTheKeyIsMadeOnTheDeviceAndRootsOnly(t *testing.T) {
	state := State{Dir: filepath.Join(t.TempDir(), "pi-forge-agent")}
	if key, err := state.Key(); key != nil || err != nil {
		t.Fatalf("a device without a key: %v, %v", key, err)
	}
	key, made, err := state.KeyOrNew()
	if err != nil || !made {
		t.Fatalf("KeyOrNew: %v, %v", made, err)
	}
	assertMode(t, state.Dir, 0o700|os.ModeDir)
	assertMode(t, state.keyFile(), 0o600)
	again, made, err := state.KeyOrNew()
	if err != nil || made || !again.Equal(key) {
		t.Errorf("the key is not kept: made %v, %v", made, err)
	}
	data, _ := os.ReadFile(state.keyFile())
	if !strings.HasPrefix(string(data), "-----BEGIN PRIVATE KEY-----\n") {
		t.Errorf("key.pem is not PKCS #8 PEM: %q", data[:30])
	}
	// Whatever made it readable to others, it is root's only again.
	if err := os.Chmod(state.keyFile(), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := state.Key(); err != nil {
		t.Fatal(err)
	}
	assertMode(t, state.keyFile(), 0o600)

	replaced, err := state.NewKey()
	if err != nil || replaced.Equal(key) {
		t.Errorf("NewKey kept the old key: %v", err)
	}
	if fingerprint(replaced.Public().(ed25519.PublicKey)) == fingerprint(key.Public().(ed25519.PublicKey)) {
		t.Error("the new key has the old fingerprint")
	}
	if err := os.WriteFile(state.keyFile(), []byte("not a key"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := state.Key(); err == nil {
		t.Error("a broken key is no error")
	}
}

func TestADirectoryCloudInitMadeBecomesRootsOnly(t *testing.T) {
	state := State{Dir: filepath.Join(t.TempDir(), "pi-forge-agent")}
	if err := os.Mkdir(state.Dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := state.SaveConfig(Config{Server: "http://192.168.1.23:8067"}); err != nil {
		t.Fatal(err)
	}
	assertMode(t, state.Dir, 0o700|os.ModeDir)
	assertMode(t, state.configFile(), 0o600)
	entries, _ := os.ReadDir(state.Dir)
	if len(entries) != 1 {
		t.Errorf("a write left %d files, want agent.json only", len(entries))
	}
}

func TestTheFilesOfTheStateDirectory(t *testing.T) {
	state := State{Dir: t.TempDir()}
	for _, read := range []func() (any, error){
		func() (any, error) { return state.Config() },
		func() (any, error) { return state.Enrollment() },
		func() (any, error) { return state.Rollout() },
	} {
		if value, err := read(); err != nil || !reflect.ValueOf(value).IsNil() {
			t.Errorf("a missing file: %v, %v", value, err)
		}
	}
	if err := os.WriteFile(state.configFile(), []byte(`{"server": "https://x"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := state.Config(); err == nil {
		t.Error("an agent.json with another server is no error")
	}
	if err := os.WriteFile(state.enrollmentFile(), []byte(`{"server": "192.168.1.23:8067"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := state.Enrollment(); err == nil {
		t.Error("an enrollment without a proof is no error")
	}
	if err := os.WriteFile(state.enrollmentFile(), []byte(`{"enrollment_proof": "p", "server": "192.168.1.23:8067"}`),
		0o600); err != nil {
		t.Fatal(err)
	}
	if enrollment, err := state.Enrollment(); err != nil || enrollment.Proof != "p" || enrollment.Server != "192.168.1.23:8067" {
		t.Errorf("enrollment %+v, %v", enrollment, err)
	}
	if err := state.RemoveEnrollment(); err != nil {
		t.Fatal(err)
	}
	if err := state.RemoveEnrollment(); err != nil {
		t.Errorf("removing a missing enrollment: %v", err)
	}
	rollout := Rollout{Command: strings.Repeat("a", 64), BootID: "b", Reboots: 2}
	if err := state.SaveRollout(rollout); err != nil {
		t.Fatal(err)
	}
	if got, err := state.Rollout(); err != nil || *got != rollout {
		t.Errorf("rollout %+v, %v", got, err)
	}
}

func assertMode(t *testing.T, path string, want os.FileMode) {
	t.Helper()
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	if got := info.Mode() & (os.ModePerm | os.ModeDir); got != want {
		t.Errorf("%s has mode %v, want %v", path, got, want)
	}
}

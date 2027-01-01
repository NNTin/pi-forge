package main

// What the agent reads of the device, and how it reboots it.

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

const (
	linkWired = "wired"
	linkWiFi  = "wifi"
	// ARPHRD_ETHER: Ethernet and Wi-Fi interfaces alike.
	etherType = "1"
	// The server keeps up to 8 MACs per key.
	maxMACs        = 8
	commandTimeout = 15 * time.Second
	identityPath   = "/etc/pi-forge/image.json"
)

var (
	macPattern       = regexp.MustCompile(`^[0-9a-f]{2}(:[0-9a-f]{2}){5}$`)
	hostnamePattern  = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)
	bootOrderLine    = regexp.MustCompile(`^BOOT_ORDER=(0x[0-9a-fA-F]{1,8})$`)
	bootOrderPattern = regexp.MustCompile(`^0x[0-9a-f]{1,8}$`)
)

// Link is a network interface of the device's hardware: wired Ethernet or
// Wi-Fi. Up is whether it has a link: carrier on Ethernet, association on
// Wi-Fi. Address is its first IPv4 address. No network name.
type Link struct {
	Name    string
	Kind    string
	MAC     string
	Up      bool
	Address string
}

// System is the device.
type System interface {
	Hostname() (string, error)
	// Model is the board, exactly as /proc/device-tree/model names it.
	Model() (string, error)
	Links() ([]Link, error)
	// BootOrder is the EEPROM's BOOT_ORDER, such as 0xf412; "" without one.
	BootOrder(ctx context.Context) (string, error)
	Uptime() (time.Duration, error)
	// BootID tells one boot of the system from the next.
	BootID() (string, error)
	// Identity is the image identity, /etc/pi-forge/image.json.
	Identity() (map[string]any, error)
	Reboot(ctx context.Context) error
}

// linuxSystem reads the device below Root ("/" but in tests).
type linuxSystem struct {
	Root string
	// Addresses are the IPv4 addresses of an interface.
	Addresses func(name string) ([]string, error)
	// Run runs a program and returns what it printed.
	Run func(ctx context.Context, name string, args ...string) ([]byte, error)
	// PermanentMAC is the hardware's own address of an interface; nil
	// where it can't be read.
	PermanentMAC func(name string) (string, error)
}

func newLinuxSystem() *linuxSystem {
	return &linuxSystem{Root: "/", Addresses: interfaceAddresses, Run: runProgram, PermanentMAC: permanentMAC}
}

func (s *linuxSystem) file(path string) string { return filepath.Join(s.Root, path) }

func (s *linuxSystem) read(path string) (string, error) {
	data, err := os.ReadFile(s.file(path))
	return string(data), err
}

func (s *linuxSystem) Hostname() (string, error) {
	text, err := s.read("/proc/sys/kernel/hostname")
	if err != nil {
		return "", err
	}
	// The server takes the host names of the device settings: lower case.
	name := strings.ToLower(strings.TrimSpace(text))
	if !hostnamePattern.MatchString(name) {
		return "", fmt.Errorf("the host name %q is not one the server takes: lower-case letters, digits and hyphens", name)
	}
	return name, nil
}

func (s *linuxSystem) Model() (string, error) {
	text, err := s.read("/proc/device-tree/model")
	if errors.Is(err, fs.ErrNotExist) {
		// Not a board with a device tree, such as a VM.
		return "", nil
	}
	if err != nil {
		return "", err
	}
	// The device tree ends the text with a NUL; nothing else changes.
	return strings.TrimRight(text, "\x00"), nil
}

// linkUp is whether an interface carries traffic. Its operstate says so;
// a driver that doesn't track that state, such as some USB Ethernet
// adapters and QEMU's, leaves it "unknown", and then the carrier says it
// (Documentation/networking/operstates.rst). A Wi-Fi link that is not
// associated is "dormant" or "down", never up.
func (s *linuxSystem) linkUp(base string) bool {
	state, _ := s.read(base + "/operstate")
	switch strings.TrimSpace(state) {
	case "up":
		return true
	case "unknown":
		carrier, err := s.read(base + "/carrier")
		return err == nil && strings.TrimSpace(carrier) == "1"
	}
	return false
}

func (s *linuxSystem) Links() ([]Link, error) {
	entries, err := os.ReadDir(s.file("/sys/class/net"))
	if err != nil {
		return nil, err
	}
	var links []Link
	for _, entry := range entries {
		name := entry.Name()
		base := "/sys/class/net/" + name
		// Hardware only: a bridge, a VPN or a container's interface has no device.
		if _, err := os.Stat(s.file(base + "/device")); err != nil {
			continue
		}
		if kind, err := s.read(base + "/type"); err != nil || strings.TrimSpace(kind) != etherType {
			continue
		}
		link := Link{Name: name, Kind: linkWired}
		if s.exists(base+"/wireless") || s.exists(base+"/phy80211") {
			link.Kind = linkWiFi
		}
		link.MAC = s.mac(name)
		link.Up = s.linkUp(base)
		if link.Up {
			addresses, err := s.Addresses(name)
			if err == nil && len(addresses) > 0 {
				link.Address = addresses[0]
			}
		}
		links = append(links, link)
	}
	// Wired first, then by name: eth0 before wlan0.
	sort.SliceStable(links, func(i, j int) bool {
		if links[i].Kind != links[j].Kind {
			return links[i].Kind == linkWired
		}
		return links[i].Name < links[j].Name
	})
	return links, nil
}

// mac is the hardware's own MAC of an interface, or "" without one. The
// address in use is that one unless addr_assign_type says that it was set
// or is random: NetworkManager gives Wi-Fi a random address while it scans
// (pi-forge#90). A key keeps the MACs of its first enrollment, so a passing
// address would name the device by a MAC that is gone after the next boot.
func (s *linuxSystem) mac(name string) string {
	base := "/sys/class/net/" + name
	address, err := s.read(base + "/address")
	if err != nil {
		return ""
	}
	address = strings.ToLower(strings.TrimSpace(address))
	kind, _ := s.read(base + "/addr_assign_type")
	switch strings.TrimSpace(kind) {
	case "1", "3":
		// NET_ADDR_RANDOM, NET_ADDR_SET: not the hardware's.
	default:
		// NET_ADDR_PERM, NET_ADDR_STOLEN, or a kernel that doesn't say.
		return address
	}
	if s.PermanentMAC == nil {
		return ""
	}
	permanent, err := s.PermanentMAC(name)
	permanent = strings.ToLower(permanent)
	if err != nil || !macPattern.MatchString(permanent) || permanent == "00:00:00:00:00:00" {
		return ""
	}
	return permanent
}

func (s *linuxSystem) exists(path string) bool {
	_, err := os.Stat(s.file(path))
	return err == nil
}

// BootOrder asks the firmware with `vcgencmd bootloader_config`, as
// rpi-eeprom-config does. A Pi 3 has no EEPROM, and other machines no
// vcgencmd: their boot order is "".
func (s *linuxSystem) BootOrder(ctx context.Context) (string, error) {
	ctx, cancel := context.WithTimeout(ctx, commandTimeout)
	defer cancel()
	output, err := s.Run(ctx, "vcgencmd", "bootloader_config")
	if errors.Is(err, exec.ErrNotFound) {
		return "", nil
	}
	if err != nil {
		return "", fmt.Errorf("vcgencmd bootloader_config: %w", err)
	}
	return parseBootOrder(output), nil
}

// parseBootOrder is the first BOOT_ORDER of a bootloader configuration, in
// lower case; "" without one.
func parseBootOrder(config []byte) string {
	for _, line := range strings.Split(string(config), "\n") {
		if match := bootOrderLine.FindStringSubmatch(strings.TrimSpace(line)); match != nil {
			return strings.ToLower(match[1])
		}
	}
	return ""
}

// networkFirst is whether the boot order tries network boot first: its
// lowest digit, the first the bootloader tries, is 2.
func networkFirst(order string) bool {
	if !bootOrderPattern.MatchString(order) {
		return false
	}
	value, err := strconv.ParseUint(order[2:], 16, 32)
	return err == nil && value&0xf == 0x2
}

func (s *linuxSystem) Uptime() (time.Duration, error) {
	text, err := s.read("/proc/uptime")
	if err != nil {
		return 0, err
	}
	fields := strings.Fields(text)
	if len(fields) == 0 {
		return 0, fmt.Errorf("/proc/uptime is empty")
	}
	seconds, err := strconv.ParseFloat(fields[0], 64)
	if err != nil || seconds < 0 {
		return 0, fmt.Errorf("/proc/uptime is not valid: %q", text)
	}
	return time.Duration(seconds * float64(time.Second)), nil
}

func (s *linuxSystem) BootID() (string, error) {
	text, err := s.read("/proc/sys/kernel/random/boot_id")
	if err != nil {
		return "", err
	}
	id := strings.TrimSpace(text)
	if id == "" {
		return "", fmt.Errorf("the boot ID is empty")
	}
	return id, nil
}

func (s *linuxSystem) Identity() (map[string]any, error) {
	data, err := os.ReadFile(s.file(identityPath))
	if err != nil {
		return nil, err
	}
	var identity map[string]any
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	if err := decoder.Decode(&identity); err != nil {
		return nil, fmt.Errorf("%s is not a JSON object: %w", identityPath, err)
	}
	return identity, nil
}

func (s *linuxSystem) Reboot(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, commandTimeout)
	defer cancel()
	if output, err := s.Run(ctx, "systemctl", "reboot"); err != nil {
		return fmt.Errorf("systemctl reboot: %w: %s", err, printable(string(output), 200))
	}
	return nil
}

func interfaceAddresses(name string) ([]string, error) {
	link, err := net.InterfaceByName(name)
	if err != nil {
		return nil, err
	}
	addresses, err := link.Addrs()
	if err != nil {
		return nil, err
	}
	var found []string
	for _, address := range addresses {
		if network, ok := address.(*net.IPNet); ok {
			if ip := network.IP.To4(); ip != nil {
				found = append(found, ip.String())
			}
		}
	}
	return found, nil
}

func runProgram(ctx context.Context, name string, args ...string) ([]byte, error) {
	path, err := exec.LookPath(name)
	if err != nil {
		return nil, err
	}
	return exec.CommandContext(ctx, path, args...).CombinedOutput()
}

// macsOf are the MACs of the device's links that the server takes, wired
// first, at most maxMACs. The wired MAC is what the device settings know a
// device by.
func macsOf(links []Link) []string {
	var macs []string
	seen := map[string]bool{}
	for _, link := range links {
		if !macPattern.MatchString(link.MAC) || link.MAC == "00:00:00:00:00:00" || seen[link.MAC] {
			continue
		}
		seen[link.MAC] = true
		macs = append(macs, link.MAC)
		if len(macs) == maxMACs {
			break
		}
	}
	return macs
}

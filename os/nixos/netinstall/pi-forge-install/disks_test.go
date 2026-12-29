package main

import (
	"context"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

// fakeSys builds a /sys/block with the layout of the Pi 4's kernel.
type fakeSys struct {
	t     *testing.T
	root  string
	block string
}

func newFakeSys(t *testing.T) *fakeSys {
	root := t.TempDir()
	block := filepath.Join(root, "block")
	if err := os.MkdirAll(block, 0o755); err != nil {
		t.Fatal(err)
	}
	return &fakeSys{t: t, root: root, block: block}
}

// add creates the disk's device directory under devicePath and links
// /sys/block/name to it.
func (s *fakeSys) add(name, devicePath string, sectors int64, files map[string]string) {
	s.t.Helper()
	dir := filepath.Join(s.root, "devices", devicePath, "block", name)
	if err := os.MkdirAll(filepath.Join(dir, "device"), 0o755); err != nil {
		s.t.Fatal(err)
	}
	all := map[string]string{"size": strconv.FormatInt(sectors, 10) + "\n", "ro": "0\n"}
	for path, content := range files {
		all[path] = content
	}
	for path, content := range all {
		if err := os.WriteFile(filepath.Join(dir, path), []byte(content), 0o644); err != nil {
			s.t.Fatal(err)
		}
	}
	if err := os.Symlink(dir, filepath.Join(s.block, name)); err != nil {
		s.t.Fatal(err)
	}
}

const (
	sdPath  = "platform/emmc2bus/fe340000.mmc/mmc_host/mmc0/mmc0:aaaa"
	usbPath = "platform/scb/fd500000.pcie/pci0000:00/0000:00:00.0/0000:01:00.0/usb2/2-1/2-1:1.0/host0/target0:0:0/0:0:0:0"
)

func (s *fakeSys) addSD(name string, sectors int64) {
	s.add(name, sdPath, sectors, map[string]string{"device/type": "SD\n"})
}

func (s *fakeSys) addUSB(name string, sectors int64) {
	s.add(name, strings.Replace(usbPath, "host0", "host"+name, 1), sectors, nil)
}

func TestScanDisks(t *testing.T) {
	sys := newFakeSys(t)
	sys.addSD("mmcblk0", 62333952)
	sys.add("mmcblk0boot0", sdPath, 8192, map[string]string{"device/type": "MMC\n"})
	sys.add("mmcblk1", "platform/mmc1/mmc1:0001", 1000, map[string]string{"device/type": "SDIO\n"})
	sys.addUSB("sda", 250069680)
	sys.addUSB("sdb", 0) // a card reader without a card
	sys.add("sdc", "platform/ahci/ata1/host2/target2:0:0/2:0:0:0", 1000, nil)
	sys.add("loop0", "virtual", 1000, nil)
	sys.add("ram0", "virtual", 1000, nil)
	sys.add("nvme0n1", "pci0000:00/nvme/nvme0", 1000, nil)
	disks, err := ScanDisks(sys.block)
	if err != nil {
		t.Fatal(err)
	}
	want := []Disk{
		{Name: "mmcblk0", Kind: DiskSD, Size: 62333952 * 512},
		{Name: "sda", Kind: DiskUSB, Size: 250069680 * 512},
	}
	if len(disks) != len(want) {
		t.Fatalf("disks %+v, want %+v", disks, want)
	}
	for i := range want {
		if disks[i] != want[i] {
			t.Errorf("disk %d: %+v, want %+v", i, disks[i], want[i])
		}
	}
}

func TestScanDisksReadOnly(t *testing.T) {
	sys := newFakeSys(t)
	sys.add("mmcblk0", sdPath, 1000, map[string]string{"device/type": "SD\n", "ro": "1\n"})
	disks, err := ScanDisks(sys.block)
	if err != nil || len(disks) != 1 || !disks[0].ReadOnly {
		t.Fatalf("disks %+v, %v", disks, err)
	}
	_, err = ChooseDisk(disks, DiskSD, 10)
	if err == nil || err.Error() != "refused: the SD card mmcblk0 is read-only" {
		t.Errorf("error %v", err)
	}
}

func TestChooseDisk(t *testing.T) {
	sd := Disk{Name: "mmcblk0", Kind: DiskSD, Size: 32 << 30}
	usb := Disk{Name: "sda", Kind: DiskUSB, Size: 8 << 30}
	usb2 := Disk{Name: "sdb", Kind: DiskUSB, Size: 64 << 30}
	got, err := ChooseDisk([]Disk{usb, sd}, DiskSD, 4<<30)
	if err != nil || got != sd {
		t.Errorf("SD card: %+v, %v", got, err)
	}
	got, err = ChooseDisk([]Disk{sd, usb}, DiskUSB, 8<<30)
	if err != nil || got != usb {
		t.Errorf("USB drive of exactly the size: %+v, %v", got, err)
	}
	refusals := []struct {
		disks  []Disk
		kind   string
		size   int64
		reason string
	}{
		{[]Disk{sd}, DiskUSB, 1, "refused: the settings name the USB drive, but there is no USB drive"},
		{nil, DiskSD, 1, "refused: the settings name the SD card, but there is no SD card"},
		{[]Disk{sd, usb, usb2}, DiskUSB, 1, "refused: there are 2 USB drives (sda, sdb); leave only the target USB drive connected"},
		{[]Disk{usb}, DiskUSB, 8<<30 + 1, "refused: the USB drive sda holds 8589934592 bytes, but the image needs 8589934593"},
	}
	for _, r := range refusals {
		_, err := ChooseDisk(r.disks, r.kind, r.size)
		if err == nil || err.Error() != r.reason {
			t.Errorf("error %v, want %q", err, r.reason)
		}
		if _, ok := err.(*RefusalError); !ok {
			t.Errorf("error %T is not a refusal", err)
		}
	}
}

func TestPartitionName(t *testing.T) {
	for disk, want := range map[string]string{"mmcblk0": "mmcblk0p1", "sda": "sda1", "nvme0n1": "nvme0n1p1"} {
		if got := (Disk{Name: disk}).PartitionName(1); got != want {
			t.Errorf("%s: %s, want %s", disk, got, want)
		}
	}
}

func TestWaitForDiskWaitsForASecondDrive(t *testing.T) {
	first := Disk{Name: "sda", Kind: DiskUSB, Size: 1 << 30}
	second := Disk{Name: "sdb", Kind: DiskUSB, Size: 1 << 30}
	scans := 0
	scan := func() ([]Disk, error) {
		scans++
		if scans < 3 {
			return []Disk{first}, nil
		}
		return []Disk{first, second}, nil
	}
	wait := DiskWait{Settle: 30 * time.Millisecond, Timeout: time.Second, Poll: 10 * time.Millisecond}
	_, err := WaitForDisk(context.Background(), scan, wait, DiskUSB, 1)
	if err == nil || !strings.Contains(err.Error(), "there are 2 USB drives") {
		t.Errorf("error %v", err)
	}
}

func TestWaitForDiskTimesOut(t *testing.T) {
	scan := func() ([]Disk, error) { return nil, nil }
	wait := DiskWait{Settle: 10 * time.Millisecond, Timeout: 50 * time.Millisecond, Poll: 10 * time.Millisecond}
	start := time.Now()
	_, err := WaitForDisk(context.Background(), scan, wait, DiskSD, 1)
	if err == nil || !strings.Contains(err.Error(), "there is no SD card") {
		t.Errorf("error %v", err)
	}
	if elapsed := time.Since(start); elapsed < wait.Timeout {
		t.Errorf("gave up after %s, before the timeout", elapsed)
	}
}

func TestWaitForDiskFindsALateDrive(t *testing.T) {
	disk := Disk{Name: "sda", Kind: DiskUSB, Size: 1 << 30}
	scans := 0
	scan := func() ([]Disk, error) {
		scans++
		if scans < 4 {
			return nil, nil
		}
		return []Disk{disk}, nil
	}
	wait := DiskWait{Settle: 20 * time.Millisecond, Timeout: time.Second, Poll: 10 * time.Millisecond}
	got, err := WaitForDisk(context.Background(), scan, wait, DiskUSB, 1)
	if err != nil || got != disk {
		t.Errorf("%+v, %v", got, err)
	}
}

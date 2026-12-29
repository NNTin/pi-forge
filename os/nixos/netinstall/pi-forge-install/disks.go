package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

// Disk is a whole disk the installer may write to.
type Disk struct {
	// Name is the kernel's name, such as mmcblk0 or sda.
	Name string
	// Kind is DiskSD or DiskUSB.
	Kind string
	// Size in bytes.
	Size     int64
	ReadOnly bool
}

// Path is the disk's device node.
func (disk Disk) Path(dev string) string {
	return filepath.Join(dev, disk.Name)
}

// PartitionName is the kernel's name of the disk's partition number n:
// mmcblk0p1, but sda1.
func (disk Disk) PartitionName(n int) string {
	if last := disk.Name[len(disk.Name)-1]; last >= '0' && last <= '9' {
		return fmt.Sprintf("%sp%d", disk.Name, n)
	}
	return fmt.Sprintf("%s%d", disk.Name, n)
}

var usbBus = regexp.MustCompile(`^usb[0-9]+$`)

// ScanDisks lists the SD cards and USB drives in sysBlock (/sys/block).
// Disks without a medium, such as an empty card reader, have size 0 and
// are left out, and so is every disk that is neither: loop and RAM disks,
// eMMC boot partitions, NVMe.
func ScanDisks(sysBlock string) ([]Disk, error) {
	entries, err := os.ReadDir(sysBlock)
	if err != nil {
		return nil, fmt.Errorf("cannot list the disks: %w", err)
	}
	var disks []Disk
	for _, entry := range entries {
		name := entry.Name()
		dir := filepath.Join(sysBlock, name)
		kind := diskKind(dir, name)
		if kind == "" {
			continue
		}
		sectors, err := readInt(filepath.Join(dir, "size"))
		if err != nil {
			return nil, fmt.Errorf("cannot read the size of %s: %w", name, err)
		}
		if sectors == 0 {
			continue
		}
		ro, err := readInt(filepath.Join(dir, "ro"))
		if err != nil {
			return nil, fmt.Errorf("cannot read whether %s is read-only: %w", name, err)
		}
		// sysfs counts 512-byte sectors, whatever the disk's own sector size.
		disks = append(disks, Disk{Name: name, Kind: kind, Size: sectors * 512, ReadOnly: ro != 0})
	}
	return disks, nil
}

// diskKind tells an SD card from a USB drive by the bus it hangs off.
func diskKind(dir, name string) string {
	if strings.HasPrefix(name, "mmcblk") {
		// eMMC boot and RPMB areas have their own names; the card's type
		// says SD, MMC or SDIO.
		if strings.ContainsAny(strings.TrimPrefix(name, "mmcblk"), "bpr") {
			return ""
		}
		kind, err := os.ReadFile(filepath.Join(dir, "device", "type"))
		if err == nil && strings.TrimSpace(string(kind)) == "SD" {
			return DiskSD
		}
		return ""
	}
	if !strings.HasPrefix(name, "sd") {
		return ""
	}
	// /sys/block/sda links to .../usb2/2-1/2-1:1.0/host0/.../block/sda.
	real, err := filepath.EvalSymlinks(dir)
	if err != nil {
		return ""
	}
	for _, part := range strings.Split(real, string(filepath.Separator)) {
		if usbBus.MatchString(part) {
			return DiskUSB
		}
	}
	return ""
}

func readInt(path string) (int64, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return 0, err
	}
	return strconv.ParseInt(strings.TrimSpace(string(data)), 10, 64)
}

// diskNames are the long names of the kinds, for the reasons.
var diskNames = map[string]string{DiskSD: "SD card", DiskUSB: "USB drive"}

// RefusalError is a disk the installer will not write to, and why.
type RefusalError struct{ Reason string }

func (err *RefusalError) Error() string { return err.Reason }

// ChooseDisk is the one disk of the kind, if it can take an image of size
// bytes.
func ChooseDisk(disks []Disk, kind string, size int64) (Disk, error) {
	var matches []Disk
	for _, disk := range disks {
		if disk.Kind == kind {
			matches = append(matches, disk)
		}
	}
	name := diskNames[kind]
	switch {
	case len(matches) == 0:
		return Disk{}, &RefusalError{fmt.Sprintf("refused: the settings name the %s, but there is no %s", name, name)}
	case len(matches) > 1:
		names := make([]string, len(matches))
		for i, disk := range matches {
			names[i] = disk.Name
		}
		return Disk{}, &RefusalError{fmt.Sprintf("refused: there are %d %ss (%s); leave only the target %s connected",
			len(matches), name, strings.Join(names, ", "), name)}
	}
	disk := matches[0]
	if disk.ReadOnly {
		return Disk{}, &RefusalError{fmt.Sprintf("refused: the %s %s is read-only", name, disk.Name)}
	}
	if disk.Size < size {
		return Disk{}, &RefusalError{fmt.Sprintf("refused: the %s %s holds %d bytes, but the image needs %d",
			name, disk.Name, disk.Size, size)}
	}
	return disk, nil
}

// DiskWait is how WaitForDisk waits for the kernel to find the disks: USB
// drives show up a few seconds after boot, and a second drive may show up
// after the first.
type DiskWait struct {
	// Settle: the disks must stay the same for this long.
	Settle time.Duration
	// Timeout: give up waiting for a disk of the kind after this long.
	Timeout time.Duration
	Poll    time.Duration
}

// WaitForDisk scans until the disks have settled, then chooses the target.
func WaitForDisk(ctx context.Context, scan func() ([]Disk, error), wait DiskWait, kind string, size int64) (Disk, error) {
	start := time.Now()
	var last []Disk
	stableSince := start
	for {
		disks, err := scan()
		if err != nil {
			return Disk{}, err
		}
		now := time.Now()
		if !slices.Equal(disks, last) {
			last, stableSince = disks, now
		}
		found := slices.ContainsFunc(disks, func(disk Disk) bool { return disk.Kind == kind })
		settled := now.Sub(stableSince) >= wait.Settle
		if (found && settled) || now.Sub(start) >= wait.Timeout {
			return ChooseDisk(disks, kind, size)
		}
		select {
		case <-ctx.Done():
			return Disk{}, errors.Join(errors.New("stopped waiting for the disks"), ctx.Err())
		case <-time.After(wait.Poll):
		}
	}
}

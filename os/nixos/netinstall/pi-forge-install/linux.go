package main

import (
	"fmt"
	"os"
	"path/filepath"
	"syscall"
	"time"
)

// Block device ioctls of linux/fs.h.
const (
	blkRRPart  = 0x125f // _IO(0x12, 95): re-read the partition table
	blkFlsBuf  = 0x1261 // _IO(0x12, 97): flush and drop the buffer cache
	mountFlags = syscall.MS_NOSUID | syscall.MS_NODEV | syscall.MS_NOEXEC
	// The code page and character set whose modules the initramfs loads.
	fatOptions = "codepage=437,iocharset=iso8859-1"
)

func ioctl(file *os.File, request uintptr) error {
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, file.Fd(), request, 0); errno != 0 {
		return errno
	}
	return nil
}

// isBlockDevice tells a disk from the regular files the unit tests use.
func isBlockDevice(file *os.File) bool {
	info, err := file.Stat()
	return err == nil && info.Mode()&os.ModeDevice != 0 && info.Mode()&os.ModeCharDevice == 0
}

// DropCache makes the next reads of a block device come from the disk.
func DropCache(file *os.File) error {
	if !isBlockDevice(file) {
		return nil
	}
	return ioctl(file, blkFlsBuf)
}

// RereadPartitions makes the kernel read the written partition table.
func RereadPartitions(path string) error {
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	defer file.Close()
	if err := ioctl(file, blkRRPart); err != nil {
		return fmt.Errorf("the kernel did not re-read the partition table of %s: %w", path, err)
	}
	return nil
}

// WaitForPartition waits for the device node of a partition the kernel has
// just found.
func WaitForPartition(sysBlock, dev string, disk Disk, n int, timeout time.Duration) (string, error) {
	name := disk.PartitionName(n)
	path := filepath.Join(dev, name)
	deadline := time.Now().Add(timeout)
	for {
		_, sysErr := os.Stat(filepath.Join(sysBlock, disk.Name, name))
		_, devErr := os.Stat(path)
		if sysErr == nil && devErr == nil {
			return path, nil
		}
		if time.Now().After(deadline) {
			return "", fmt.Errorf("partition %s did not appear within %s", name, timeout)
		}
		time.Sleep(200 * time.Millisecond)
	}
}

// MountBoot mounts a FAT boot partition.
func MountBoot(device, dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	if err := syscall.Mount(device, dir, "vfat", mountFlags, fatOptions); err != nil {
		return fmt.Errorf("cannot mount the boot partition %s: %w", device, err)
	}
	return nil
}

// Unmount unmounts the boot partition, which writes out what is left.
func Unmount(dir string) error {
	if err := syscall.Unmount(dir, 0); err != nil {
		return fmt.Errorf("cannot unmount the boot partition: %w", err)
	}
	return nil
}

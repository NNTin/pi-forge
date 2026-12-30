package main

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
)

const sectorSize = 512

// fatTypes are the MBR partition types of a FAT file system: the boot
// partitions of Raspberry Pi OS and NixOS are FAT32 with LBA (0x0c).
var fatTypes = map[byte]bool{0x01: true, 0x04: true, 0x06: true, 0x0b: true, 0x0c: true, 0x0e: true}

// CheckBootPartition reads the MBR of a written image and checks that its
// first partition is the FAT boot partition that cloud-init reads.
func CheckBootPartition(disk io.ReaderAt) error {
	mbr := make([]byte, sectorSize)
	if _, err := disk.ReadAt(mbr, 0); err != nil {
		return fmt.Errorf("cannot read the partition table: %w", err)
	}
	if mbr[510] != 0x55 || mbr[511] != 0xaa {
		return errors.New("the image has no MBR partition table")
	}
	entry := mbr[446 : 446+16]
	kind := entry[4]
	if kind == 0xee {
		return errors.New("the image has a GPT partition table; the installer knows only MBR images")
	}
	if !fatTypes[kind] {
		return fmt.Errorf("the image's first partition has type 0x%02x, not FAT", kind)
	}
	if binary.LittleEndian.Uint32(entry[12:16]) == 0 {
		return errors.New("the image's first partition is empty")
	}
	return nil
}

// WriteCloudInit writes the cloud-init files into the mounted boot
// partition, each synced to the disk.
func WriteCloudInit(dir string, install *Install) error {
	for _, name := range install.CloudInitNames() {
		path := filepath.Join(dir, name)
		if err := writeSynced(path, []byte(install.CloudInit[name])); err != nil {
			return fmt.Errorf("cannot write %s to the boot partition: %w", name, err)
		}
	}
	return nil
}

func writeSynced(path string, data []byte) error {
	file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return err
	}
	if _, err := file.Write(data); err != nil {
		file.Close()
		return err
	}
	if err := file.Sync(); err != nil {
		file.Close()
		return err
	}
	return file.Close()
}

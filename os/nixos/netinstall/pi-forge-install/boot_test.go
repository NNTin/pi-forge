package main

import (
	"bytes"
	"encoding/binary"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func mbr(kind byte, sectors uint32) []byte {
	sector := make([]byte, sectorSize)
	entry := sector[446:]
	entry[4] = kind
	binary.LittleEndian.PutUint32(entry[8:], 2048)
	binary.LittleEndian.PutUint32(entry[12:], sectors)
	sector[510], sector[511] = 0x55, 0xaa
	return sector
}

func TestCheckBootPartition(t *testing.T) {
	if err := CheckBootPartition(bytes.NewReader(mbr(0x0c, 1024000))); err != nil {
		t.Errorf("FAT32 LBA: %v", err)
	}
	cases := map[string][]byte{
		"no MBR partition table":    make([]byte, sectorSize),
		"GPT partition table":       mbr(0xee, 1),
		"has type 0x83, not FAT":    mbr(0x83, 1),
		"first partition is empty":  mbr(0x0c, 0),
		"cannot read the partition": make([]byte, 100),
	}
	for reason, sector := range cases {
		err := CheckBootPartition(bytes.NewReader(sector))
		if err == nil || !strings.Contains(err.Error(), reason) {
			t.Errorf("error %v, want %q", err, reason)
		}
	}
}

func TestWriteCloudInit(t *testing.T) {
	dir := t.TempDir()
	// The image's own meta-data stays unless the pod sends one.
	if err := os.WriteFile(filepath.Join(dir, "meta-data"), []byte("instance-id: image\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "user-data"), []byte(strings.Repeat("old ", 100)), 0o600); err != nil {
		t.Fatal(err)
	}
	install := &Install{CloudInit: map[string]string{"user-data": "#cloud-config\nhostname: pi\n", "network-config": ""}}
	if err := WriteCloudInit(dir, install); err != nil {
		t.Fatal(err)
	}
	want := map[string]string{
		"user-data":      "#cloud-config\nhostname: pi\n",
		"network-config": "",
		"meta-data":      "instance-id: image\n",
	}
	for name, content := range want {
		got, err := os.ReadFile(filepath.Join(dir, name))
		if err != nil || string(got) != content {
			t.Errorf("%s: %q, %v; want %q", name, got, err, content)
		}
	}
}

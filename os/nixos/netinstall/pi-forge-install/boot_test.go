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

func TestAppendCmdline(t *testing.T) {
	install := &Install{CmdlineAppend: " cfg80211.ieee80211_regdom=de"}
	cases := map[string]struct {
		current *string
		want    string
	}{
		// Imager trims the file, white space at both ends, and appends
		// without a newline.
		"the image's cmdline.txt": {ptr("console=serial0,115200 console=tty1 root=PARTUUID=abcd-02 rootwait\n"),
			"console=serial0,115200 console=tty1 root=PARTUUID=abcd-02 rootwait cfg80211.ieee80211_regdom=de"},
		"white space at both ends": {ptr(" \t root=/dev/mmcblk0p2 rootwait \r\n\n"),
			"root=/dev/mmcblk0p2 rootwait cfg80211.ieee80211_regdom=de"},
		// A missing file is empty to Imager.
		"no cmdline.txt":    {nil, " cfg80211.ieee80211_regdom=de"},
		"empty cmdline.txt": {ptr(""), " cfg80211.ieee80211_regdom=de"},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			path := filepath.Join(dir, CmdlineFile)
			if c.current != nil {
				if err := os.WriteFile(path, []byte(*c.current), 0o600); err != nil {
					t.Fatal(err)
				}
			}
			if err := AppendCmdline(dir, install); err != nil {
				t.Fatal(err)
			}
			got, err := os.ReadFile(path)
			if err != nil || string(got) != c.want {
				t.Errorf("cmdline.txt %q, %v; want %q", got, err, c.want)
			}
		})
	}
}

func TestAppendCmdlineWithNothingToAppend(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, CmdlineFile)
	const current = "root=/dev/mmcblk0p2 rootwait\n"
	if err := os.WriteFile(path, []byte(current), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := AppendCmdline(dir, &Install{}); err != nil {
		t.Fatal(err)
	}
	if got, err := os.ReadFile(path); err != nil || string(got) != current {
		t.Errorf("cmdline.txt %q, %v; want it unchanged", got, err)
	}
	// Without a file, none is written.
	empty := t.TempDir()
	if err := AppendCmdline(empty, &Install{}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(empty, CmdlineFile)); !os.IsNotExist(err) {
		t.Errorf("cmdline.txt was written: %v", err)
	}
}

func TestAppendCmdlineFailsOnAnUnreadableFile(t *testing.T) {
	dir := t.TempDir()
	// A directory where the file should be.
	if err := os.Mkdir(filepath.Join(dir, CmdlineFile), 0o700); err != nil {
		t.Fatal(err)
	}
	err := AppendCmdline(dir, &Install{CmdlineAppend: " cfg80211.ieee80211_regdom=de"})
	if err == nil || !strings.Contains(err.Error(), "cmdline.txt") {
		t.Errorf("error %v", err)
	}
}

func ptr(value string) *string {
	return &value
}

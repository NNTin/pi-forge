package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func testImage(size int) []byte {
	data := make([]byte, size)
	state := uint32(2463534242)
	for i := range data {
		state ^= state << 13
		state ^= state >> 17
		state ^= state << 5
		data[i] = byte(state)
	}
	return data
}

func sha256Of(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

// blankDisk is a regular file of zeros standing in for a disk.
func blankDisk(t *testing.T, size int) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "disk")
	if err := os.WriteFile(path, make([]byte, size), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

func testWriter(t *testing.T, command ...string) *Writer {
	return &Writer{Decompress: command, Stall: 5 * time.Second, Log: t.Logf}
}

func noCache(*os.File) error { return nil }

func TestWriteAndVerify(t *testing.T) {
	image := testImage(3*copyBuffer + 1234)
	disk := blankDisk(t, len(image)+8192)
	err := testWriter(t, "cat").Write(context.Background(), io.NopCloser(bytes.NewReader(image)), disk, int64(len(image)))
	if err != nil {
		t.Fatal(err)
	}
	if err := Verify(disk, int64(len(image)), sha256Of(image), noCache); err != nil {
		t.Fatal(err)
	}
	written, _ := os.ReadFile(disk)
	if !bytes.Equal(written[:len(image)], image) || !bytes.Equal(written[len(image):], make([]byte, 8192)) {
		t.Error("the disk does not hold the image followed by its old bytes")
	}
}

func TestWriteDecompressesXZ(t *testing.T) {
	if _, err := exec.LookPath("xz"); err != nil {
		t.Skip("no xz")
	}
	image := testImage(1 << 20)
	compressed, err := xzCompress(image)
	if err != nil {
		t.Fatal(err)
	}
	disk := blankDisk(t, len(image))
	if err := testWriter(t, "xz", "-dc").Write(context.Background(), io.NopCloser(bytes.NewReader(compressed)), disk, int64(len(image))); err != nil {
		t.Fatal(err)
	}
	if err := Verify(disk, int64(len(image)), sha256Of(image), noCache); err != nil {
		t.Fatal(err)
	}
	// A broken download.
	err = testWriter(t, "xz", "-dc").Write(context.Background(), io.NopCloser(bytes.NewReader(compressed[:len(compressed)/2])), disk, int64(len(image)))
	if err == nil || !strings.Contains(err.Error(), "the image did not decompress") {
		t.Errorf("error %v", err)
	}
}

func xzCompress(data []byte) ([]byte, error) {
	command := exec.Command("xz", "-c", "-0")
	command.Stdin = bytes.NewReader(data)
	return command.Output()
}

func TestWriteRefusesTheWrongSize(t *testing.T) {
	image := testImage(10000)
	disk := blankDisk(t, 20000)
	err := testWriter(t, "cat").Write(context.Background(), io.NopCloser(bytes.NewReader(image)), disk, 9999)
	if err == nil || err.Error() != "the image is larger than its extract_size of 9999 bytes" {
		t.Errorf("larger: %v", err)
	}
	err = testWriter(t, "cat").Write(context.Background(), io.NopCloser(bytes.NewReader(image)), disk, 10001)
	if err == nil || err.Error() != "the image is 10000 bytes, but its extract_size is 10001" {
		t.Errorf("smaller: %v", err)
	}
}

func TestVerifyFindsOtherBytes(t *testing.T) {
	image := testImage(5000)
	disk := blankDisk(t, 5000)
	if err := os.WriteFile(disk, image, 0o600); err != nil {
		t.Fatal(err)
	}
	other := sha256Of(image[1:])
	err := Verify(disk, 5000, other, noCache)
	if err == nil || !strings.Contains(err.Error(), "not the extract_sha256 "+other) {
		t.Errorf("error %v", err)
	}
	err = Verify(disk, 6000, sha256Of(image), noCache)
	if err == nil || !strings.Contains(err.Error(), "could read only 5000 of the 6000 bytes") {
		t.Errorf("short disk: %v", err)
	}
}

// stallingReader sends some bytes, then nothing until it is closed.
type stallingReader struct {
	data   []byte
	closed chan struct{}
}

func (r *stallingReader) Read(p []byte) (int, error) {
	if len(r.data) > 0 {
		n := copy(p, r.data)
		r.data = r.data[n:]
		return n, nil
	}
	<-r.closed
	return 0, io.ErrUnexpectedEOF
}

func (r *stallingReader) Close() error {
	select {
	case <-r.closed:
	default:
		close(r.closed)
	}
	return nil
}

func TestWriteStopsAStalledDownload(t *testing.T) {
	download := &stallingReader{data: testImage(1000), closed: make(chan struct{})}
	disk := blankDisk(t, 4000)
	writer := &Writer{Decompress: []string{"cat"}, Stall: 200 * time.Millisecond, Log: t.Logf}
	start := time.Now()
	err := writer.Write(context.Background(), download, disk, 4000)
	if err == nil || !strings.Contains(err.Error(), "the pod sent nothing for 200ms") {
		t.Errorf("error %v", err)
	}
	if elapsed := time.Since(start); elapsed > 10*time.Second {
		t.Errorf("took %s", elapsed)
	}
}

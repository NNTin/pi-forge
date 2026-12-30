package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"strings"
	"sync"
	"time"
)

// Writer writes a compressed image onto a disk.
type Writer struct {
	// Decompress is the command that turns the download on its stdin into
	// the image on its stdout: busybox's xzcat on the Pi.
	Decompress []string
	// Stall: stop when the download sends nothing for this long.
	Stall time.Duration
	Log   func(format string, args ...any)
}

const copyBuffer = 4 << 20

// Write decompresses download onto the device at path while it arrives.
// The image must be exactly size bytes; the device is synced when it
// returns without an error. Write closes download.
func (w *Writer) Write(ctx context.Context, download io.ReadCloser, path string, size int64) error {
	defer download.Close()
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	stalled := errors.New("the download stalled")
	watchdog := time.AfterFunc(w.Stall, func() {
		cancel(fmt.Errorf("%w: the pod sent nothing for %s", stalled, w.Stall))
		// Unblocks the goroutine that feeds the decompressor.
		download.Close()
	})
	defer watchdog.Stop()

	// O_EXCL on a block device: fail if anything has it open or mounted.
	disk, err := os.OpenFile(path, os.O_WRONLY|os.O_EXCL, 0)
	if err != nil {
		return fmt.Errorf("cannot open %s for writing: %w", path, err)
	}
	defer disk.Close()

	command := exec.CommandContext(ctx, w.Decompress[0], w.Decompress[1:]...)
	command.Stdin = &stallReader{reader: download, watchdog: watchdog, stall: w.Stall}
	// Wait returns this long after the decompressor ended, even when a read
	// of the download still hangs.
	command.WaitDelay = 5 * time.Second
	var stderr limitedBuffer
	command.Stderr = &stderr
	image, err := command.StdoutPipe()
	if err != nil {
		return err
	}
	if err := command.Start(); err != nil {
		return fmt.Errorf("cannot start %s: %w", w.Decompress[0], err)
	}
	written, copyErr := w.copy(disk, image, size)
	if copyErr != nil {
		// Stop the download and the decompressor so that Wait returns.
		download.Close()
		_ = command.Process.Kill()
	}
	waitErr := command.Wait()
	if cause := context.Cause(ctx); errors.Is(cause, stalled) {
		return cause
	}
	switch {
	case copyErr != nil:
		return copyErr
	case waitErr != nil:
		reason := strings.TrimSpace(stderr.String())
		if reason == "" {
			reason = waitErr.Error()
		}
		return fmt.Errorf("the image did not decompress: %s", printable(reason))
	case written != size:
		return fmt.Errorf("the image is %d bytes, but its extract_size is %d", written, size)
	}
	if err := disk.Sync(); err != nil {
		return fmt.Errorf("cannot flush %s: %w", path, err)
	}
	return disk.Close()
}

// copy writes the image to the disk, never more than size bytes, and logs
// the progress.
func (w *Writer) copy(disk io.Writer, image io.Reader, size int64) (int64, error) {
	buffer := make([]byte, copyBuffer)
	var written int64
	next := int64(1)
	start := time.Now()
	for {
		n, err := image.Read(buffer)
		if n > 0 {
			if written+int64(n) > size {
				return written, fmt.Errorf("the image is larger than its extract_size of %d bytes", size)
			}
			if _, werr := disk.Write(buffer[:n]); werr != nil {
				return written, fmt.Errorf("cannot write to the disk at byte %d: %w", written, werr)
			}
			written += int64(n)
			if percent := written * 10 / size; percent >= next {
				w.Log("wrote %d of %d MB (%d%%) in %s", written>>20, size>>20, percent*10, time.Since(start).Round(time.Second))
				next = percent + 1
			}
		}
		if errors.Is(err, io.EOF) {
			return written, nil
		}
		if err != nil {
			return written, fmt.Errorf("cannot read the decompressed image: %w", err)
		}
	}
}

// Verify reads the first size bytes back from the device and compares them
// with the image's extract_sha256. dropCache makes the reads come from the
// disk, not from the kernel's cache of what was just written.
func Verify(path string, size int64, sha256Hex string, dropCache func(*os.File) error) error {
	disk, err := os.Open(path)
	if err != nil {
		return fmt.Errorf("cannot open %s to check it: %w", path, err)
	}
	defer disk.Close()
	if err := dropCache(disk); err != nil {
		return fmt.Errorf("cannot drop the cache of %s: %w", path, err)
	}
	hash := sha256.New()
	read, err := io.CopyBuffer(hash, io.LimitReader(disk, size), make([]byte, copyBuffer))
	if err != nil {
		return fmt.Errorf("cannot read %s back: %w", path, err)
	}
	if read != size {
		return fmt.Errorf("could read only %d of the %d bytes written to %s", read, size, path)
	}
	if got := hex.EncodeToString(hash.Sum(nil)); got != sha256Hex {
		return fmt.Errorf("the bytes on %s have sha256 %s, not the extract_sha256 %s", path, got, sha256Hex)
	}
	return nil
}

// stallReader resets the watchdog whenever data arrives.
type stallReader struct {
	reader   io.Reader
	watchdog *time.Timer
	stall    time.Duration
}

func (r *stallReader) Read(p []byte) (int, error) {
	n, err := r.reader.Read(p)
	if n > 0 {
		r.watchdog.Reset(r.stall)
	}
	return n, err
}

// limitedBuffer keeps the first KiB of what a command writes to stderr.
type limitedBuffer struct {
	mu     sync.Mutex
	buffer bytes.Buffer
}

func (b *limitedBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if room := 1024 - b.buffer.Len(); room > 0 {
		b.buffer.Write(p[:min(len(p), room)])
	}
	return len(p), nil
}

func (b *limitedBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buffer.String()
}

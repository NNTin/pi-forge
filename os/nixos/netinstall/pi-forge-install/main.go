// pi-forge-install is the network installer of pi-forge (pi-forge#30, #55).
// It runs in the installer's initramfs, after /init has an address:
//
//  1. it asks the pod for this device's install, by its MAC;
//  2. it writes the release image to the target disk while decompressing
//     it, and checks the bytes on the disk against extract_sha256;
//  3. it writes the cloud-init files to the image's boot partition;
//  4. it reports the install's token to the pod as done.
//
// It exits 0 when the pod has the done report, and /init reboots. On any
// failure it reports the reason to the pod, writes it to -failure-file and
// exits 1, and /init stays up and shows it: a broken install cannot loop.
// It keeps the device's settings in RAM only and logs none of their values.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"regexp"
	"strings"
	"time"
)

var macAddress = regexp.MustCompile(`^[0-9a-f]{2}(:[0-9a-f]{2}){5}$`)

// Config is where the installer finds the system and the pod.
type Config struct {
	Server, MAC, Serial string
	FailureFile         string
	SysBlock, Dev, Boot string
	Decompress          []string
	DiskWait            DiskWait
	Stall               time.Duration
}

func main() {
	logger := log.New(os.Stderr, "pi-forge-install: ", 0)
	config, err := parseFlags(os.Args[1:])
	if err != nil {
		logger.Print(err)
		os.Exit(2)
	}
	os.Exit(run(context.Background(), config, logger.Printf))
}

func parseFlags(args []string) (Config, error) {
	flags := flag.NewFlagSet("pi-forge-install", flag.ContinueOnError)
	config := Config{
		DiskWait: DiskWait{Settle: 5 * time.Second, Timeout: 30 * time.Second, Poll: 500 * time.Millisecond},
		Stall:    60 * time.Second,
	}
	decompress := "xzcat"
	flags.StringVar(&config.Server, "server", "", "the pod, ADDRESS:PORT")
	flags.StringVar(&config.MAC, "mac", "", "the MAC of the interface that has the address: the device key")
	flags.StringVar(&config.Serial, "serial", "", "the device's serial number, for the pod's log")
	flags.StringVar(&config.FailureFile, "failure-file", "/run/pi-forge-install.failed", "where the reason of a failure goes")
	flags.StringVar(&config.SysBlock, "sys-block", "/sys/block", "the kernel's list of disks")
	flags.StringVar(&config.Dev, "dev", "/dev", "the device nodes")
	flags.StringVar(&config.Boot, "boot", "/mnt/boot", "where the boot partition is mounted")
	flags.StringVar(&decompress, "decompress", decompress, "the command that decompresses the image from stdin to stdout")
	if err := flags.Parse(args); err != nil {
		return config, err
	}
	if flags.NArg() != 0 {
		return config, fmt.Errorf("unexpected arguments: %s", strings.Join(flags.Args(), " "))
	}
	if _, _, err := net.SplitHostPort(config.Server); err != nil {
		return config, fmt.Errorf("-server must be ADDRESS:PORT, not %q", config.Server)
	}
	config.MAC = strings.ToLower(config.MAC)
	if !macAddress.MatchString(config.MAC) {
		return config, fmt.Errorf("-mac must be a MAC address, not %q", config.MAC)
	}
	config.Decompress = strings.Fields(decompress)
	if len(config.Decompress) == 0 {
		return config, errors.New("-decompress is empty")
	}
	return config, nil
}

// run installs, and returns the exit status.
func run(ctx context.Context, config Config, logf func(string, ...any)) int {
	pod := NewPod(config.Server, config.MAC, config.Serial, logf)
	logf("asking %s for the install of %s", config.Server, config.MAC)
	install, err := pod.FetchInstall(ctx)
	if err != nil {
		return fail(ctx, config, pod, "", err, logf)
	}
	if err := installImage(ctx, config, pod, install, logf); err != nil {
		return fail(ctx, config, pod, install.Token, err, logf)
	}
	if err := pod.Done(ctx, install.Token); err != nil {
		// Without the record the pod would install the device again on its
		// next boot: stay up instead.
		return fail(ctx, config, pod, install.Token, fmt.Errorf("the image is installed, but %w", err), logf)
	}
	logf("installed; the pod has recorded it")
	return 0
}

func installImage(ctx context.Context, config Config, pod *Pod, install *Install, logf func(string, ...any)) error {
	image := install.Image
	source, err := ImageURL(image.URL, config.Server)
	if err != nil {
		return err
	}
	// The values only: the cloud-init files hold the user's password hash
	// and the Wi-Fi passphrase.
	logf("install: image %s, %d bytes, disk %s, cloud-init %s",
		source, image.ExtractSize, install.Disk, strings.Join(install.CloudInitNames(), ", "))

	disk, err := WaitForDisk(ctx, func() ([]Disk, error) { return ScanDisks(config.SysBlock) }, config.DiskWait, install.Disk, image.ExtractSize)
	if err != nil {
		return err
	}
	path := disk.Path(config.Dev)
	logf("writing to %s (%s, %d bytes)", path, diskNames[disk.Kind], disk.Size)

	request, err := http.NewRequestWithContext(ctx, http.MethodGet, source.String(), nil)
	if err != nil {
		return err
	}
	response, err := pod.Images.Do(request)
	if err != nil {
		return fmt.Errorf("cannot download the image: %w", err)
	}
	if err := statusError(response); err != nil {
		response.Body.Close()
		return fmt.Errorf("cannot download the image: %w", err)
	}
	writer := &Writer{Decompress: config.Decompress, Stall: config.Stall, Log: logf}
	if err := writer.Write(ctx, response.Body, path, image.ExtractSize); err != nil {
		return err
	}
	logf("checking the %d bytes on %s", image.ExtractSize, path)
	if err := Verify(path, image.ExtractSize, image.ExtractSHA256, DropCache); err != nil {
		return err
	}
	logf("the bytes on %s match extract_sha256", path)
	return writeBootFiles(config, disk, install, logf)
}

func writeBootFiles(config Config, disk Disk, install *Install, logf func(string, ...any)) error {
	path := disk.Path(config.Dev)
	device, err := os.Open(path)
	if err != nil {
		return err
	}
	err = CheckBootPartition(device)
	device.Close()
	if err != nil {
		return err
	}
	if err := RereadPartitions(path); err != nil {
		return err
	}
	boot, err := WaitForPartition(config.SysBlock, config.Dev, disk, 1, 10*time.Second)
	if err != nil {
		return err
	}
	if err := MountBoot(boot, config.Boot); err != nil {
		return err
	}
	writeErr := WriteCloudInit(config.Boot, install)
	if writeErr == nil {
		writeErr = AppendCmdline(config.Boot, install)
	}
	if err := errors.Join(writeErr, Unmount(config.Boot)); err != nil {
		return err
	}
	logf("wrote %s to %s", strings.Join(install.CloudInitNames(), ", "), boot)
	if install.CmdlineAppend != "" {
		logf("appended the Wi-Fi country's regulatory domain to %s", CmdlineFile)
	}
	return nil
}

// fail reports a failure to the pod and leaves its reason for /init.
func fail(ctx context.Context, config Config, pod *Pod, token string, err error, logf func(string, ...any)) int {
	reason := printable(err.Error())
	logf("FAILED: %s", reason)
	if werr := os.WriteFile(config.FailureFile, []byte(reason+"\n"), 0o644); werr != nil {
		logf("cannot write %s: %v", config.FailureFile, werr)
	}
	if rerr := pod.Failed(ctx, token, reason); rerr != nil {
		logf("%v", rerr)
	} else {
		logf("reported the failure to %s", config.Server)
	}
	return 1
}

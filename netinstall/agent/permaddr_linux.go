package main

import (
	"fmt"
	"net"
	"syscall"
	"unsafe"
)

const (
	// linux/sockios.h and linux/ethtool.h.
	siocEthtool     = 0x8946
	ethtoolPermAddr = 0x00000020
	maxAddrLen      = 32
)

// ethtoolPermAddrRequest is struct ethtool_perm_addr with room for the
// address.
type ethtoolPermAddrRequest struct {
	cmd  uint32
	size uint32
	data [maxAddrLen]byte
}

// ifreqData is struct ifreq with its ifr_data member.
type ifreqData struct {
	name [syscall.IFNAMSIZ]byte
	data uintptr
	_    [24 - unsafe.Sizeof(uintptr(0))]byte
}

// permanentMAC is the hardware's own address of an interface, which the
// kernel keeps apart from the address in use (ETHTOOL_GPERMADDR, the
// permaddr of `ip link`).
func permanentMAC(name string) (string, error) {
	if len(name) >= syscall.IFNAMSIZ {
		return "", fmt.Errorf("interface name %q is too long", name)
	}
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_CLOEXEC, 0)
	if err != nil {
		return "", err
	}
	defer syscall.Close(fd)
	request := ethtoolPermAddrRequest{cmd: ethtoolPermAddr, size: maxAddrLen}
	var ifr ifreqData
	copy(ifr.name[:], name)
	ifr.data = uintptr(unsafe.Pointer(&request))
	if _, _, errno := syscall.Syscall(syscall.SYS_IOCTL, uintptr(fd), siocEthtool,
		uintptr(unsafe.Pointer(&ifr))); errno != 0 {
		return "", errno
	}
	if request.size != 6 {
		return "", fmt.Errorf("interface %s has no 6-byte permanent address", name)
	}
	return net.HardwareAddr(request.data[:6]).String(), nil
}

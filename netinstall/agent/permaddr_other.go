//go:build !linux

package main

import "errors"

// permanentMAC needs Linux's ethtool interface; the agent runs on Linux only.
func permanentMAC(string) (string, error) {
	return "", errors.New("the permanent address is read on Linux only")
}

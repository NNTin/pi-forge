package main

// The report, POST /agent/report: what the control page reads of it is
// image {name, release, commit}, model, links [{kind, up}] and boot_order
// (netinstall/README.md, What the control page reads of a report). The
// server refuses a report with a field it doesn't take, so each field goes
// in only when it is within the server's limits (REPORT_FIELDS of
// netinstall/server/agents.py); one it can't read is left out and logged.

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
)

const (
	// The server's limits: a text of up to 200 printable ASCII characters,
	// a model, boot order or version of up to 64, an object of up to 16
	// short values, up to 16 links.
	maxText    = 200
	maxShort   = 64
	maxFields  = 16
	maxLinks   = 16
	maxNameLen = 64
)

func (a *Agent) report(ctx context.Context) map[string]any {
	report := map[string]any{"agent_version": version}
	if identity, err := a.System.Identity(); err != nil {
		a.say("identity", "the image identity is not in the report: %v", err)
	} else if !scalars(identity) {
		a.say("identity", "the image identity is not in the report: it is not an object of up to %d short values", maxFields)
	} else {
		report["image"] = identity
	}
	if model, err := a.System.Model(); err != nil {
		a.say("model", "the board model is not in the report: %v", err)
	} else if model != "" {
		if !isText(model, maxShort) {
			a.say("model", "the board model is not in the report: %q is not up to %d printable characters", model, maxShort)
		} else {
			report["model"] = model
		}
	}
	if links, err := a.System.Links(); err != nil {
		a.say("links", "the network links are not in the report: %v", err)
	} else {
		report["links"] = reportLinks(links)
	}
	if order, err := a.System.BootOrder(ctx); err != nil {
		a.say("boot_order", "the boot order is not in the report: %v", err)
	} else if order != "" {
		report["boot_order"] = order
	}
	if uptime, err := a.System.Uptime(); err != nil {
		a.say("uptime", "the uptime is not in the report: %v", err)
	} else {
		report["uptime"] = int64(uptime.Seconds())
	}
	return report
}

// reportLinks are the links as the report has them: kind, name, up and
// address, never the name of the network a Wi-Fi link is on.
func reportLinks(links []Link) []map[string]any {
	reported := []map[string]any{}
	for _, link := range links {
		if len(reported) == maxLinks {
			break
		}
		if !isText(link.Name, maxText) {
			continue
		}
		entry := map[string]any{"kind": link.Kind, "name": link.Name, "up": link.Up, "address": nil}
		if link.Address != "" {
			entry["address"] = link.Address
		}
		reported = append(reported, entry)
	}
	return reported
}

// isText is printable ASCII of at most limit bytes.
func isText(text string, limit int) bool {
	if len(text) > limit {
		return false
	}
	for i := 0; i < len(text); i++ {
		if text[i] < 0x20 || text[i] > 0x7e {
			return false
		}
	}
	return true
}

// scalars is an object as the server takes it: up to 16 values, each null,
// a boolean, a number or a short text, under a short name.
func scalars(value map[string]any) bool {
	if len(value) > maxFields {
		return false
	}
	for name, item := range value {
		if !isText(name, maxNameLen) {
			return false
		}
		switch item := item.(type) {
		case nil, bool:
		case string:
			if !isText(item, maxText) {
				return false
			}
		case json.Number:
			if number, err := item.Float64(); err != nil || math.IsInf(number, 0) || math.IsNaN(number) {
				return false
			}
		case float64:
			if math.IsInf(item, 0) || math.IsNaN(item) {
				return false
			}
		case int, int64:
		default:
			return false
		}
	}
	return true
}

// describe is a report for the log and `status`: one line, nothing secret.
func describe(report map[string]any) string {
	data, err := json.Marshal(report)
	if err != nil {
		return fmt.Sprint(report)
	}
	return string(data)
}

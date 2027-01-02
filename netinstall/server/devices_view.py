"""The device view: the ConfigMap <release>-devices-view (pi-forge#87).

The control page reads it, and never the device Secret, which holds password
hashes, Wi-Fi passphrases, SSH keys and install tokens. The server rewrites it
whenever the device settings change. It has one key for the settings as a
whole and one per device, under its MAC with - for : as in the install
record:

    settings            {"state": "valid", "devices": 2}
    dc-a6-32-00-00-01   {"hostname": "pi-1", "image": "pi-forge-ao",
                         "channel": "latest", "disk": "sd", "agent": false,
                         "valid": true,
                         "timezone": "Europe/Berlin", "keyboard": "de",
                         "user": {"name": "pi"}, "passwordless_sudo": false,
                         "ssh": {"enabled": true, "password_authentication": false},
                         "wifi": {"ssid": "Home", "open": false, "country": "DE",
                                  "hidden": false, "wpa3_only": false},
                         "interfaces": {"i2c": false, "spi": false, "onewire": false,
                                        "serial": "disabled", "usb_gadget": false},
                         "password_set": true, "wifi_passphrase_set": true,
                         "ssh_key_fingerprints": ["SHA256:..."]}

state is missing (no Secret), invalid or valid: the server installs devices
only while it is valid. A device's valid says whether its own settings are,
and a field that is missing or not valid is null, as is wifi for a device
without Wi-Fi. Besides pi-forge's own fields, the view holds every setting
that Imager's registry (shared/imager_settings.py) marks as shown, by its
devices.yaml field, for the page to pre-fill (pi-forge#113); of the others
only the registry's fact: whether a password hash and a Wi-Fi passphrase are
set, and the SHA-256 fingerprints of the SSH keys. It never holds an install
token or its hash, a password hash, a passphrase or an SSH key. The Wi-Fi
SSID is shown: this reverses pi-forge#104, which kept it out.
"""
import json

SETTINGS_KEY = "settings"
MISSING, INVALID, VALID = "missing", "invalid", "valid"


def view_key(mac):
    return mac.replace(":", "-")


def view_data(state, summaries):
    """The ConfigMap data of the settings' state and their netinstall_devices.Summary by device key."""
    data = {SETTINGS_KEY: json.dumps({"state": state, "devices": len(summaries)}, sort_keys=True)}
    for key, summary in summaries.items():
        data[view_key(key)] = json.dumps({
            **summary.settings,
            **summary.facts,
            "hostname": summary.hostname or None,
            "image": summary.image or None,
            "channel": summary.channel or None,
            "disk": summary.disk or None,
            "agent": summary.agent_enabled,
            "valid": summary.valid,
        }, sort_keys=True)
    return data


class DevicesView:
    """The ConfigMap of the view, which only the server writes.

    set() takes the data it should hold; flush() writes it when the ConfigMap
    holds other data, and is called again until that succeeds. recheck()
    makes the next flush() read the ConfigMap again, so that a view that
    someone else changed or cleared is written again.
    """

    def __init__(self, kube, name, log):
        self.kube, self.name, self.log = kube, name, log
        self.wanted = None
        self.written = None

    def set(self, data):
        self.wanted = dict(data)

    def recheck(self):
        self.written = None

    def flush(self):
        """Write the wanted data if it is not written yet; kube_api.KubernetesError when that fails."""
        if self.wanted is None or self.wanted == self.written:
            return
        configmap = self.kube.get_configmap(self.name)
        if (configmap.get("data") or {}) != self.wanted:
            configmap["data"] = dict(self.wanted)
            self.kube.replace_configmap(configmap)
            self.log("devices-view", name=self.name, devices=len(self.wanted) - 1)
        self.written = self.wanted

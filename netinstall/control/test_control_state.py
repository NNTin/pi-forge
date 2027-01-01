"""control_state: the page's model of the netinstall chart's objects, the
rules of a network install, the rollout state machine and the writes,
against fake Kubernetes objects."""
import base64
import copy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "shared"))
sys.path.insert(0, str(ROOT / "netinstall" / "server"))

import control_state  # noqa: E402
from control_state import (  # noqa: E402
    CANCELLABLE, REBOOTING, REPLACEABLE, REQUESTED, Control, Names, OnceLog, ReleaseList, Report, install_reasons,
    parse_view, rollout_view,
)
from install_state import Entry, Install, Refused, token_sha256  # noqa: E402
from kube_api import Conflict, KubernetesError  # noqa: E402
import netinstall_devices  # noqa: E402
from releases import ReleaseError  # noqa: E402
import rollouts  # noqa: E402
from rollouts import AgentAnswer, RolloutState  # noqa: E402

NAMES = Names(devices_view="netinstall-devices-view", install_record="netinstall-installed",
              agents="netinstall-agents", approvals="netinstall-approvals", rollouts="netinstall-rollouts")
DEVICE_SECRET = "pi-forge-devices"

ONE = "dc:a6:32:00:00:01"    # installable, pi-forge-emeet
TWO = "dc:a6:32:00:00:02"    # installable, an AO image
THREE = "dc:a6:32:00:00:03"  # Wi-Fi only
WIFI_THREE = "dc:a6:32:00:01:03"
IMAGER = "dc:a6:32:00:00:09"  # flashed with Imager: an agent, not in the settings
WIFI_IMAGER = "dc:a6:32:00:01:09"

# What must never reach the page, its answers or its log.
SETTINGS_TOKEN = "settings-token-SECRET-000001"
OLD_ROLLOUT_TOKEN = "rollout-token-SECRET-0000001"
PROOF = "enrollment-proof-SECRET-00000000000000000001"
PI4 = "Raspberry Pi 4 Model B Rev 1.1"
PI3 = "Raspberry Pi 3 Model B Rev 1.2"


def public_key(name):
    """A stand-in ed25519 public key: 32 bytes, base64."""
    return base64.b64encode(hashlib.sha256(f"public key {name}".encode()).digest()).decode()


def fingerprint(name):
    return hashlib.sha256(base64.b64decode(public_key(name))).hexdigest()


def view_entry(hostname, image="pi-forge-emeet", channel="nightly", valid=True, agent=True):
    return json.dumps({"hostname": hostname, "image": image, "channel": channel, "disk": "sd", "agent": agent,
                       "valid": valid})


def report(model=PI4, wired=True, wifi=False, boot_order="0xf412", image="pi-forge-emeet", release="v0.3.1",
           commit="c" * 40):
    links = [{"name": "eth0", "kind": "wired", "up": wired}, {"name": "wlan0", "kind": "wifi", "up": wifi}]
    value = {"links": links, "uptime": 42, "agent_version": "0.1.0"}
    if model:
        value["model"] = model
    if boot_order:
        value["boot_order"] = boot_order
    if image:
        value["image"] = {"name": image, "release": release, "commit": commit}
    return value


def agent(name, macs, hostname, proof_device=None, report_value=None, reported=None, enrolled="2026-12-30T10:00:00Z"):
    return json.dumps({"public_key": public_key(name), "macs": list(macs), "hostname": hostname,
                       "enrolled": enrolled, "proof_device": proof_device, "report": report_value,
                       "reported": reported})


def rollout_value(token, image="pi-forge-emeet", channel="nightly"):
    return base64.b64encode(json.dumps({"image": image, "channel": channel, "install_token": token}).encode()).decode()


def recorded(token, state, agent_answer=None, errors=()):
    return RolloutState(token_sha256(token), token_sha256(SETTINGS_TOKEN), state, tuple(errors), agent_answer)


class FakeKube:
    """ConfigMaps and Secrets by name, with resourceVersions and conflicts.
    reads and writes list every object asked for, in order."""

    def __init__(self):
        self.configmaps, self.secrets = {}, {}
        self.reads, self.writes = [], []
        self.conflicts = 0
        self.failing = False

    @staticmethod
    def object(kind, name, data=None):
        value = {"apiVersion": "v1", "kind": kind, "metadata": {"name": name, "resourceVersion": "1"}}
        if data is not None:
            value["data"] = dict(data)
        return value

    def _get(self, store, name):
        self.reads.append(name)
        if self.failing:
            raise KubernetesError(f"GET {name}: HTTP 500: etcdserver: timeout", 500)
        if name not in store:
            raise KubernetesError(f"GET {name}: HTTP 404: not found", 404)
        return copy.deepcopy(store[name])

    def _replace(self, store, value):
        name = value["metadata"]["name"]
        self.writes.append(name)
        current = store.get(name)
        if current is None:
            raise KubernetesError(f"PUT {name}: HTTP 404: not found", 404)
        if self.conflicts or value["metadata"].get("resourceVersion") != current["metadata"]["resourceVersion"]:
            self.conflicts = max(0, self.conflicts - 1)
            current["metadata"]["resourceVersion"] = str(int(current["metadata"]["resourceVersion"]) + 1)
            raise Conflict(f"PUT {name}: HTTP 409: the object has been modified", 409)
        value = copy.deepcopy(value)
        value["metadata"]["resourceVersion"] = str(int(current["metadata"]["resourceVersion"]) + 1)
        store[name] = value
        return copy.deepcopy(value)

    def get_configmap(self, name):
        return self._get(self.configmaps, name)

    def replace_configmap(self, value):
        return self._replace(self.configmaps, value)

    def get_secret(self, name):
        return self._get(self.secrets, name)

    def replace_secret(self, value):
        return self._replace(self.secrets, value)

    # What the tests change.

    def data(self, kind, name):
        store = self.configmaps if kind == "ConfigMap" else self.secrets
        return store[name].setdefault("data", {})

    def rollouts(self):
        """{MAC: the decoded rollout} of the rollouts Secret."""
        return {key.replace("-", ":"): json.loads(base64.b64decode(value))
                for key, value in (self.secrets[NAMES.rollouts].get("data") or {}).items()}


class FakeGitHub:
    def __init__(self, releases=None):
        self.releases = releases if releases is not None else [
            github_release("v0.3.1", "2026-12-20T00:00:00Z", 2),
            github_release("v0.3.0", "2026-12-01T00:00:00Z", 1, images=("pi-forge-ao",)),
            github_release("nightly", "2026-12-30T00:00:00Z", 3),
        ]
        self.failing = False
        self.requests = 0

    def api_json(self, path, missing=(404,)):
        self.requests += 1
        if self.failing:
            raise ReleaseError("cannot reach GitHub: timed out", transient=True)
        assert path.startswith("/releases?per_page="), path
        return self.releases if "page=1" in path else []


def github_release(tag, published_at, id_, images=control_state.IMAGES, draft=False):
    return {"id": id_, "tag_name": tag, "draft": draft, "published_at": published_at,
            "assets": [{"name": f"{image}.img.xz"} for image in images] + [{"name": "SHA256SUMS"}]}


class Fixture:
    """The objects of a release with three devices in the settings and one
    Pi that only its agent knows:

        ONE    installable, pi-forge-emeet, its key approved by its proof
        TWO    installable, pi-forge-nixos-ao-rpi4, its key approved on the page
        THREE  on Wi-Fi only
        IMAGER flashed with Imager, an agent with two keys, not in the settings

    and a pending key. The record and the rollouts hold secret values that
    must never reach the page."""

    def setup(self):
        self.kube = FakeKube()
        self.github = FakeGitHub()
        self.clock_now = 0.0
        self.logs = []
        kube = self.kube
        kube.configmaps[NAMES.devices_view] = kube.object("ConfigMap", NAMES.devices_view, {
            "settings": json.dumps({"state": "valid", "devices": 3}),
            "dc-a6-32-00-00-01": view_entry("pi-one"),
            "dc-a6-32-00-00-02": view_entry("pi-two", image="pi-forge-nixos-ao-rpi4", channel="latest"),
            "dc-a6-32-00-00-03": view_entry("pi-three"),
        })
        entry = Entry(token_sha256(SETTINGS_TOKEN), attempts=1, done=True,
                      install=Install(image="pi-forge-emeet", channel="v0.3.1", release="v0.3.1", commit="a" * 40,
                                      image_sha256="b" * 64, disk="sd", finished="2026-12-30T09:00:00Z"),
                      proof_sha256=token_sha256(PROOF))
        kube.configmaps[NAMES.install_record] = kube.object("ConfigMap", NAMES.install_record, {
            "dc-a6-32-00-00-01": entry.to_text(), "dc-a6-32-00-00-03": entry.to_text()})
        kube.configmaps[NAMES.agents] = kube.object("ConfigMap", NAMES.agents, {
            fingerprint("one"): agent("one", [ONE], "pi-one", proof_device=ONE, report_value=report(),
                                      reported="2026-12-31T10:00:00Z"),
            fingerprint("two"): agent("two", [TWO], "pi-two", report_value=report(image="pi-forge-nixos-ao-rpi4"),
                                      reported="2026-12-31T10:00:05Z"),
            fingerprint("three"): agent("three", [THREE, WIFI_THREE], "pi-three", proof_device=THREE,
                                        report_value=report(wired=False, wifi=True), reported="2026-12-31T10:00:07Z"),
            fingerprint("imager-old"): agent("imager-old", [IMAGER], "pi-imager-old", report_value=report(
                image="pi-forge-ao", boot_order=""), reported="2026-12-31T08:00:00Z",
                enrolled="2026-12-01T00:00:00Z"),
            fingerprint("imager"): agent("imager", [IMAGER, WIFI_IMAGER], "pi-imager", report_value=report(
                image="pi-forge-ao", boot_order=""), reported="2026-12-31T09:00:00Z"),
            fingerprint("pending"): agent("pending", ["dc:a6:32:00:00:07"], "pi-new"),
            fingerprint("rejected"): agent("rejected", ["dc:a6:32:00:00:08"], "pi-bad"),
        })
        kube.configmaps[NAMES.approvals] = kube.object("ConfigMap", NAMES.approvals, {
            fingerprint("two"): "approved", fingerprint("imager"): "approved",
            fingerprint("imager-old"): "approved", fingerprint("rejected"): "rejected"})
        kube.secrets[NAMES.rollouts] = kube.object("Secret", NAMES.rollouts, {})
        # The device Secret is there, as in the cluster: the page must never ask for it.
        kube.secrets[DEVICE_SECRET] = kube.object("Secret", DEVICE_SECRET, {
            "devices.yaml": base64.b64encode(f"install_token: {SETTINGS_TOKEN}".encode()).decode()})
        self.releases = ReleaseList(self.github, clock=lambda: self.clock_now)
        self.control = Control(kube, NAMES, self.releases, self.log)

    def log(self, event, **fields):
        self.logs.append({"event": event, **fields})

    def set_rollout(self, mac, token, state=None, agent_answer=None, errors=(), image="pi-forge-emeet"):
        """A rollout in the Secret, and its state in the record when given."""
        self.kube.data("Secret", NAMES.rollouts)[mac.replace(":", "-")] = rollout_value(token, image=image)
        if state is not None:
            self.kube.data("ConfigMap", NAMES.install_record)[f"{mac.replace(':', '-')}.rollout"] = recorded(
                token, state, agent_answer, errors).to_text()

    def secret_values(self):
        """Every value the page must never show: tokens, their hashes, the
        proof and its hash, public keys and the device Secret."""
        values = {SETTINGS_TOKEN, token_sha256(SETTINGS_TOKEN), PROOF, token_sha256(PROOF), OLD_ROLLOUT_TOKEN,
                  token_sha256(OLD_ROLLOUT_TOKEN)}
        for value in self.kube.rollouts().values():
            values |= {value["install_token"], token_sha256(value["install_token"])}
        for text in self.kube.configmaps[NAMES.agents]["data"].values():
            values.add(json.loads(text)["public_key"])
        values.add(self.kube.secrets[DEVICE_SECRET]["data"]["devices.yaml"])
        return values


class ViewTest(unittest.TestCase):
    def test_reads_the_devices_and_the_state(self):
        logs = []
        state, devices = parse_view({"data": {
            "settings": json.dumps({"state": "invalid", "devices": 2}),
            "dc-a6-32-00-00-01": view_entry("pi-one"),
            "dc-a6-32-00-00-02": json.dumps({"hostname": None, "image": None, "channel": "latest", "disk": None,
                                             "agent": False, "valid": False}),
            "dc-a6-32-00-00-03": "{broken",
            "dc-a6-32-00-00-04": json.dumps({"hostname": "x", "install_token": "SECRET"}),
            "not-a-mac": view_entry("x"),
        }}, lambda event, **fields: logs.append(event))
        self.assertEqual(state, "invalid")
        self.assertEqual(sorted(devices), [ONE, TWO])
        self.assertEqual(devices[ONE].hostname, "pi-one")
        self.assertEqual((devices[TWO].hostname, devices[TWO].valid), ("", False))
        self.assertEqual(logs, ["view-invalid", "view-invalid"])

    def test_an_empty_view_is_unknown(self):
        self.assertEqual(parse_view({}, print), ("unknown", {}))


class ReportTest(unittest.TestCase):
    def of(self, **values):
        return Report.of(report(**values), "2026-12-31T10:00:00Z")

    def test_links(self):
        self.assertEqual(self.of(wired=True, wifi=False).links, "LAN")
        self.assertEqual(self.of(wired=False, wifi=True).links, "Wi-Fi")
        self.assertEqual(self.of(wired=True, wifi=True).links, "LAN and Wi-Fi")
        self.assertEqual(self.of(wired=False, wifi=False).links, "none")
        # A link counts only when it says it is up, and of what kind.
        odd = Report.of({"links": [{"name": "eth0", "up": True}, {"kind": "wired", "up": "yes"}, "eth0"]}, "")
        self.assertFalse(odd.wired)

    def test_boot_order(self):
        for boot_order, first in (("0xf412", True), ("0x2", True), ("0xF412", True), ("0xf41", False),
                                  ("0xf21", False), ("0xf142", True), ("", None), ("network", None),
                                  ("0x", None), ("0x123456789", None)):
            with self.subTest(boot_order=boot_order):
                self.assertEqual(self.of(boot_order=boot_order).network_first, first)

    def test_a_pi_3(self):
        self.assertTrue(self.of(model=PI3).pi3)
        self.assertTrue(self.of(model="", image="pi-forge-nixos-ao-rpi3").pi3)
        self.assertFalse(self.of(model=PI4).pi3)
        self.assertFalse(self.of(model="", image="pi-forge-ao").pi3)

    def test_a_broken_report_is_empty(self):
        empty = Report.of({"image": "pi-forge-ao", "links": {"kind": "wired"}, "model": 4, "boot_order": 0x2}, "t")
        self.assertEqual((empty.image, empty.model, empty.wired, empty.network_first), ("", "", False, None))


class InstallReasonsTest(unittest.TestCase):
    """Which devices can be network installed, and why the others can't."""

    def setUp(self):
        _, self.view = parse_view({"data": {"dc-a6-32-00-00-01": view_entry("pi-one"),
                                            "dc-a6-32-00-00-02": view_entry("pi-bad", valid=False)}}, print)

    def reasons(self, view=ONE, settings="valid", **values):
        return install_reasons(settings, self.view.get(view), Report.of(report(**values), "t"))

    def test_installable(self):
        self.assertEqual(self.reasons(), ())

    def test_without_a_model_the_board_is_unknown(self):
        # Fail closed: the device settings' Pi 4 image doesn't make the board a Pi 4.
        self.assertEqual(self.reasons(model=""), ("board model unknown",))
        without = {name: value for name, value in report().items() if name != "model"}
        self.assertEqual(install_reasons("valid", self.view[ONE], Report.of(without, "t")), ("board model unknown",))

    def test_not_in_the_device_settings(self):
        self.assertEqual(self.reasons(view=IMAGER), ("not in the device settings",))

    def test_settings_not_valid(self):
        self.assertEqual(self.reasons(view=TWO), ("its device settings are not valid",))
        self.assertEqual(self.reasons(settings="invalid"), ("its device settings are not valid",))
        self.assertEqual(self.reasons(settings="unknown"), ("its device settings are not valid",))

    def test_no_agent_report(self):
        self.assertEqual(install_reasons("valid", self.view[ONE], None), ("no agent report",))
        self.assertEqual(install_reasons("valid", None, None), ("not in the device settings", "no agent report"))

    def test_wifi_only(self):
        self.assertEqual(self.reasons(wired=False, wifi=True), ("Wi-Fi only",))
        self.assertEqual(self.reasons(wired=False, wifi=False), ("no wired link up",))
        self.assertEqual(self.reasons(wired=True, wifi=True), ())

    def test_boot_order(self):
        self.assertEqual(self.reasons(boot_order=""), ("boot order unknown",))
        self.assertEqual(self.reasons(boot_order="0xf41"), ("boot order not network first",))

    def test_a_pi_3(self):
        self.assertEqual(self.reasons(model=PI3, boot_order=""),
                         ("a Raspberry Pi 3: network install is for the Pi 4 only", "boot order unknown"))
        self.assertEqual(self.reasons(model="", image="pi-forge-nixos-emeet-rpi3")[0],
                         "a Raspberry Pi 3: network install is for the Pi 4 only")
        self.assertEqual(self.reasons(model="Raspberry Pi 5 Model B Rev 1.0"), ("not a Raspberry Pi 4",))

    def test_every_reason_at_once(self):
        self.assertEqual(self.reasons(view=IMAGER, model=PI3, wired=False, wifi=True, boot_order="0xf41"), (
            "not in the device settings", "a Raspberry Pi 3: network install is for the Pi 4 only", "Wi-Fi only",
            "boot order not network first"))


class RolloutStateMachineTest(unittest.TestCase):
    """What the page makes of the rollouts Secret and the record's state."""

    TOKEN = "rollout-token-SECRET-0000009"

    def view(self, state=None, agent_answer=None, token=None, errors=()):
        rollout = rollouts.parse({"data": {"dc-a6-32-00-00-01": rollout_value(self.TOKEN)}}, print)[ONE]
        state_value = recorded(token or self.TOKEN, state, agent_answer, errors) if state else None
        return rollout_view(rollout, state_value)

    def test_no_rollout(self):
        self.assertIsNone(rollout_view(None, recorded(self.TOKEN, rollouts.DONE)))

    def test_requested_until_the_server_applies_it(self):
        self.assertEqual(self.view().state, REQUESTED)
        # The record's state is of an older rollout.
        self.assertEqual(self.view(rollouts.DONE, token=OLD_ROLLOUT_TOKEN).state, REQUESTED)

    def test_armed_then_rebooting(self):
        self.assertEqual(self.view(rollouts.ARMED).state, rollouts.ARMED)
        accepted = AgentAnswer(rollouts.ACCEPTED, "", "2026-12-31T10:00:00Z")
        self.assertEqual(self.view(rollouts.ARMED, accepted).state, REBOOTING)

    def test_a_refusal_stays_armed_with_its_reason(self):
        refused = AgentAnswer(rollouts.REFUSED, "not on wired Ethernet", "2026-12-31T10:00:00Z")
        view = self.view(rollouts.ARMED, refused)
        self.assertEqual((view.state, view.reason), (rollouts.ARMED, "not on wired Ethernet"))

    def test_the_record_s_states(self):
        for state in (rollouts.INSTALLING, rollouts.DONE, rollouts.FAILED, rollouts.SUPERSEDED):
            with self.subTest(state=state):
                accepted = AgentAnswer(rollouts.ACCEPTED, "", "2026-12-31T10:00:00Z")
                self.assertEqual(self.view(state, accepted).state, state)

    def test_invalid_with_its_errors(self):
        view = self.view(rollouts.INVALID, errors=["rollout dc:a6:32:00:00:01: channel: is no channel"])
        self.assertEqual((view.state, view.errors), (rollouts.INVALID, ("rollout dc:a6:32:00:00:01: channel: is no channel",)))
        self.assertEqual(self.view(rollouts.DONE, errors=["x"]).errors, ())

    def test_image_and_channel_but_never_the_token(self):
        view = self.view(rollouts.ARMED)
        self.assertEqual((view.image, view.channel), ("pi-forge-emeet", "nightly"))
        self.assertNotIn(self.TOKEN, repr(view))
        self.assertNotIn(token_sha256(self.TOKEN), repr(view))

    def test_cancellable_until_installing_never_after(self):
        self.assertEqual(set(CANCELLABLE), {REQUESTED, rollouts.ARMED, REBOOTING, rollouts.INVALID})
        for state in (rollouts.INSTALLING, rollouts.DONE, rollouts.FAILED, rollouts.SUPERSEDED):
            self.assertNotIn(state, CANCELLABLE)
        # Every state is either cancellable, replaceable or installing.
        states = {REQUESTED, REBOOTING, *rollouts.STATES}
        self.assertEqual(states - set(CANCELLABLE) - set(REPLACEABLE), {rollouts.INSTALLING})
        self.assertEqual(set(CANCELLABLE) & set(REPLACEABLE), {rollouts.INVALID})


class SnapshotTest(unittest.TestCase, Fixture):
    def setUp(self):
        self.setup()
        self.snapshot = self.control.snapshot()

    def test_every_pi_once(self):
        devices = {device.id: device for device in self.snapshot.devices}
        self.assertEqual(sorted(devices), ["agent-dc-a6-32-00-00-09", "dc-a6-32-00-00-01", "dc-a6-32-00-00-02",
                                           "dc-a6-32-00-00-03"])
        self.assertEqual(devices["dc-a6-32-00-00-03"].macs, (THREE, WIFI_THREE))
        imager = devices["agent-dc-a6-32-00-00-09"]
        # Its two keys share a MAC: one Pi, named by its newest enrollment.
        self.assertEqual((imager.mac, imager.macs, imager.hostname), ("", (IMAGER, WIFI_IMAGER), "pi-imager"))
        self.assertEqual({key.fingerprint for key in imager.keys}, {fingerprint("imager"), fingerprint("imager-old")})

    def test_installable_devices_and_reasons(self):
        reasons = {device.mac or device.id: device.reasons for device in self.snapshot.devices}
        self.assertEqual(reasons[ONE], ())
        self.assertEqual(reasons[TWO], ())
        self.assertEqual(reasons[THREE], ("Wi-Fi only",))
        self.assertEqual(reasons["agent-dc-a6-32-00-00-09"], ("not in the device settings", "boot order unknown"))

    def test_the_newest_report_counts(self):
        imager = self.snapshot.devices[-1]
        self.assertEqual(imager.report.time, "2026-12-31T09:00:00Z")
        self.assertEqual(self.snapshot.device(THREE).report.links, "Wi-Fi")

    def test_running_from_the_agent_or_the_record(self):
        self.assertEqual(self.snapshot.device(ONE).running.source, "agent")
        data = self.kube.data("ConfigMap", NAMES.agents)
        value = json.loads(data[fingerprint("one")])
        value["report"] = {"uptime": 1}
        data[fingerprint("one")] = json.dumps(value)
        running = self.control.snapshot().device(ONE).running
        self.assertEqual((running.image, running.release, running.commit, running.source),
                         ("pi-forge-emeet", "v0.3.1", "a" * 40, "install record"))
        # Neither: unknown. TWO has no install in the record.
        value = json.loads(data[fingerprint("two")])
        value["report"] = {"uptime": 1}
        data[fingerprint("two")] = json.dumps(value)
        self.assertIsNone(self.control.snapshot().device(TWO).running)

    def test_a_report_from_before_the_last_install_is_stale(self):
        # As in pi-forge#90: a rollout installed an image whose agent is off
        # (or absent, as in v0.3.1). The agent of the wiped system reported
        # last, before the install finished: it no longer says what the
        # device runs, nor its links.
        data = self.kube.data("ConfigMap", NAMES.install_record)
        entry = Entry.from_text(data["dc-a6-32-00-00-01"])
        data["dc-a6-32-00-00-01"] = replace(entry, install=replace(
            entry.install, image="pi-forge-ao", channel="nightly", release="nightly", commit="d" * 40,
            finished="2026-12-31T10:30:00Z")).to_text()
        device = self.control.snapshot().device(ONE)
        self.assertTrue(device.stale)
        self.assertEqual(device.report.time, "2026-12-31T10:00:00Z")
        self.assertEqual((device.running.image, device.running.release, device.running.commit, device.running.source),
                         ("pi-forge-ao", "nightly", "d" * 40, "install record"))
        self.assertEqual(device.reasons, ("no agent report since its last install",))
        self.assertFalse(device.can_roll_out)

        # The new system's agent reports after the install: current again.
        agents = self.kube.data("ConfigMap", NAMES.agents)
        value = json.loads(agents[fingerprint("one")])
        value["reported"] = "2026-12-31T10:31:00Z"
        agents[fingerprint("one")] = json.dumps(value)
        device = self.control.snapshot().device(ONE)
        self.assertFalse(device.stale)
        self.assertEqual((device.running.source, device.reasons), ("agent", ()))

        # A report at the very second the install finished is not older.
        value["reported"] = "2026-12-31T10:30:00Z"
        agents[fingerprint("one")] = json.dumps(value)
        self.assertFalse(self.control.snapshot().device(ONE).stale)

    def test_an_install_that_has_not_finished_leaves_the_report_current(self):
        data = self.kube.data("ConfigMap", NAMES.install_record)
        entry = Entry.from_text(data["dc-a6-32-00-00-01"])
        data["dc-a6-32-00-00-01"] = replace(entry, done=False, attempts=1, install=replace(
            entry.install, finished="")).to_text()
        device = self.control.snapshot().device(ONE)
        self.assertFalse(device.stale)
        self.assertEqual(device.running.source, "agent")

    def test_pending_rejected_and_approved_keys(self):
        self.assertEqual([key.fingerprint for key in self.snapshot.pending], [fingerprint("pending")])
        self.assertEqual(self.snapshot.pending[0].macs, ("dc:a6:32:00:00:07",))
        # A rejected key is gone; an approved one belongs to its device.
        self.assertIsNone(self.snapshot.key(fingerprint("rejected")))
        self.assertEqual(self.snapshot.key(fingerprint("one")).status, "approved")
        self.assertEqual([key.fingerprint for key in self.snapshot.device(TWO).keys], [fingerprint("two")])

    def test_holds_no_secret(self):
        text = repr(self.snapshot)
        for value in self.secret_values():
            self.assertNotIn(value, text)

    def test_reads_only_the_chart_s_objects(self):
        self.assertEqual(set(self.kube.reads), {NAMES.devices_view, NAMES.install_record, NAMES.agents,
                                                NAMES.approvals, NAMES.rollouts})
        self.assertNotIn(DEVICE_SECRET, self.kube.reads)
        self.assertEqual(self.kube.writes, [])

    def test_a_missing_rollouts_secret_is_no_rollouts(self):
        del self.kube.secrets[NAMES.rollouts]
        self.assertIsNone(self.control.snapshot().device(ONE).rollout)
        self.kube.failing = True
        with self.assertRaises(KubernetesError):
            self.control.snapshot()

    def test_broken_entries_are_logged_once(self):
        self.kube.data("ConfigMap", NAMES.agents)["f" * 64] = "{broken"
        self.control.snapshot()
        self.control.snapshot()
        self.assertEqual([line["event"] for line in self.logs], ["agents-invalid"])


class RolloutWriteTest(unittest.TestCase, Fixture):
    def setUp(self):
        self.setup()

    def start(self, mac=ONE, image="pi-forge-emeet", channel="nightly", wiped=True, hostname="", wifi=None):
        self.control.start_rollout(mac, image, channel, wiped, hostname, "owner", wifi=wifi)

    def refused(self, status, action, *args, **kwargs):
        with self.assertRaises(Refused) as refusal:
            action(*args, **kwargs)
        self.assertEqual(refusal.exception.status, status, refusal.exception.text)
        return refusal.exception.text

    def test_writes_image_channel_and_a_new_token(self):
        self.start(channel="v0.3.1")
        written = self.kube.rollouts()[ONE]
        self.assertEqual(set(written), {"image", "channel", "install_token"})
        self.assertEqual((written["image"], written["channel"]), ("pi-forge-emeet", "v0.3.1"))
        # As the device settings require it (#56): at least 22 characters.
        self.assertTrue(netinstall_devices.INSTALL_TOKEN.fullmatch(written["install_token"]))
        self.assertGreaterEqual(len(written["install_token"]), 22)
        self.assertEqual(self.kube.writes, [NAMES.rollouts])
        self.assertEqual(self.logs, [{"event": "rollout-requested", "device": ONE, "hostname": "pi-one",
                                      "image": "pi-forge-emeet", "channel": "v0.3.1", "wifi": False,
                                      "user": "owner"}])
        self.assertEqual(self.control.snapshot().device(ONE).rollout.state, REQUESTED)
        self.assertFalse(self.control.snapshot().device(ONE).rollout.wifi)

    def test_writes_the_wifi_of_the_form(self):
        # pi-forge#104: written as the device settings have it, never shown or logged.
        self.start(wifi={"ssid": "SECRET-net", "password": "SECRET-passphrase", "country": "nl"})
        written = self.kube.rollouts()[ONE]
        self.assertEqual(written["wifi"], {"ssid": "SECRET-net", "password": "SECRET-passphrase", "country": "NL"})
        device = self.control.snapshot().device(ONE)
        self.assertTrue(device.rollout.wifi)
        self.assertNotIn("SECRET", repr(device))
        self.assertEqual(self.logs[-1]["wifi"], True)
        self.assertNotIn("SECRET", json.dumps(self.logs))
        # What the server merges from it.
        settings = netinstall_devices.load(
            "devices:\n  'dc:a6:32:00:00:01':\n    hostname: pi-one\n    image: pi-forge-ao\n    channel: nightly\n"
            "    disk: sd\n    user: {name: pi}\n    ssh_authorized_keys: [ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAA"
            "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA k]\n    install_token: settings-token-0000000000001\n")[ONE]
        merged = netinstall_devices.merge_rollout(settings, written)
        self.assertEqual((merged.wifi.ssid, merged.wifi.password, merged.wifi.country),
                         ("SECRET-net", "SECRET-passphrase", "NL"))

    def test_an_open_network_has_no_password(self):
        self.start(wifi={"ssid": "Open network", "password": "", "country": "DE"})
        self.assertEqual(self.kube.rollouts()[ONE]["wifi"], {"ssid": "Open network", "country": "DE"})

    def test_wifi_that_is_not_valid_is_refused_without_its_value(self):
        for wifi, named in (({"ssid": "SECRET-" + "x" * 30, "password": "", "country": "DE"}, "the network name"),
                            ({"ssid": "SECRET-net", "password": "SECRET", "country": "DE"}, "the passphrase"),
                            ({"ssid": "SECRET-net", "password": "", "country": "SECRET"}, "the country"),
                            ({"ssid": "SECRET-net", "password": "", "country": "DE", "more": "x"},
                             "the Wi-Fi fields"),
                            ({"ssid": "SECRET-net\n", "password": "", "country": "DE"}, "the network name")):
            with self.subTest(named=named):
                text = self.refused(400, self.start, wifi=wifi)
                self.assertIn(named, text)
                self.assertNotIn("SECRET", text)
        self.assertEqual(self.kube.rollouts(), {})
        self.assertEqual(self.logs, [])

    def test_every_rollout_gets_its_own_token(self):
        self.start()
        first = self.kube.rollouts()[ONE]["install_token"]
        self.kube.data("ConfigMap", NAMES.install_record)["dc-a6-32-00-00-01.rollout"] = recorded(
            first, rollouts.DONE).to_text()
        self.start(channel="latest")
        self.assertNotEqual(self.kube.rollouts()[ONE]["install_token"], first)

    def test_the_merged_settings_would_pass_the_device_settings_check(self):
        self.start()
        devices = netinstall_devices.load((ROOT / "netinstall" / "devices.example.yaml").read_text())
        example = next(iter(devices.values()))
        merged = netinstall_devices.merge_rollout(example, self.kube.rollouts()[ONE])
        self.assertEqual(merged.image.name, "pi-forge-emeet")

    def test_other_devices_get_no_rollout(self):
        text = self.refused(409, self.start, mac=THREE)
        self.assertIn("Wi-Fi only", text)
        self.refused(404, self.start, mac=IMAGER)
        self.refused(404, self.start, mac="dc:a6:32:00:00:99")
        self.assertEqual(self.kube.writes, [])

    def test_one_rollout_at_a_time(self):
        for state in (None, rollouts.ARMED, rollouts.INSTALLING):
            with self.subTest(state=state):
                self.set_rollout(ONE, OLD_ROLLOUT_TOKEN, state)
                self.refused(409, self.start)
        accepted = AgentAnswer(rollouts.ACCEPTED, "", "2026-12-31T10:00:00Z")
        self.set_rollout(ONE, OLD_ROLLOUT_TOKEN, rollouts.ARMED, accepted)
        self.assertIn("rebooting", self.refused(409, self.start))
        self.assertEqual(self.kube.writes, [])

    def test_replaces_a_finished_rollout(self):
        for state in REPLACEABLE:
            with self.subTest(state=state):
                self.set_rollout(ONE, OLD_ROLLOUT_TOKEN, state)
                self.start()
                self.assertNotEqual(self.kube.rollouts()[ONE]["install_token"], OLD_ROLLOUT_TOKEN)

    def test_the_image_and_channel_are_checked(self):
        for image in ("pi-forge-nixos-ao-rpi3", "raspios-lite", ""):
            self.refused(400, self.start, image=image)
        for channel in ("", "main", "v0.3.1 ", "../latest"):
            self.refused(400, self.start, channel=channel)
        self.assertIn("no published release", self.refused(400, self.start, channel="v9.9.9"))
        self.assertIn("has no pi-forge-emeet", self.refused(400, self.start, channel="v0.3.0"))
        self.assertEqual(self.kube.writes, [])

    def test_v_tags_need_github_s_list(self):
        self.github.failing = True
        self.refused(503, self.start, channel="v0.3.1")
        # latest and nightly don't.
        self.start(channel="latest")

    def test_the_wipe_must_be_confirmed(self):
        self.assertIn("wipes the disk", self.refused(400, self.start, wiped=False))
        self.assertEqual(self.kube.writes, [])

    def test_ao_images_need_the_host_name(self):
        for hostname in ("", "pi-one", "PI-TWO"):
            text = self.refused(400, self.start, mac=TWO, image="pi-forge-ao", hostname=hostname)
            self.assertIn("/var/lib/ao", text)
        self.start(mac=TWO, image="pi-forge-ao", hostname="pi-two")
        self.assertEqual(self.kube.rollouts()[TWO]["image"], "pi-forge-ao")

    def test_a_device_running_ao_needs_the_host_name_for_any_image(self):
        self.assertTrue(self.control.snapshot().device(TWO).wipes_ao("pi-forge-emeet"))
        self.refused(400, self.start, mac=TWO, image="pi-forge-emeet")
        self.assertFalse(self.control.snapshot().device(ONE).wipes_ao("pi-forge-emeet"))
        self.assertTrue(self.control.snapshot().device(ONE).wipes_ao("pi-forge-nixos-ao-rpi4"))

    def test_without_the_secret_or_with_a_conflict(self):
        del self.kube.secrets[NAMES.rollouts]
        self.assertIn("the chart creates it", self.refused(503, self.start))
        self.kube.secrets[NAMES.rollouts] = self.kube.object("Secret", NAMES.rollouts, {})
        self.kube.conflicts = 1
        self.refused(409, self.start)
        self.assertEqual(self.kube.rollouts(), {})

    def test_cancel_until_installing(self):
        accepted = AgentAnswer(rollouts.ACCEPTED, "", "2026-12-31T10:00:00Z")
        for state, answer in ((None, None), (rollouts.ARMED, None), (rollouts.ARMED, accepted),
                              (rollouts.INVALID, None)):
            with self.subTest(state=state, answer=answer):
                self.set_rollout(ONE, OLD_ROLLOUT_TOKEN, state, answer)
                self.control.cancel_rollout(ONE, "owner")
                self.assertEqual(self.kube.rollouts(), {})
                self.assertEqual(self.logs[-1]["event"], "rollout-cancelled")

    def test_never_cancelled_after_installing(self):
        for state in (rollouts.INSTALLING, rollouts.DONE, rollouts.FAILED, rollouts.SUPERSEDED):
            with self.subTest(state=state):
                self.set_rollout(ONE, OLD_ROLLOUT_TOKEN, state)
                self.assertIn("can't be cancelled", self.refused(409, self.control.cancel_rollout, ONE, "owner"))
                self.assertIn(ONE, self.kube.rollouts())
        self.refused(409, self.control.cancel_rollout, TWO, "owner")

    def test_the_log_holds_no_token(self):
        self.start()
        self.control.cancel_rollout(ONE, "owner")
        text = json.dumps(self.logs)
        for value in self.secret_values():
            self.assertNotIn(value, text)
        self.assertNotIn(DEVICE_SECRET, self.kube.reads)


class KeysTest(unittest.TestCase, Fixture):
    def setUp(self):
        self.setup()

    def decisions(self):
        return self.kube.configmaps[NAMES.approvals]["data"]

    def test_approve_and_reject_pending_keys(self):
        self.control.approve(fingerprint("pending"), "owner")
        self.assertEqual(self.decisions()[fingerprint("pending")], "approved")
        self.assertEqual(self.logs[-1], {"event": "key", "fingerprint": fingerprint("pending"),
                                         "decision": "approved", "user": "owner", "macs": ["dc:a6:32:00:00:07"]})
        self.kube.data("ConfigMap", NAMES.agents)[fingerprint("other")] = agent("other", [IMAGER], "x")
        self.control.reject(fingerprint("other"), "owner")
        self.assertEqual(self.decisions()[fingerprint("other")], "rejected")
        # The other decisions stay.
        self.assertEqual(self.decisions()[fingerprint("two")], "approved")

    def test_forget_an_approved_key(self):
        self.control.forget(fingerprint("one"), "owner")
        self.assertEqual(self.decisions()[fingerprint("one")], "rejected")
        self.assertNotIn(fingerprint("one"), [key.fingerprint for key in self.control.snapshot().device(ONE).keys])

    def test_only_keys_in_the_right_state(self):
        with self.assertRaises(Refused) as refusal:
            self.control.approve(fingerprint("one"), "owner")
        self.assertEqual(refusal.exception.status, 409)
        for action in (self.control.approve, self.control.reject, self.control.forget):
            for key in (fingerprint("rejected"), fingerprint("unknown"), "not-a-fingerprint", None):
                with self.subTest(action=action.__name__, key=key), self.assertRaises(Refused):
                    action(key, "owner")
        with self.assertRaises(Refused):
            self.control.forget(fingerprint("pending"), "owner")
        self.assertEqual(self.kube.writes, [])

    def test_a_conflict_is_tried_again(self):
        self.kube.conflicts = 2
        self.control.approve(fingerprint("pending"), "owner")
        self.assertEqual(self.decisions()[fingerprint("pending")], "approved")
        self.kube.conflicts = 3
        with self.assertRaises(Refused):
            self.control.reject(fingerprint("pending"), "owner")

    def test_without_the_approvals(self):
        del self.kube.configmaps[NAMES.approvals]
        with self.assertRaises(Refused) as refusal:
            self.control.approve(fingerprint("pending"), "owner")
        self.assertEqual(refusal.exception.status, 503)


class ReleaseListTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.github = FakeGitHub()
        self.list = ReleaseList(self.github, ttl=300, clock=lambda: self.now)

    def test_published_v_tags_newest_first(self):
        self.github.releases += [github_release("v1.0.0", "", 9), github_release("v2.0.0", "2027-01-01T00:00:00Z", 8,
                                                                                 draft=True),
                                 github_release("test", "2026-12-25T00:00:00Z", 7)]
        tags = self.list.get()
        self.assertEqual(list(tags), ["v0.3.1", "v0.3.0"])
        self.assertEqual(tags["v0.3.0"], frozenset({"pi-forge-ao.img.xz", "SHA256SUMS"}))

    def test_kept_for_the_ttl(self):
        self.list.get()
        self.list.get()
        self.assertEqual(self.github.requests, 1)
        self.now = 300
        self.list.get()
        self.assertEqual(self.github.requests, 2)

    def test_github_unreachable(self):
        self.github.failing = True
        self.assertIsNone(self.list.get())
        self.github.failing = False
        self.now = 61
        self.assertIn("v0.3.1", self.list.get())
        # A failure later keeps the list read before.
        self.github.failing = True
        self.now = 400
        self.assertIn("v0.3.1", self.list.get())


class SlowReleaseListTest(unittest.TestCase):
    """A slow GitHub holds up one request only: the one that refreshes."""

    def setUp(self):
        self.now = 0.0
        self.github = FakeGitHub()
        self.list = ReleaseList(self.github, ttl=300, clock=lambda: self.now)
        self.entered, self.release = threading.Event(), threading.Event()
        answer = self.github.api_json

        def slow(path, missing=(404,)):
            self.entered.set()
            self.assertTrue(self.release.wait(10))
            return answer(path, missing)

        self.github.api_json = slow

    def refresh_in_background(self):
        results = []
        thread = threading.Thread(target=lambda: results.append(self.list.get()))
        thread.start()
        self.assertTrue(self.entered.wait(10))
        return thread, results

    def test_others_get_the_list_read_before(self):
        self.release.set()
        before = self.list.get()
        self.release.clear()
        self.entered.clear()
        self.now = 300
        thread, results = self.refresh_in_background()
        # The refresh waits for GitHub; this request doesn't, and gets the last list.
        self.assertIs(self.list.get(), before)
        self.release.set()
        thread.join(10)
        self.assertEqual(list(results[0]), ["v0.3.1", "v0.3.0"])
        self.assertEqual(self.github.requests, 2)

    def test_before_the_first_read_others_get_none(self):
        thread, results = self.refresh_in_background()
        self.assertIsNone(self.list.get())
        self.release.set()
        thread.join(10)
        self.assertIn("v0.3.1", results[0])
        self.assertIn("v0.3.1", self.list.get())
        self.assertEqual(self.github.requests, 1)


class OnceLogTest(unittest.TestCase):
    def test_repeats_are_left_out(self):
        lines = []
        log = OnceLog(lambda event, **fields: lines.append((event, fields)), limit=2)
        log("a", key=1)
        log("a", key=1)
        log("a", key=2)
        log("b")
        log("a", key=1)
        self.assertEqual([line[0] for line in lines], ["a", "a", "b", "a"])


class ConstantsTest(unittest.TestCase):
    def test_the_images_are_those_of_the_device_settings(self):
        self.assertEqual(set(control_state.IMAGES), set(netinstall_devices.IMAGES))
        self.assertLessEqual(set(control_state.AO_IMAGES), set(control_state.IMAGES))
        self.assertEqual(control_state.AO_IMAGES, tuple(image for image in control_state.IMAGES if "-ao" in image))


if __name__ == "__main__":
    unittest.main()

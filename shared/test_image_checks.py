"""shared/image-checks.sh: the checks both verify-image.sh scripts share.

Opening an image needs root and a loop device, so the image workflow covers
that. These tests run the checks themselves on directories that stand for a
mounted root file system.
"""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

import pins
from workflow_steps import OSES, action, step_files, step_script

HERE = Path(__file__).resolve().parent
LIBRARY = HERE / "image-checks.sh"
VERIFY_SCRIPTS = sorted(HERE.parent.glob("os/*/verify-image.sh"))
GIB = 1024**3


def run(snippet, *args):
    """Run a bash snippet with the library sourced, as the scripts source it."""
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", f'. "$0"\n{snippet}', str(LIBRARY), *map(str, args)],
        capture_output=True, text=True,
    )


class ImageChecksTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "root"
        self.root.mkdir()

    def write(self, path, content="x", mode=0o644):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        target.chmod(mode)
        return target

    def assert_ok(self, result, message):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(message, result.stdout)

    def assert_fails(self, result, message):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(result.stderr.startswith("FAIL: "), result.stderr)
        self.assertIn(message, result.stderr)


class ImageSizeTest(ImageChecksTest):
    def image(self, size):
        path = self.root / "image.img.xz"
        path.touch()
        os.truncate(path, size)  # sparse: no data is written
        return path

    def check(self, size):
        return run('check_image_size "$1"', self.image(size))

    def test_an_image_below_2_gib_passes(self):
        self.assert_ok(self.check(1), "ok: the compressed image is smaller than 2 GiB (1 bytes)")
        self.assert_ok(self.check(2 * GIB - 1), "smaller than 2 GiB (2147483647 bytes)")

    def test_an_image_of_2_gib_or_more_fails(self):
        self.assert_fails(self.check(2 * GIB), f"{self.root}/image.img.xz is 2147483648 bytes")
        self.assert_fails(self.check(3 * GIB), "an image must be smaller than 2 GiB")

    def test_an_empty_or_missing_image_fails(self):
        self.assert_fails(self.check(0), f"{self.root}/image.img.xz is missing or empty")
        self.assert_fails(run('check_image_size "$1"', self.root / "none.img.xz"), "is missing or empty")

    def test_a_link_is_measured_by_the_image_it_points_at(self):
        self.image(2 * GIB)
        (self.root / "link.img.xz").symlink_to("image.img.xz")
        self.assert_fails(run('check_image_size "$1"', self.root / "link.img.xz"), "is 2147483648 bytes")


class DeviceIdentityTest(ImageChecksTest):
    def check(self):
        return run('check_no_device_identity "$1"', self.root)

    def test_a_root_without_credentials_passes(self):
        self.write("etc/ssh/sshd_config")
        self.write("etc/ssh/ssh_host_keys_are_made_at_first_boot.txt")
        self.write("etc/NetworkManager/system-connections/.keep")
        self.assert_ok(self.check(), "ok: no SSH host keys, authorized keys, network connections or machine ID")

    def test_a_credential_anywhere_in_the_root_fails(self):
        for path in (
            "etc/ssh/ssh_host_ed25519_key",
            "etc/ssh/ssh_host_rsa_key.pub",
            "var/lib/cloud/ssh_host_ecdsa_key",
            "home/pi/.ssh/authorized_keys",
            "root/.ssh/authorized_keys",
            "etc/NetworkManager/system-connections/home.nmconnection",
            "nix/store/abc-wifi/home.nmconnection",
        ):
            with self.subTest(path=path):
                credential = self.write(path)
                self.assert_fails(self.check(), f"credential or connection file in the image: /{path}")
                credential.unlink()

    def test_a_machine_id_that_first_boot_replaces_passes(self):
        for content in ("", "\n", "uninitialized\n"):
            with self.subTest(content=content):
                self.write("etc/machine-id", content)
                self.assert_ok(self.check(), "ok: no SSH host keys")

    def test_a_machine_id_fails(self):
        self.write("etc/machine-id", "0123456789abcdef0123456789abcdef\n")
        self.assert_fails(self.check(), "the image has a machine ID")


class ComponentsTest(ImageChecksTest):
    STUBS = "\n".join(
        f'{name}() {{ echo "{name}"; }}' for name in ("check_ao", "check_no_ao", "check_emeet", "check_no_emeet")
    )

    def called(self, variant, stubs=STUBS):
        return run(f'{stubs}\ncheck_components "$1"', variant)

    def test_each_variant_has_its_component_and_no_other(self):
        for variant, checks in {
            "ao": ["check_ao", "check_no_emeet"],
            "emeet": ["check_no_ao", "check_emeet"],
            "base": ["check_no_ao", "check_no_emeet"],
        }.items():
            with self.subTest(variant=variant):
                result = self.called(variant)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.split(), checks)

    def test_a_failing_check_fails_the_script(self):
        result = self.called("ao", self.STUBS + '\ncheck_no_emeet() { fail "emeet-pixyd in the ao image"; }')
        self.assert_fails(result, "emeet-pixyd in the ao image")

    def test_a_script_without_a_check_fails(self):
        result = self.called("emeet", "check_no_ao() { :; }")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("check_emeet", result.stderr)


class RequireAbsentTest(ImageChecksTest):
    def check(self, *patterns):
        return run('require_absent "AO file in the emeet image" "$@"; echo absent', self.root, *patterns)

    def test_passes_when_nothing_matches(self):
        self.write("opt/other/file")
        (self.root / "nix/store").mkdir(parents=True)
        self.assert_ok(self.check("opt/ao-host", "nix/store/*-pi-forge-ao-host", "var/lib/ao"), "absent")

    def test_fails_for_a_file_a_directory_and_a_dangling_link(self):
        self.write("etc/systemd/system/ao.service")
        self.assert_fails(self.check("opt/ao-host", "etc/systemd/system/ao.service"), "AO file in the emeet image: /etc/systemd/system/ao.service")
        (self.root / "opt/ao-host").mkdir(parents=True)
        self.assert_fails(self.check("opt/ao-host"), "AO file in the emeet image: /opt/ao-host")
        wants = self.root / "etc/systemd/system/multi-user.target.wants"
        wants.mkdir()
        (wants / "ao.service").symlink_to("/etc/systemd/system/missing.service")
        self.assert_fails(self.check("etc/systemd/system/multi-user.target.wants/ao.service"), "multi-user.target.wants/ao.service")

    def test_fails_for_a_match_of_a_pattern(self):
        (self.root / "nix/store/0abc-pi-forge-ao-host").mkdir(parents=True)
        (self.root / "nix/store/1def-unit-ao.service").mkdir()
        self.assert_fails(self.check("nix/store/*-pi-forge-ao-host"), "AO file in the emeet image: /nix/store/0abc-pi-forge-ao-host")
        self.assert_fails(self.check("opt/ao-host", "nix/store/*-unit-ao.service"), "/nix/store/1def-unit-ao.service")
        self.assert_ok(self.check("nix/store/*-emeet-pixyd-*"), "absent")


class AoBundleTest(ImageChecksTest):
    PROGRAMS = ("daemon/ao", "acp-runtime/node/bin/node", "tmux/bin/tmux")

    def setUp(self):
        super().setUp()
        self.pinned = pins.get(pins.load(), "ao.revision")
        for program in self.PROGRAMS:
            self.write(f"opt/ao-host/resources/{program}", mode=0o755)
        self.revision = self.write("opt/ao-host/REVISION", self.pinned + "\n")

    def check(self):
        return run('check_ao_bundle "$1"', self.root / "opt/ao-host")

    def test_the_bundle_of_the_pinned_commit_passes(self):
        self.assert_ok(self.check(), f"ok: AO bundle present, REVISION is the pinned commit {self.pinned}")

    def test_a_missing_or_non_executable_program_fails(self):
        for program in self.PROGRAMS:
            path = self.root / "opt/ao-host/resources" / program
            for change in (lambda: path.chmod(0o644), path.unlink):
                with self.subTest(program=program, change=change):
                    change()
                    self.assert_fails(self.check(), f"the AO bundle lacks an executable resources/{program}")
            self.write(f"opt/ao-host/resources/{program}", mode=0o755)

    def test_a_bundle_of_another_commit_fails(self):
        self.revision.write_text("0" * 40 + "\n")
        self.assert_fails(self.check(), f"the AO bundle is from {'0' * 40}, but shared/pins.json pins {self.pinned}")

    def test_a_bundle_without_a_revision_fails(self):
        self.revision.write_text("")
        self.assert_fails(self.check(), "the AO bundle has no REVISION")
        self.revision.unlink()
        self.assert_fails(self.check(), "the AO bundle has no REVISION")


class EmeetPixydVersionTest(ImageChecksTest):
    def setUp(self):
        super().setUp()
        self.label = pins.get(pins.load(), "emeet-pixyd.version")

    def check(self, reported):
        return run('check_emeet_pixyd_version "$1"', reported)

    def test_the_pinned_label_passes(self):
        self.assert_ok(self.check(f"emeet-pixyd {self.label}"), f"ok: emeet-pixyd reports the pinned version: emeet-pixyd {self.label}")

    def test_another_label_fails(self):
        for reported in ("emeet-pixyd v0.0.1", self.label, f"emeet-pixyd {self.label}-dirty", "", "emeet-pixyd " + "c" * 40):
            with self.subTest(reported=reported):
                self.assert_fails(self.check(reported), f"expected emeet-pixyd {self.label}, got: {reported}")

    def test_both_scripts_check_the_version_they_started(self):
        for script in VERIFY_SCRIPTS:
            with self.subTest(script=script.parent.name):
                text = script.read_text(encoding="utf-8")
                self.assertEqual(text.count('check_emeet_pixyd_version "$reported"\n'), 1)
                self.assertIn('--version)" || fail "emeet-pixyd does not start"\n', text)
                self.assertNotIn("pin emeet-pixyd.version", text)


class AgentTest(ImageChecksTest):
    """check_agent: pi-forge-agent of netinstall/agent, off, with no state."""

    STATIC = "ELF 64-bit LSB executable, ARM aarch64, version 1 (SYSV), statically linked, stripped"
    OFF = ("pi-forge-agent {version}\n"
           "Configuration: none; the agent is off. Enable it with: sudo pi-forge-agent enroll http://<server>:8067\n")
    PROGRAM = "/nix/store/0000-pi-forge-agent-0.1.0/bin/pi-forge-agent"

    def setUp(self):
        super().setUp()
        main = (HERE.parent / "netinstall/agent/main.go").read_text(encoding="utf-8")
        (self.version,) = re.findall(r'^const version = "(.+)"$', main, re.MULTILINE)
        self.agent(f"pi-forge-agent {self.version}", self.OFF.format(version=self.version))

    def agent(self, version, status, code=0):
        """A program in the image that prints version and status as the agent does."""
        self.write(self.PROGRAM.lstrip("/"), (
            "#!/bin/sh\n"
            f"case $1 in version) printf '%s\\n' '{version}' ;; status) printf '%s' '{status}'; exit {code} ;; esac\n"
        ), mode=0o755)

    def check(self, description=STATIC):
        # Without root: chroot runs the program from the root, and `file`
        # describes it as the description says.
        stubs = 'chroot() { local root=$1; shift; "$root$1" "${@:2}"; }\nfile() { echo "$DESCRIPTION"; }\n'
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", f'. "$0"\n{stubs}check_agent "$1" "$2"', str(LIBRARY),
             str(self.root), self.PROGRAM],
            capture_output=True, text=True, env={**os.environ, "DESCRIPTION": description},
        )

    def test_the_static_arm64_agent_that_is_off_passes(self):
        self.assert_ok(
            self.check(),
            f"ok: {self.PROGRAM} is a static ARM64 program, reports pi-forge-agent {self.version}, is off "
            "and has no state in the image",
        )
        # A static PIE, as some Go toolchains link it, is static too.
        self.assert_ok(self.check(self.STATIC.replace("statically linked", "static-pie linked")), "ok: ")

    def test_a_missing_or_non_executable_agent_fails(self):
        (self.root / self.PROGRAM.lstrip("/")).chmod(0o644)
        self.assert_fails(self.check(), f"pi-forge-agent is missing or not executable: {self.PROGRAM}")
        (self.root / self.PROGRAM.lstrip("/")).unlink()
        self.assert_fails(self.check(), f"pi-forge-agent is missing or not executable: {self.PROGRAM}")

    def test_an_agent_that_is_not_static_or_not_arm64_fails(self):
        for description in (
            self.STATIC.replace("statically linked", "dynamically linked, interpreter /lib/ld-linux-aarch64.so.1"),
            self.STATIC.replace("ARM aarch64", "x86-64"),
            "POSIX shell script, ASCII text executable",
        ):
            with self.subTest(description=description):
                self.assert_fails(self.check(description), f"pi-forge-agent is not a static ARM64 program: {description}")

    def test_an_agent_of_another_version_or_that_does_not_start_fails(self):
        self.agent("pi-forge-agent 0.0.1", self.OFF.format(version="0.0.1"))
        self.assert_fails(self.check(), f"expected pi-forge-agent {self.version}, got: pi-forge-agent 0.0.1")
        self.write(self.PROGRAM.lstrip("/"), "#!/bin/sh\nexit 1\n", mode=0o755)
        self.assert_fails(self.check(), "pi-forge-agent does not start in the image")

    def test_an_agent_that_is_not_off_fails(self):
        configured = f"pi-forge-agent {self.version}\nServer: 192.168.1.2:8067\nMACs: [b8:27:eb:00:00:01]\n"
        self.agent(f"pi-forge-agent {self.version}", configured)
        self.assert_fails(self.check(), "pi-forge-agent is not off: ")
        self.agent(f"pi-forge-agent {self.version}", "pi-forge-agent status: run it as root\n", code=1)
        self.assert_fails(self.check(), "pi-forge-agent status fails in the image")

    def test_agent_state_in_the_image_fails(self):
        for name in ("key.pem", "agent.json", "enrollment.json"):
            with self.subTest(name=name):
                self.write(f"var/lib/pi-forge-agent/{name}", "{}", mode=0o600)
                self.assert_fails(self.check(), "agent state in the image: /var/lib/pi-forge-agent")
                (self.root / "var/lib/pi-forge-agent" / name).unlink()
        # The directory alone is state too: systemd makes it at the first start.
        self.assert_fails(self.check(), "agent state in the image: /var/lib/pi-forge-agent")


class VerifyScriptsTest(unittest.TestCase):
    """Both verify-image.sh scripts run every shared check."""

    def test_there_is_a_script_for_each_operating_system(self):
        self.assertEqual([p.parent.name for p in VERIFY_SCRIPTS], ["nixos", "raspios"])

    def test_each_script_sources_the_library_and_runs_its_checks(self):
        for script in VERIFY_SCRIPTS:
            lines = script.read_text(encoding="utf-8").splitlines()
            with self.subTest(script=script.parent.name):
                self.assertIn('. "$script_dir/../../shared/image-checks.sh"', lines)
                for call in (
                    'check_image_size "$image"',
                    'open_image "$image"',
                    'check_no_device_identity "$root"',
                    'check_components "$variant"',
                ):
                    self.assertEqual(lines.count(call), 1, call)
                for function in ("check_ao", "check_no_ao", "check_emeet", "check_no_emeet"):
                    self.assertEqual(lines.count(f"{function}() {{"), 1, function)
                self.assertEqual(sum(line.strip().startswith("check_ao_bundle ") for line in lines), 1)
                calls = [line for line in lines if line.startswith("check_image_identity ")]
                self.assertEqual(len(calls), 1)
                self.assertTrue(calls[0].endswith(' "$name" "$release" "$commit"'), calls[0])
                # The agent, and its units: the service not enabled, the path unit enabled.
                self.assertEqual(sum(line.startswith('check_agent "$root" ') for line in lines), 1)
                text = "\n".join(lines)
                self.assertIn('fail "pi-forge-agent.path is not enabled"', text)
                self.assertIn("pi-forge-agent.service is enabled", text)

    def test_the_workflow_verifies_every_image_with_its_script(self):
        self.assertEqual([script.parent.name for script in VERIFY_SCRIPTS], sorted(OSES))
        for os_name in OSES:
            with self.subTest(os=os_name):
                self.assertEqual(
                    step_script(action(os_name, "verify"), "Verify the image"),
                    f'sudo bash os/{os_name}/verify-image.sh "$IMAGE" "$VARIANT" "$NAME" "$RELEASE" "$COMMIT"\n',
                )
        # The scripts check the size; no workflow has a size check of its own.
        for path in step_files():
            with self.subTest(file=path.name):
                self.assertNotIn("2147483648", path.read_text(encoding="utf-8"))

    def test_each_script_rejects_a_wrong_call_before_it_needs_root(self):
        for script in VERIFY_SCRIPTS:
            identity = ["pi-forge-ao", "nightly", "0" * 40]
            for args in ([], ["image.img.xz"], ["image.img.xz", "ao"], ["image.img.xz", "desktop", *identity],
                         ["image.img.xz", "ao", "extra"], ["image.img.xz", "ao", *identity, "extra"]):
                with self.subTest(script=script.parent.name, args=args):
                    result = subprocess.run(["bash", str(script), *args], capture_output=True, text=True)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("Usage:", result.stderr)

    def test_each_script_checks_the_size_before_it_opens_the_image(self):
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "image.img.xz"
            image.touch()
            os.truncate(image, 2 * GIB)
            for script in VERIFY_SCRIPTS:
                with self.subTest(script=script.parent.name):
                    result = subprocess.run(["bash", str(script), str(image), "ao", "pi-forge-ao", "nightly", "0" * 40],
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("FAIL: ", result.stderr)
                    self.assertIn("an image must be smaller than 2 GiB", result.stderr)


if __name__ == "__main__":
    unittest.main()

"""The systemd units of the Raspberry Pi OS images, rendered from shared/services.json.

tests/expected/ holds ao.service and emeet-pixyd.service as they were before
they were rendered (up to pi-forge#46), and the agent's pi-forge-agent.service
and pi-forge-agent.path. The rendered units must equal them byte for byte: a
change to shared/services.json or to a template that changes a unit must change
the expected unit too.
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

RASPIOS = Path(__file__).resolve().parent.parent
ROOT = RASPIOS.parent.parent
EXPECTED = Path(__file__).resolve().parent / "expected"
SCRIPT = RASPIOS / "render-unit.py"
SERVICES = json.loads((ROOT / "shared/services.json").read_text(encoding="utf-8"))
# An image identity as build-os.yml writes it (shared/image_identity.py).
IDENTITY = ('{"built": "2026-12-31T02:41:07Z", "commit": "' + "0" * 40 + '", "name": "pi-forge-ao", '
            '"release": "nightly"}\n')

spec = importlib.util.spec_from_file_location("render_unit", SCRIPT)
render_unit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(render_unit)

# The step of the build action that renders the units.
sys.path.insert(0, str(ROOT / "shared"))
from workflow_steps import action, step_script  # noqa: E402


# What render-unit.py renders: each service's .service, and the agent's path unit.
UNITS = ["ao", "emeet-pixyd", "pi-forge-agent", "pi-forge-agent.path"]


def unit_file(unit):
    """The name of the unit file that render-unit.py UNIT writes."""
    return unit if unit.endswith(".path") else f"{unit}.service"


def expected(unit):
    return (EXPECTED / unit_file(unit)).read_text(encoding="utf-8")


class RenderedUnitsTest(unittest.TestCase):
    def test_every_service_has_a_template_and_an_expected_unit(self):
        self.assertEqual(sorted(SERVICES), ["ao", "emeet-pixyd", "pi-forge-agent"])
        self.assertEqual(
            sorted(p.name for p in RASPIOS.glob("*.service.in")),
            ["ao.service.in", "emeet-pixyd.service.in", "pi-forge-agent.service.in"],
        )
        self.assertEqual(sorted(p.name for p in RASPIOS.glob("*.path.in")), ["pi-forge-agent.path.in"])
        self.assertEqual(sorted(p.name for p in EXPECTED.iterdir()), sorted(unit_file(u) for u in UNITS))
        # Only the templates are units of the image; nothing is left to copy.
        self.assertEqual(list(RASPIOS.glob("*.service")) + list(RASPIOS.glob("*.path")), [])

    def test_the_rendered_units_equal_the_expected_units(self):
        for unit in UNITS:
            with self.subTest(unit=unit):
                self.assertEqual(render_unit.render_service(unit), expected(unit))

    def test_the_script_writes_the_unit(self):
        with tempfile.TemporaryDirectory() as temp:
            for unit in UNITS:
                with self.subTest(unit=unit):
                    output = Path(temp) / unit_file(unit)
                    result = subprocess.run(
                        [sys.executable, str(SCRIPT), unit, str(output)], capture_output=True, text=True
                    )
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
                    self.assertEqual(output.read_bytes(), (EXPECTED / unit_file(unit)).read_bytes())

    def test_the_script_fails_for_an_unknown_unit_or_a_wrong_call(self):
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "unit.service"
            for args, status, message in (
                (["nginx", str(output)], 1, "no service 'nginx'; the services are: ao, emeet-pixyd, pi-forge-agent"),
                (["nginx.path", str(output)], 1, "no service 'nginx'"),
                (["ao.path", str(output)], 1, "the service 'ao' has no path unit"),
                (["ao"], 2, "usage: render-unit.py UNIT OUTPUT"),
                ([], 2, "usage: render-unit.py UNIT OUTPUT"),
            ):
                with self.subTest(args=args):
                    result = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)
                    self.assertEqual(result.returncode, status)
                    self.assertIn(message, result.stderr)
                    self.assertFalse(output.exists())

    def test_every_setting_of_the_units_comes_from_the_shared_settings(self):
        # What the templates take from shared/services.json: everything that
        # the NixOS modules set too. `groups` is not part of a unit.
        def used(*templates):
            return {
                name
                for template in templates
                for name in render_unit.PLACEHOLDER.findall((RASPIOS / template).read_text())
            }

        self.assertEqual(used("ao.service.in"), set(SERVICES["ao"]))
        self.assertEqual(used("emeet-pixyd.service.in"), set(SERVICES["emeet-pixyd"]) - {"groups"})
        self.assertEqual(used("pi-forge-agent.service.in", "pi-forge-agent.path.in"), set(SERVICES["pi-forge-agent"]))

    def test_the_agent_starts_only_once_it_is_configured(self):
        # Disabled until configured: the service has no [Install] of its own,
        # so nothing starts it but the path unit, and that one waits for
        # agent.json or enrollment.json in the agent's state directory.
        service, path = expected("pi-forge-agent"), expected("pi-forge-agent.path")
        self.assertEqual([line for line in service.splitlines() if line.startswith("[")], ["[Unit]", "[Service]"])
        self.assertNotIn("WantedBy=", service)
        self.assertIn("ExecStart=/usr/bin/pi-forge-agent run\n", service)
        self.assertIn("StateDirectoryMode=0700\n", service)
        self.assertIn("UMask=0077\n", service)
        # It never blocks boot: nothing waits for it, and it waits for no online target.
        self.assertNotIn("network-online", service)
        self.assertNotIn("Before=", service)
        self.assertIn("Type=simple\n", service)
        self.assertEqual(
            [line for line in path.splitlines() if line.startswith(("PathExists=", "Unit=", "WantedBy="))],
            [
                "PathExists=/var/lib/pi-forge-agent/agent.json",
                "PathExists=/var/lib/pi-forge-agent/enrollment.json",
                "Unit=pi-forge-agent.service",
                "WantedBy=paths.target",
            ],
        )


class RenderTest(unittest.TestCase):
    def test_writes_each_kind_of_setting_as_systemd_reads_it(self):
        settings = {
            "user": "ao",
            "port": 3001,
            "enabled": True,
            "update_check": False,
            "after": ["a.target", "b.service"],
            "path": ["/opt/x/bin", "/usr/bin"],
        }
        template = "User=@user@\nPort=@port@ @enabled@ @update_check@\nAfter=@after@\nPATH=@path@:/bin\n%t user@host\n"
        self.assertEqual(
            render_unit.render(template, settings),
            "User=ao\nPort=3001 on off\nAfter=a.target b.service\nPATH=/opt/x/bin:/usr/bin:/bin\n%t user@host\n",
        )

    def test_fails_for_a_setting_the_service_does_not_have(self):
        with self.assertRaisesRegex(render_unit.RenderError, "@group@, which is not a setting"):
            render_unit.render("Group=@group@\n", {"user": "ao"})

    def test_fails_for_a_setting_it_cannot_write(self):
        for value in (None, 1.5, [], ["a", 1], {"a": "b"}):
            with self.subTest(value=value), self.assertRaisesRegex(render_unit.RenderError, "cannot write"):
                render_unit.render("X=@x@\n", {"x": value})


class StagesTest(unittest.TestCase):
    """What the stages do with the accounts that the units name."""

    def test_the_stage_scripts_create_the_accounts_of_the_shared_settings(self):
        ao, emeet = SERVICES["ao"], SERVICES["emeet-pixyd"]
        # useradd --user-group names the group after the account.
        self.assertEqual(ao["group"], ao["user"])
        self.assertIn(
            f"useradd --system --user-group --home-dir {ao['home']} --create-home"
            f" --shell /usr/sbin/nologin {ao['user']}\n",
            (RASPIOS / "stage-ao/00-ao/02-run-chroot.sh").read_text(),
        )
        self.assertIn(
            f"useradd --system --user-group --groups {','.join(emeet['groups'])} --home-dir /var/lib/pixy"
            f" --create-home --shell /usr/sbin/nologin {emeet['user']}\n",
            (RASPIOS / "stage-emeet/00-emeet/02-run-chroot.sh").read_text(),
        )
        self.assertIn(
            f'"${{ROOTFS_DIR}}/var/lib/systemd/linger/{emeet["user"]}"\n',
            (RASPIOS / "stage-emeet/00-emeet/01-run.sh").read_text(),
        )

    def prepare_stage(self, workspace, variant):
        """Run the step of the build action that prepares the stage of a variant."""
        for directory in ("os", "shared"):
            (workspace / directory).symlink_to(ROOT / directory)
        (workspace / "pi-gen/stage2").mkdir(parents=True)
        (workspace / "pi-gen/stage2/EXPORT_IMAGE").touch()
        bundle = workspace / "ao-artifact/ao/frontend/dist-host"
        bundle.mkdir(parents=True)
        (bundle / "ao-host-linux-arm64.tar.gz").write_bytes(b"bundle")
        (workspace / "ao-artifact/ao-revision").write_text("0" * 40 + "\n")
        # The artifact of emeet-pixyd.yml: the binary, its licence and the API
        # description, which the image does not get.
        emeet = workspace / "emeet-pixyd-artifact"
        emeet.mkdir()
        for name in ("emeet-pixyd", "LICENSE", "openapi.json"):
            (emeet / name).write_text(name)
        # The identity that build-os.yml writes for the image.
        (workspace / "image.json").write_text(IDENTITY)
        # The agent that the step before builds.
        (workspace / "pi-forge-agent").write_bytes(b"agent")
        return subprocess.run(
            ["bash", "-c", step_script(action("raspios", "build"), "Prepare the image stage")],
            cwd=workspace,
            env={**os.environ, "VARIANT": variant, "AO_ARTIFACT": "ao-artifact", "EMEET_PIXYD": "emeet-pixyd-artifact",
                 "IDENTITY": "image.json", "AGENT": "pi-forge-agent"},
            capture_output=True, text=True,
        )

    def test_the_build_renders_the_unit_into_the_stage_of_its_variant(self):
        files = {
            "ao": ["ao-host-linux-arm64.tar.gz", "ao-revision", "ao.service"],
            "emeet": ["70-emeet-pixy.rules", "LICENSE", "emeet-pixyd", "emeet-pixyd.service"],
        }
        units = {"ao": "ao", "emeet": "emeet-pixyd"}
        for variant, other in (("ao", "emeet"), ("emeet", "ao")):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as temp:
                workspace = Path(temp)
                result = self.prepare_stage(workspace, variant)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

                stages = workspace / "pi-gen"
                stage = stages / f"stage-{variant}"
                self.assertEqual(sorted(p.name for p in (stage / f"00-{variant}/files").iterdir()), files[variant])
                unit = units[variant]
                self.assertEqual((stage / f"00-{variant}/files/{unit}.service").read_text(), expected(unit))
                # Lite (stage0 to stage2) and this stage only: the image of
                # one variant holds nothing of the other.
                self.assertFalse((stages / f"stage-{other}").exists())
                self.assertEqual(
                    (stages / "config").read_text(),
                    (RASPIOS / "config").read_text() + f"STAGE_LIST='stage0 stage1 stage2 stage-{variant}'\n",
                )
                # Stage2 (Lite) is built but not exported.
                self.assertFalse((stages / "stage2/EXPORT_IMAGE").exists())
                self.assertEqual((stage / "EXPORT_IMAGE").read_text(), f'IMG_SUFFIX="-{variant}"\n')
                for script in ("prerun.sh", f"00-{variant}/01-run.sh", "01-pi-forge/01-run.sh"):
                    self.assertTrue(os.access(stage / script, os.X_OK), script)
                # What every variant gets, after its own sub-stage: the image
                # identity, as build-os.yml wrote it, and the agent with its units.
                common = stage / "01-pi-forge"
                self.assertEqual(sorted(p.name for p in stage.iterdir() if p.is_dir()), [f"00-{variant}", "01-pi-forge"])
                self.assertEqual(sorted(p.name for p in common.iterdir()), ["00-packages-nr", "00-patches", "01-run.sh", "02-run-chroot.sh", "files"])
                self.assertEqual(
                    sorted(p.name for p in (common / "files").iterdir()),
                    ["image.json", "pi-forge-agent", "pi-forge-agent.path", "pi-forge-agent.service"],
                )
                self.assertEqual((common / "files/image.json").read_text(), IDENTITY)
                self.assertEqual((common / "files/pi-forge-agent").read_bytes(), b"agent")
                for unit in ("pi-forge-agent", "pi-forge-agent.path"):
                    self.assertEqual((common / "files" / unit_file(unit)).read_text(), expected(unit))
                if variant == "emeet":
                    self.assertEqual(
                        (stage / "00-emeet/files/70-emeet-pixy.rules").read_bytes(),
                        (RASPIOS / "70-emeet-pixy.rules").read_bytes(),
                    )

    def test_the_common_stage_names_what_the_rpi_section_needs(self):
        # pi-forge#114: cc_raspberry_pi runs raspi-config and rpi-usb-gadget.
        # pi-gen drops the comments of a package list.
        text = (RASPIOS / "stage-common/00-packages-nr").read_text()
        packages = " ".join(line.split("#", 1)[0] for line in text.splitlines()).split()
        self.assertEqual(packages, ["cloud-init", "raspi-config", "rpi-usb-gadget"])

    def test_the_common_stage_raises_the_usb_gadget_timeout_of_cc_raspberry_pi(self):
        # pi-forge#114: beyond cloud-init#6823's 30 s, for the archive's
        # 25.2-1~bpo13+1+rpt20.
        # pi-gen applies the series with quilt, which strips one directory.
        patches = RASPIOS / "stage-common/00-patches"
        self.assertEqual((patches / "series").read_text(), "01-rpi-usb-gadget-timeout.diff\n")
        diff = (patches / "01-rpi-usb-gadget-timeout.diff").read_text()
        header, hunks = diff.split("\n--- ", 1)
        self.assertIn("canonical/cloud-init 1d48a14460", header)
        self.assertIn("cloud-init 25.2-1~bpo13+1+rpt20", header)
        module = "rootfs/usr/lib/python3/dist-packages/cloudinit/config/cc_raspberry_pi.py"
        lines = ("--- " + hunks).splitlines()
        self.assertEqual(lines[:2], [f"--- a/{module}", f"+++ b/{module}"])
        changed = [line for line in lines[2:] if line[:1] in "-+"]
        self.assertEqual(changed, ["-            timeout=15,", "+            timeout=120,"])
        self.assertEqual(sum(line.startswith("@@ ") for line in lines), 1)

    def test_the_common_stage_installs_the_agent_and_enables_only_its_path_unit(self):
        run = (RASPIOS / "stage-common/01-run.sh").read_text()
        self.assertIn('install -m 755 files/pi-forge-agent "${ROOTFS_DIR}/usr/bin/pi-forge-agent"\n', run)
        self.assertIn(
            'install -m 644 files/pi-forge-agent.service files/pi-forge-agent.path "${ROOTFS_DIR}/etc/systemd/system/"\n',
            run,
        )
        chroot = (RASPIOS / "stage-common/02-run-chroot.sh").read_text()
        self.assertEqual(
            [line for line in chroot.splitlines() if line and not line.startswith("#")],
            ["systemctl enable pi-forge-agent.path"],
        )
        # No state of the agent in the image: no key, no configuration.
        self.assertNotIn("/var/lib/pi-forge-agent", run + chroot)

    def test_the_build_makes_a_static_arm64_agent(self):
        build = step_script(action("raspios", "build"), "Build pi-forge-agent")
        self.assertIn("CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -trimpath -ldflags='-s -w -buildid='", build)

    def test_the_build_refuses_an_unknown_variant(self):
        with tempfile.TemporaryDirectory() as temp:
            result = self.prepare_stage(Path(temp), "desktop")
        self.assertNotEqual(result.returncode, 0)

    def test_every_stage_starts_from_lite(self):
        # The stage list ends stage2, stage-VARIANT, so pi-gen's
        # copy_previous copies Raspberry Pi OS Lite.
        self.assertNotIn("STAGE_LIST=", (RASPIOS / "config").read_text())
        for variant in ("ao", "emeet"):
            with self.subTest(variant=variant):
                self.assertIn("\tcopy_previous\n", (RASPIOS / f"stage-{variant}/prerun.sh").read_text())


if __name__ == "__main__":
    unittest.main()

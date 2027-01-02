"""os/raspios/cloud-init-check.py: whether an image's cloud-init applies Imager's rpi: section.

verify-image.sh runs the script in the image, with the image's cloud-init.
These tests run it with a stand-in for cloud-init: its configuration loader
reads JSON, and the module is there or not.
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

RASPIOS = Path(__file__).resolve().parent.parent
SCRIPT = RASPIOS / "cloud-init-check.py"

# The part of cloud-init the script uses, as cloud-init has it.
FAKE_CLOUDINIT = {
    "cloudinit/__init__.py": "",
    "cloudinit/util.py": """
        import json

        def read_conf_with_confd(cfgfile, *, instance_data_file=None):
            with open(cfgfile, encoding="utf-8") as stream:
                return json.load(stream)
    """,
    "cloudinit/config/__init__.py": "",
    "cloudinit/config/modules.py": """
        MOD_PREFIX = "cc_"

        def form_module_name(name):
            canon_name = name.replace("-", "_")
            if canon_name.lower().endswith(".py"):
                canon_name = canon_name[0 : (len(canon_name) - 3)]
            canon_name = canon_name.strip()
            if not canon_name:
                return None
            if not canon_name.startswith(MOD_PREFIX):
                canon_name = "%s%s" % (MOD_PREFIX, canon_name)
            return canon_name
    """,
}
MODULE = """
    meta = {"id": "cc_raspberry_pi", "distros": ["raspberry-pi-os"], "frequency": "once-per-instance",
            "activate_by_schema_keys": ["rpi"]}
"""

# What the cloud.cfg of Raspberry Pi OS holds, in part.
CONFIG = {
    "cloud_init_modules": ["seed_random", "bootcmd", "write_files", "growpart", "resizefs", "set_hostname",
                           "users_groups", "ssh"],
    "cloud_config_modules": ["wireguard", "locale", "set_passwords", "raspberry_pi", "timezone", "runcmd"],
    "cloud_final_modules": ["package_update_upgrade_install", "scripts_user", "final_message"],
    "system_info": {"distro": "raspberry-pi-os", "default_user": {"name": "pi"}},
}


class CloudInitCheckTest(unittest.TestCase):
    def check(self, config, module=True):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = dict(FAKE_CLOUDINIT)
            if module:
                files["cloudinit/config/cc_raspberry_pi.py"] = MODULE
            for name, content in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(textwrap.dedent(content), encoding="utf-8")
            cloud_cfg = root / "cloud.cfg"
            cloud_cfg.write_text(json.dumps(config), encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(SCRIPT), str(cloud_cfg)], capture_output=True, text=True,
                env={"PYTHONPATH": str(root), "PATH": "/usr/bin:/bin"},
            )

    def assert_fails(self, result, *messages):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        lines = result.stderr.splitlines()
        self.assertTrue(lines and all(line.startswith("FAIL: ") for line in lines), result.stderr)
        for message in messages:
            self.assertTrue(any(message in line for line in lines), f"{message!r} not in {result.stderr!r}")

    def test_raspberry_pi_os_passes(self):
        result = self.check(CONFIG)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout,
                         "ok: cloud-init runs cc_raspberry_pi in cloud_config_modules on distro raspberry-pi-os\n")

    def test_every_form_of_a_stage_entry_counts(self):
        for entry in ("cc_raspberry_pi", "raspberry-pi", "raspberry_pi.py", ["raspberry_pi", "once-per-instance"],
                      {"name": "raspberry_pi", "frequency": "always"}):
            with self.subTest(entry=entry):
                config = {**CONFIG, "cloud_config_modules": ["locale"], "cloud_final_modules": [entry]}
                result = self.check(config)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(" in cloud_final_modules ", result.stdout)

    def test_a_configuration_without_the_module_fails(self):
        config = {**CONFIG, "cloud_config_modules": ["locale", "raspberry_pi_extra", ["timezone"], {"frequency": "x"},
                                                     None, 7]}
        self.assert_fails(self.check(config),
                          "no module stage names cc_raspberry_pi (cloud_init_modules, cloud_config_modules, "
                          "cloud_final_modules)")
        self.assert_fails(self.check({k: v for k, v in CONFIG.items() if k != "cloud_config_modules"}),
                          "no module stage names cc_raspberry_pi")

    def test_a_cloud_init_without_the_module_fails(self):
        self.assert_fails(self.check(CONFIG, module=False), "cloud-init in the image has no cc_raspberry_pi")

    def test_another_distro_fails_unless_the_module_is_unverified(self):
        debian = {**CONFIG, "system_info": {"distro": "debian"}}
        self.assert_fails(self.check(debian),
                          "cc_raspberry_pi runs only on raspberry-pi-os, and the image's cloud-init distro is 'debian'")
        self.assert_fails(self.check({**CONFIG, "system_info": {}}), "the image's cloud-init distro is None")
        result = self.check({**debian, "unverified_modules": ["raspberry_pi"]})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_every_problem_is_reported(self):
        self.assert_fails(self.check({"system_info": {"distro": "debian"}}),
                          "no module stage names cc_raspberry_pi", "the image's cloud-init distro is 'debian'")


if __name__ == "__main__":
    unittest.main()

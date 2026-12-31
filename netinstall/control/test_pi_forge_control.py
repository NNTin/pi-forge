"""pi_forge_control: the settings of the environment, the health check, and
the image's Dockerfile."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from test_control_state import NAMES, ROOT  # sets the path

import pi_forge_control  # noqa: E402
from pi_forge_control import Settings  # noqa: E402
from control_web import App, Server  # noqa: E402

ENV = {
    "PI_FORGE_PUBLIC_HOST": "pi-forge.example.org",
    "PI_FORGE_GROUP": "pi-forge-admins",
    "PI_FORGE_DEVICES_VIEW": NAMES.devices_view,
    "PI_FORGE_INSTALL_RECORD": NAMES.install_record,
    "PI_FORGE_AGENTS": NAMES.agents,
    "PI_FORGE_APPROVALS": NAMES.approvals,
    "PI_FORGE_ROLLOUTS": NAMES.rollouts,
}


class SettingsTest(unittest.TestCase):
    def test_the_chart_s_settings(self):
        settings = Settings.from_env(ENV)
        self.assertEqual((settings.public_host, settings.group, settings.port), ("pi-forge.example.org",
                                                                                  "pi-forge-admins", 8080))
        self.assertEqual(settings.names, NAMES)
        self.assertEqual((settings.github_api, settings.repository), ("https://api.github.com", "NNTin/pi-forge"))

    def test_refuses_what_is_not_valid(self):
        for name, value in (("PI_FORGE_PUBLIC_HOST", ""), ("PI_FORGE_PUBLIC_HOST", "https://pi-forge.example.org"),
                            ("PI_FORGE_PUBLIC_HOST", "Pi-Forge.example.org"), ("PI_FORGE_PUBLIC_HOST", "a/b"),
                            ("PI_FORGE_GROUP", ""), ("PI_FORGE_GROUP", "a|b"), ("PI_FORGE_PORT", "0"),
                            ("PI_FORGE_PORT", "http"), ("PI_FORGE_ROLLOUTS", ""), ("PI_FORGE_AGENTS", "Agents"),
                            ("PI_FORGE_REPOSITORY", "pi-forge")):
            with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                Settings.from_env({**ENV, name: value})


class HealthTest(unittest.TestCase):
    def test_health(self):
        server = Server(("127.0.0.1", 0), App(None, "pi-forge.example.org", "g", lambda *a, **k: None))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertEqual(pi_forge_control.health({"PI_FORGE_PORT": str(server.server_address[1])}), 0)
        server.shutdown()
        server.server_close()
        self.assertEqual(pi_forge_control.health({"PI_FORGE_PORT": str(server.server_address[1])}), 1)

    def test_usage(self):
        self.assertEqual(pi_forge_control.main(["pi-forge-control"]), 2)
        self.assertEqual(pi_forge_control.main(["pi-forge-control", "other"]), 2)


# Imports the page from the directory argv[1] only, and prints the modules
# it loaded from there.
IMPORTED = """\
import json, sys
sys.path.insert(0, sys.argv[1])
import pi_forge_control
print(json.dumps(sorted(name for name, module in sys.modules.items()
                        if (getattr(module, "__file__", None) or "").startswith(sys.argv[1]))))
"""


class DockerfileTest(unittest.TestCase):
    """The image holds every module the page imports, and nothing of the
    server it doesn't: the Dockerfile copies them by name."""

    CONTEXTS = {"server": ROOT / "netinstall" / "server", "shared": ROOT / "shared",
                "": Path(__file__).resolve().parent}

    def copied(self):
        files = {}
        text = (self.CONTEXTS[""] / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
        for line in text.splitlines():
            if line.startswith("COPY "):
                words = line.split()
                context = next((word.split("=", 1)[1] for word in words if word.startswith("--from=")), "")
                for word in words:
                    if word.endswith(".py"):
                        files[word] = self.CONTEXTS[context] / word
        return files

    def test_the_page_s_own_modules(self):
        own = {path.name for path in self.CONTEXTS[""].glob("*.py") if not path.name.startswith("test_")}
        self.assertEqual({name for name, path in self.copied().items() if path.parent == self.CONTEXTS[""]}, own)

    def test_imports_with_the_copied_modules_only(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, path in self.copied().items():
                (Path(directory) / name).write_bytes(path.read_bytes())
            result = subprocess.run([sys.executable, "-I", "-c", IMPORTED, directory], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Every copied module is used.
        self.assertEqual(set(json.loads(result.stdout)), {name[:-3] for name in self.copied()})


if __name__ == "__main__":
    unittest.main()

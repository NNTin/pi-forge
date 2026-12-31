"""pi_forge_control: the settings of the environment and the health check."""
import threading
import unittest

from test_control_state import NAMES  # sets the path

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


if __name__ == "__main__":
    unittest.main()

"""netinstall/chart: what NNTin/lair.nntin.xyz#31 needs of the chart.

The tests render the chart with `helm template`. Without helm they are
skipped, unless PI_FORGE_REQUIRE_HELM is set, as the netinstall workflow does.
"""
import os
from pathlib import Path
import shutil
import subprocess
import unittest

import yaml

CHART = Path(__file__).resolve().parent
HELM = shutil.which("helm")
# The values of the cluster's HelmRelease (clusters/nuc/apps/pi-forge/release.yaml).
RELEASE_VALUES = {
    "imagePullSecrets": [{"name": "ghcr-read"}],
    "interface": "enp89s0",
    "httpPort": 8067,
    "devicesSecret": "pi-forge-devices",
    "cache": {"sizeLimit": "10Gi"},
}
# What the namespace's admission policy pi-forge-pods allows.
ALLOWED_CAPABILITIES = {"NET_BIND_SERVICE", "NET_RAW", "NET_ADMIN", "CHOWN", "SETUID", "SETGID"}
ALLOWED_VOLUMES = {"emptyDir", "configMap", "secret", "projected", "downwardAPI"}


def render(values, check=True):
    path = CHART / ".test-values.yaml"
    path.write_text(yaml.safe_dump(values), encoding="utf-8")
    try:
        result = subprocess.run(
            [HELM, "template", "netinstall", str(CHART), "--namespace", "pi-forge", "-f", str(path)],
            capture_output=True,
            text=True,
        )
    finally:
        path.unlink()
    if check and result.returncode:
        raise AssertionError(result.stderr)
    return result


def objects(values):
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in yaml.safe_load_all(render(values).stdout) if doc}


@unittest.skipUnless(HELM or os.environ.get("PI_FORGE_REQUIRE_HELM"), "helm is not installed")
class ChartTest(unittest.TestCase):
    def setUp(self):
        if not HELM:
            self.fail("PI_FORGE_REQUIRE_HELM is set, but helm is not installed")
        self.objects = objects(RELEASE_VALUES)
        self.pod = self.objects["Deployment", "netinstall"]["spec"]["template"]["spec"]
        self.container = self.pod["containers"][0]

    def env(self, container=None):
        return {item["name"]: item["value"] for item in (container or self.container)["env"]}

    def test_only_these_objects(self):
        # No Service, Ingress or route: the server is reachable on the LAN only.
        self.assertEqual(
            sorted(self.objects),
            [
                ("ConfigMap", "netinstall-agents"),
                ("ConfigMap", "netinstall-approvals"),
                ("ConfigMap", "netinstall-devices-view"),
                ("ConfigMap", "netinstall-installed"),
                ("Deployment", "netinstall"),
                ("Role", "netinstall-server"),
                ("RoleBinding", "netinstall-server"),
                ("ServiceAccount", "netinstall"),
            ],
        )

    def test_host_network_and_one_pod_at_a_time(self):
        deployment = self.objects["Deployment", "netinstall"]["spec"]
        self.assertTrue(self.pod["hostNetwork"])
        self.assertEqual(self.pod["dnsPolicy"], "ClusterFirstWithHostNet")
        self.assertEqual(deployment["replicas"], 1)
        self.assertEqual(deployment["strategy"], {"type": "Recreate"})

    def test_exactly_the_measured_capabilities(self):
        context = self.container["securityContext"]
        self.assertEqual(context["capabilities"]["drop"], ["ALL"])
        self.assertEqual(
            set(context["capabilities"]["add"]), {"NET_BIND_SERVICE", "NET_RAW", "NET_ADMIN", "SETUID", "SETGID"}
        )
        self.assertFalse(context["allowPrivilegeEscalation"])
        self.assertTrue(context["readOnlyRootFilesystem"])

    def test_the_admission_policy_accepts_the_pod(self):
        for key in ("hostPID", "hostIPC"):
            self.assertFalse(self.pod.get(key, False))
        for container in self.pod["containers"] + self.pod.get("initContainers", []):
            context = container.get("securityContext", {})
            self.assertFalse(context.get("privileged", False))
            self.assertEqual(context.get("procMount", "Default"), "Default")
            self.assertLessEqual(set(context.get("capabilities", {}).get("add", [])), ALLOWED_CAPABILITIES)
        for volume in self.pod["volumes"]:
            self.assertEqual(len(set(volume) & ALLOWED_VOLUMES), 1, volume)
            self.assertEqual(set(volume) - ALLOWED_VOLUMES, {"name"}, volume)

    def test_reads_the_release_values(self):
        self.assertEqual(self.pod["imagePullSecrets"], [{"name": "ghcr-read"}])
        env = self.env()
        self.assertEqual(env["PI_FORGE_INTERFACE"], "enp89s0")
        self.assertEqual(env["PI_FORGE_HTTP_PORT"], "8067")
        ports = {port["name"]: (port["containerPort"], port["protocol"]) for port in self.container["ports"]}
        self.assertEqual(ports, {"dhcp": (67, "UDP"), "tftp": (69, "UDP"), "pxe": (4011, "UDP"), "http": (8067, "TCP")})
        volumes = {volume["name"]: volume for volume in self.pod["volumes"]}
        self.assertEqual(volumes["cache"], {"name": "cache", "emptyDir": {"sizeLimit": "10Gi"}})
        self.assertEqual(volumes["devices"]["secret"]["secretName"], "pi-forge-devices")

    def test_starts_without_the_device_secret(self):
        volumes = {volume["name"]: volume for volume in self.pod["volumes"]}
        self.assertTrue(volumes["devices"]["secret"]["optional"])
        # Without the value, there is no volume at all.
        pod = objects({**RELEASE_VALUES, "devicesSecret": ""})["Deployment", "netinstall"]["spec"]["template"]["spec"]
        self.assertNotIn("devices", [volume["name"] for volume in pod["volumes"]])

    def test_the_install_record_has_no_data_and_is_kept(self):
        record = self.objects["ConfigMap", "netinstall-installed"]
        self.assertNotIn("data", record)
        self.assertNotIn("binaryData", record)
        self.assertEqual(record["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")
        self.assertEqual(self.env()["PI_FORGE_INSTALL_RECORD"], "netinstall-installed")

    def test_the_device_view_has_no_data_and_is_not_kept(self):
        # The server rewrites it from the settings: it holds no state.
        view = self.objects["ConfigMap", "netinstall-devices-view"]
        self.assertNotIn("data", view)
        self.assertNotIn("binaryData", view)
        self.assertNotIn("annotations", view["metadata"])
        self.assertEqual(self.env()["PI_FORGE_DEVICES_VIEW"], "netinstall-devices-view")

    def test_the_agents_and_approvals_have_no_data_and_are_kept(self):
        for name in ("netinstall-agents", "netinstall-approvals"):
            with self.subTest(name=name):
                configmap = self.objects["ConfigMap", name]
                self.assertNotIn("data", configmap)
                self.assertNotIn("binaryData", configmap)
                self.assertEqual(configmap["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")
        env = self.env()
        self.assertEqual((env["PI_FORGE_AGENTS"], env["PI_FORGE_APPROVALS"]), ("netinstall-agents", "netinstall-approvals"))

    def test_the_server_may_change_its_own_objects_and_read_the_pages_only(self):
        role = self.objects["Role", "netinstall-server"]
        self.assertEqual(
            role["rules"],
            [{"apiGroups": [""], "resources": ["configmaps"],
              "resourceNames": ["netinstall-installed", "netinstall-devices-view", "netinstall-agents"],
              "verbs": ["get", "update"]},
             {"apiGroups": [""], "resources": ["configmaps"], "resourceNames": ["netinstall-approvals"], "verbs": ["get"]},
             {"apiGroups": [""], "resources": ["secrets"], "resourceNames": ["netinstall-rollouts"], "verbs": ["get"]}],
        )
        self.assertEqual(self.env()["PI_FORGE_ROLLOUTS"], "netinstall-rollouts")
        # The control page writes the Secret; the chart has none.
        self.assertNotIn(("Secret", "netinstall-rollouts"), self.objects)
        binding = self.objects["RoleBinding", "netinstall-server"]
        self.assertEqual(binding["subjects"], [{"kind": "ServiceAccount", "name": "netinstall", "namespace": "pi-forge"}])
        self.assertEqual(self.pod["serviceAccountName"], "netinstall")

    def test_the_server_can_read_the_secret_and_its_token(self):
        # The server drops to dnsmasq's user, 100:101 in the image.
        self.assertEqual(self.pod["securityContext"]["fsGroup"], 101)
        volumes = {volume["name"]: volume for volume in self.pod["volumes"]}
        self.assertEqual(volumes["devices"]["secret"]["defaultMode"], 0o440)
        self.assertTrue(self.pod["automountServiceAccountToken"])

    def test_subnet_node_selector_and_cache_size(self):
        env = self.env()
        self.assertEqual(env["PI_FORGE_SUBNET"], "")
        self.assertEqual(env["PI_FORGE_CACHE_SIZE"], "10Gi")
        self.assertNotIn("nodeSelector", self.pod)
        pod = objects({**RELEASE_VALUES, "subnet": "192.168.0.0/24", "cache": {"sizeLimit": "20Gi"},
                       "nodeSelector": {"kubernetes.io/hostname": "nuc-server"}})["Deployment", "netinstall"]
        spec = pod["spec"]["template"]["spec"]
        self.assertEqual(spec["nodeSelector"], {"kubernetes.io/hostname": "nuc-server"})
        env = self.env(spec["containers"][0])
        self.assertEqual((env["PI_FORGE_SUBNET"], env["PI_FORGE_CACHE_SIZE"]), ("192.168.0.0/24", "20Gi"))
        volumes = {volume["name"]: volume for volume in spec["volumes"]}
        self.assertEqual(volumes["cache"]["emptyDir"]["sizeLimit"], "20Gi")

    def test_no_stub_settings_are_left(self):
        self.assertFalse([name for name in self.env() if "STUB" in name])
        values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
        self.assertNotIn("stub", values)

    def test_the_image_is_pinned_by_digest_when_given(self):
        self.assertEqual(self.container["image"], "ghcr.io/nntin/pi-forge-netinstall:0.0.0-dev")
        digest = "sha256:" + "a" * 64
        pod = objects({**RELEASE_VALUES, "image": {"digest": digest, "tag": "1.2.3"}})
        container = pod["Deployment", "netinstall"]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["image"], f"ghcr.io/nntin/pi-forge-netinstall@{digest}")

    def test_interface_and_port_are_checked(self):
        result = render({**RELEASE_VALUES, "interface": ""}, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("interface", result.stderr)
        result = render({**RELEASE_VALUES, "httpPort": 0}, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("httpPort", result.stderr)


# The page as NNTin/lair.nntin.xyz#37 would enable it, with placeholders.
CONTROL_VALUES = {**RELEASE_VALUES, "control": {"enabled": True, "publicHost": "pi-forge.example.org",
                                                "group": "pi-forge-admins"}}
CONTROL_OBJECTS = [
    ("Deployment", "netinstall-control"), ("Role", "netinstall-control"), ("RoleBinding", "netinstall-control"),
    ("Secret", "netinstall-rollouts"), ("Service", "netinstall-control"), ("ServiceAccount", "netinstall-control"),
]


@unittest.skipUnless(HELM or os.environ.get("PI_FORGE_REQUIRE_HELM"), "helm is not installed")
class ControlTest(unittest.TestCase):
    """The control page (pi-forge#88): off by default, and hardened."""

    def setUp(self):
        if not HELM:
            self.fail("PI_FORGE_REQUIRE_HELM is set, but helm is not installed")
        self.objects = objects(CONTROL_VALUES)
        self.deployment = self.objects["Deployment", "netinstall-control"]
        self.pod = self.deployment["spec"]["template"]["spec"]
        self.container = self.pod["containers"][0]

    def env(self):
        return {item["name"]: item["value"] for item in self.container["env"]}

    def test_off_by_default(self):
        values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
        self.assertIs(values["control"]["enabled"], False)
        self.assertFalse(set(CONTROL_OBJECTS) & set(objects(RELEASE_VALUES)))

    def test_its_objects_and_no_route(self):
        # No Ingress, HTTPRoute, NetworkPolicy or other listener: those are lair's.
        self.assertEqual(sorted(set(self.objects) - set(objects(RELEASE_VALUES))), CONTROL_OBJECTS)
        kinds = {kind for kind, _ in self.objects}
        self.assertFalse(kinds & {"Ingress", "IngressRoute", "HTTPRoute", "NetworkPolicy", "Gateway"})
        # The server's pod stays as it is.
        self.assertEqual(self.objects["Deployment", "netinstall"], objects(RELEASE_VALUES)["Deployment", "netinstall"])

    def test_a_cluster_ip_service_only(self):
        service = self.objects["Service", "netinstall-control"]["spec"]
        self.assertEqual(service["type"], "ClusterIP")
        self.assertEqual(service["ports"], [{"name": "http", "port": 8080, "targetPort": "http", "protocol": "TCP"}])
        self.assertEqual(service["selector"], self.deployment["spec"]["selector"]["matchLabels"])
        for key in ("externalIPs", "loadBalancerIP", "externalName", "nodePort"):
            self.assertNotIn(key, service)
        # Its selector picks the page's pod only, never the server's.
        server_labels = objects(RELEASE_VALUES)["Deployment", "netinstall"]["spec"]["template"]["metadata"]["labels"]
        self.assertFalse(set(service["selector"].items()) <= set(server_labels.items()))
        self.assertFalse(set(server_labels.items()) <= set(self.deployment["spec"]["template"]["metadata"]["labels"]
                                                             .items()))

    def test_one_replica_without_host_network(self):
        self.assertEqual(self.deployment["spec"]["replicas"], 1)
        self.assertEqual(self.deployment["spec"]["strategy"], {"type": "Recreate"})
        for key in ("hostNetwork", "hostPID", "hostIPC"):
            self.assertFalse(self.pod.get(key, False))
        for port in self.container["ports"]:
            self.assertNotIn("hostPort", port)

    def test_hardened(self):
        self.assertTrue(self.pod["securityContext"]["runAsNonRoot"])
        self.assertEqual((self.pod["securityContext"]["runAsUser"], self.pod["securityContext"]["runAsGroup"]),
                         (65534, 65534))
        self.assertEqual(self.pod["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"})
        context = self.container["securityContext"]
        self.assertEqual(context["capabilities"], {"drop": ["ALL"]})
        self.assertFalse(context["allowPrivilegeEscalation"])
        self.assertTrue(context["readOnlyRootFilesystem"])
        self.assertFalse(context.get("privileged", False))
        # The admission policy's volume types only; the page needs none of its own.
        self.assertNotIn("volumes", self.pod)
        self.assertLessEqual(set(context.get("capabilities", {}).get("add", [])), ALLOWED_CAPABILITIES)

    def test_its_own_service_account_with_the_least_rbac(self):
        self.assertEqual(self.pod["serviceAccountName"], "netinstall-control")
        self.assertTrue(self.pod["automountServiceAccountToken"])
        self.assertEqual(self.objects["Role", "netinstall-control"]["rules"], [
            {"apiGroups": [""], "resources": ["configmaps"],
             "resourceNames": ["netinstall-devices-view", "netinstall-installed", "netinstall-agents"],
             "verbs": ["get"]},
            {"apiGroups": [""], "resources": ["configmaps"], "resourceNames": ["netinstall-approvals"],
             "verbs": ["get", "update"]},
            {"apiGroups": [""], "resources": ["secrets"], "resourceNames": ["netinstall-rollouts"],
             "verbs": ["get", "update"]},
        ])
        binding = self.objects["RoleBinding", "netinstall-control"]
        self.assertEqual(binding["subjects"],
                         [{"kind": "ServiceAccount", "name": "netinstall-control", "namespace": "pi-forge"}])
        self.assertEqual(binding["roleRef"]["name"], "netinstall-control")
        # Never the device Secret, by name or by any rule.
        text = yaml.safe_dump(self.objects["Role", "netinstall-control"])
        self.assertNotIn("pi-forge-devices", text)
        self.assertNotIn("*", text)

    def test_the_rollouts_secret_has_no_data_and_is_kept(self):
        secret = self.objects["Secret", "netinstall-rollouts"]
        self.assertNotIn("data", secret)
        self.assertNotIn("stringData", secret)
        self.assertEqual(secret["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")

    def test_the_settings(self):
        self.assertEqual(self.env(), {
            "PI_FORGE_PUBLIC_HOST": "pi-forge.example.org", "PI_FORGE_GROUP": "pi-forge-admins",
            "PI_FORGE_PORT": "8080", "PI_FORGE_DEVICES_VIEW": "netinstall-devices-view",
            "PI_FORGE_INSTALL_RECORD": "netinstall-installed", "PI_FORGE_AGENTS": "netinstall-agents",
            "PI_FORGE_APPROVALS": "netinstall-approvals", "PI_FORGE_ROLLOUTS": "netinstall-rollouts",
        })
        self.assertEqual(self.pod["imagePullSecrets"], [{"name": "ghcr-read"}])
        self.assertEqual(self.container["readinessProbe"]["exec"]["command"],
                         ["/usr/local/bin/pi-forge-control", "health"])

    def test_required_values(self):
        for name in ("publicHost", "group"):
            with self.subTest(name=name):
                result = render({**CONTROL_VALUES, "control": {**CONTROL_VALUES["control"], name: ""}}, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"control.{name}", result.stderr)
        result = render({**CONTROL_VALUES, "control": {**CONTROL_VALUES["control"], "port": 80}}, check=False)
        self.assertIn("control.port", result.stderr)

    def test_the_image_is_pinned_by_digest_when_given(self):
        self.assertEqual(self.container["image"], "ghcr.io/nntin/pi-forge-control:0.0.0-dev")
        digest = "sha256:" + "b" * 64
        pinned = objects({**CONTROL_VALUES, "control": {**CONTROL_VALUES["control"],
                                                        "image": {"digest": digest, "tag": "1.2.3"}}})
        container = pinned["Deployment", "netinstall-control"]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(container["image"], f"ghcr.io/nntin/pi-forge-control@{digest}")


if __name__ == "__main__":
    unittest.main()

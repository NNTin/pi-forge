# pi-forge-agent (pi-forge#89) in VMs, with modules/pi-forge-agent.nix, as
# every image has it, and the network install server's device API with fakes
# behind it (netinstall/server/fake_device_api.py) on the LAN:
#
#   - after boot the agent is off: its path unit waits, its service has not
#     started, it has no state, and it sends the server nothing;
#   - `pi` is enabled as a network install enables it: cloud-init writes
#     enrollment.json with the install's one-time proof. The agent enrolls
#     with it, which approves its key, deletes it, and reports;
#   - a rollout of `pi` is refused, as an x86_64 VM has no EEPROM boot order:
#     the agent reboots for an install only with network boot first;
#   - `pi2` is enabled by hand, with `pi-forge-agent enroll`, which prints its
#     key's fingerprint; it reports once that key is approved;
#   - with the server gone, the agent logs that once and backs off.
#
# A VM has no device tree, Wi-Fi or vcgencmd: what the agent reads of them is
# tested in netinstall/agent, and on a Pi only by the hardware test (#90).
{ }:
{ lib, nodes, ... }:
let
  port = 8067;
  server = "${nodes.server.networking.primaryIPAddress}:${toString port}";
  identity = ./fixtures/image-identity/image.json;
  # The version of the agent that the VMs have, which every report names.
  version = lib.getVersion (
    lib.findFirst (
      package: lib.getName package == "pi-forge-agent"
    ) (throw "the VM has no pi-forge-agent") nodes.pi.environment.systemPackages
  );
  pi = {
    imports = [ ../modules/pi-forge-agent.nix ];
    environment.etc."pi-forge/image.json".source = identity;
  };
in
{
  name = "pi-forge-agent";
  requiredFeatures.kvm = false;
  globalTimeout = 20 * 60;

  nodes.server =
    { pkgs, ... }:
    let
      python = pkgs.python3.withPackages (p: [
        p.cryptography
        p.pyyaml
      ]);
      source = lib.fileset.toSource {
        root = ../../..;
        fileset = lib.fileset.unions [
          ../../../shared
          ../../../netinstall/server
        ];
      };
    in
    {
      environment.systemPackages = [
        pkgs.curl
        pkgs.jq
      ];
      networking.firewall.allowedTCPPorts = [ port ];
      systemd.services.fake-device-api = {
        wantedBy = [ "multi-user.target" ];
        serviceConfig.ExecStart = "${python}/bin/python3 ${source}/netinstall/server/fake_device_api.py 0.0.0.0 ${toString port}";
      };
    };
  nodes.pi = pi;
  nodes.pi2 = pi;

  testScript = ''
    import json
    import shlex

    identity = json.loads(open("${identity}").read())
    off = "Configuration: none; the agent is off."


    def state():
        return json.loads(server.succeed("curl -sf http://127.0.0.1:${toString port}/fake/state"))


    def control(path, body):
        data = shlex.quote(json.dumps(body))
        answer = server.succeed(
            f"curl -sf -X POST -H 'Content-Type: application/json' --data {data} http://127.0.0.1:${toString port}{path}"
        )
        return json.loads(answer)


    def reported(fingerprint):
        server.wait_until_succeeds(
            f"curl -sf http://127.0.0.1:${toString port}/fake/state | jq -e '.agents[\"{fingerprint}\"].report != null'",
            timeout=180,
        )
        return state()["agents"][fingerprint]


    def agent_lines(machine):
        return machine.succeed("journalctl -b -q -o cat -u pi-forge-agent.service").splitlines()


    start_all()
    server.wait_for_unit("fake-device-api.service")
    server.wait_for_open_port(${toString port})

    with subtest("off until configured, and quiet"):
        for machine in (pi, pi2):
            machine.wait_for_unit("multi-user.target")
            assert machine.succeed("systemctl is-enabled pi-forge-agent.path").strip() == "enabled"
            machine.succeed("systemctl is-active pi-forge-agent.path")
            # Nothing wants the service: only the path unit starts it. (NixOS
            # links its units from the store, so is-enabled doesn't say
            # "static" as on Raspberry Pi OS.)
            unit = dict(
                line.split("=", 1)
                for line in machine.succeed(
                    "systemctl show pi-forge-agent.service -p WantedBy -p RequiredBy -p UpheldBy -p TriggeredBy"
                ).splitlines()
            )
            assert unit == {
                "WantedBy": "", "RequiredBy": "", "UpheldBy": "", "TriggeredBy": "pi-forge-agent.path"
            }, unit
            machine.fail("systemctl is-active pi-forge-agent.service")
            # Never part of the boot: nothing the boot waits for needs it.
            assert "pi-forge-agent.service" not in machine.succeed(
                "systemctl list-dependencies --plain --all multi-user.target"
            )
            machine.fail("test -e /var/lib/pi-forge-agent")
            assert off in machine.succeed("pi-forge-agent status")
        pi.sleep(10)
        assert state()["requests"] == {}, state()
        assert agent_lines(pi) == [] and agent_lines(pi2) == []

    with subtest("enabled by a network install's enrollment proof"):
        mac = pi.succeed("cat /sys/class/net/eth1/address").strip()
        control("/fake/device", {"mac": mac})
        proof = control("/fake/proof", {"mac": mac})["proof"]
        enrollment = shlex.quote(json.dumps({"enrollment_proof": proof, "server": "${server}"}))
        # As cloud-init's write_files writes it: root's, mode 0600, in a
        # directory it makes with its default mode.
        pi.succeed(
            "mkdir -m 755 -p /var/lib/pi-forge-agent",
            f"printf '%s' {enrollment} | install -m 600 /dev/stdin /var/lib/pi-forge-agent/enrollment.json",
        )
        pi.wait_for_unit("pi-forge-agent.service")
        server.wait_until_succeeds(
            "curl -sf http://127.0.0.1:${toString port}/fake/state | jq -e '.agents | length == 1'", timeout=60
        )
        (fingerprint,) = state()["agents"]
        agent = reported(fingerprint)
        assert mac in agent["macs"], agent
        assert agent["hostname"] == "pi", agent
        assert agent["proof_device"] == mac, agent

        report = agent["report"]
        assert report["image"] == identity, report
        assert report["agent_version"] == "${version}", report
        assert isinstance(report["uptime"], int) and report["uptime"] > 0, report
        address = pi.succeed("ip -4 -o addr show dev eth1 | awk '{print $4}' | cut -d/ -f1").strip()
        assert {"kind": "wired", "name": "eth1", "up": True, "address": address} in report["links"], report
        assert all(link["kind"] == "wired" for link in report["links"]), report
        # A VM has no device tree and no EEPROM: the agent leaves out what it
        # cannot read.
        assert "model" not in report and "boot_order" not in report, report

        # The proof is used once and deleted; the key never leaves the device.
        pi.fail("test -e /var/lib/pi-forge-agent/enrollment.json")
        assert pi.succeed("stat -c '%U %a' /var/lib/pi-forge-agent").strip() == "root 700"
        assert pi.succeed("stat -c '%U %a' /var/lib/pi-forge-agent/key.pem").strip() == "root 600"
        status = pi.succeed("pi-forge-agent status")
        assert f"Key fingerprint: {fingerprint}" in status, status
        assert "Server: http://${server}\n" in status, status

    with subtest("a rollout is refused without network boot first"):
        boot = pi.succeed("cat /proc/sys/kernel/random/boot_id")
        command = control("/fake/rollout", {"mac": mac, "token": "pi-forge-agent-vm-rollout"})["id"]
        server.wait_until_succeeds(
            "curl -sf http://127.0.0.1:${toString port}/fake/state | jq -e '.answers | length == 1'", timeout=120
        )
        (answer,) = state()["answers"]
        assert answer == {
            "mac": mac,
            "id": command,
            "result": "refused",
            "reason": "the EEPROM boot order is unknown (vcgencmd bootloader_config has no BOOT_ORDER): "
            "a network install needs network boot first",
        }, answer
        assert pi.succeed("cat /proc/sys/kernel/random/boot_id") == boot
        control("/fake/disarm", {"mac": mac})

    with subtest("enabled by hand with pi-forge-agent enroll"):
        output = pi2.succeed("pi-forge-agent enroll http://${server}")
        lines = [line for line in output.splitlines() if line.startswith("Key fingerprint: ")]
        assert len(lines) == 1, output
        fingerprint2 = lines[0].removeprefix("Key fingerprint: ")
        assert "Status: pending." in output, output
        assert state()["agents"][fingerprint2]["report"] is None
        pi2.wait_for_unit("pi-forge-agent.service")
        control("/fake/approve", {"fingerprint": fingerprint2, "decision": "approved"})
        agent2 = reported(fingerprint2)
        assert agent2["hostname"] == "pi2" and agent2["proof_device"] is None, agent2
        assert agent2["report"]["image"] == identity, agent2

    with subtest("an unreachable server is logged once, with backoff"):
        server.systemctl("stop fake-device-api.service")
        before = len(agent_lines(pi))
        # Commands are polled every 30 seconds: two minutes are several
        # failed polls and reports.
        pi.sleep(120)
        lines = agent_lines(pi)[before:]
        assert len(lines) == 1 and "trying again with backoff" in lines[0], lines
        pi.succeed("systemctl is-active pi-forge-agent.service")
  '';
}

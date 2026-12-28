# Boot the emeet modules (emeet-pixyd without a camera and emeet-onvif-bridge)
# in a VM: the device creates its own password, both bridge services start
# with it, and ONVIF, snapshots and RTSP ask for it. The LAN allowlist needs a
# Raspberry Pi board (base.nix); the emeet-onvif-bridge check evaluates it.
{ emeet-pixyd, emeet-onvif-bridge }:
{ ... }:
{
  name = "pi-forge-emeet-onvif-bridge";
  requiredFeatures.kvm = false;
  globalTimeout = 10 * 60;

  node.specialArgs = { inherit emeet-pixyd emeet-onvif-bridge; };

  nodes.pi =
    { lib, pkgs, ... }:
    {
      imports = [
        ../modules/emeet-pixyd.nix
        ../modules/emeet-onvif-bridge.nix
      ];

      # Declared by base.nix, which needs a Raspberry Pi board.
      options.services.pi-forge.lanOnlyPorts = lib.mkOption {
        type = lib.types.listOf lib.types.port;
      };

      config = {
        virtualisation.cores = 2;
        environment.systemPackages = [ pkgs.curl ];
      };
    };

  testScript = ''
    import re
    import shlex

    password_file = "/var/lib/pi-forge/onvif-password"
    snapshot = "http://127.0.0.1:8000/onvif/snapshot.jpg"

    def snapshot_status(credentials=None):
        auth = "" if credentials is None else "--digest -u " + shlex.quote(credentials) + " "
        # A timeout (no frame without a camera) prints 000.
        return pi.succeed(
            "curl -s -o /dev/null -m 20 -w '%{http_code}' " + auth + snapshot + " || true"
        ).strip()

    pi.wait_for_unit("multi-user.target")
    pi.wait_for_unit("emeet-onvif-bridge-password.service")
    pi.wait_for_unit("emeet-onvif-bridge-go2rtc.service")
    pi.wait_for_unit("emeet-onvif-bridge.service")
    for port in (8000, 8554, 1984):
        pi.wait_for_open_port(port)

    with subtest("the device has its own password, readable by root only"):
        assert pi.succeed(f"stat -c '%U:%G %a' {password_file}").strip() == "root:root 600"
        password = pi.succeed(f"cat {password_file}").strip()
        assert re.fullmatch(r"[A-Za-z0-9_-]{24}", password), "not 24 base64url characters"

    with subtest("the password is kept when the unit runs again"):
        # Both services require the unit, so systemd restarts them with it.
        pi.succeed("systemctl restart emeet-onvif-bridge-password.service")
        assert pi.succeed(f"cat {password_file}").strip() == password, "the password changed"
        pi.wait_for_unit("emeet-onvif-bridge-go2rtc.service")
        pi.wait_for_unit("emeet-onvif-bridge.service")
        for port in (8000, 8554, 1984):
            pi.wait_for_open_port(port)

    with subtest("ONVIF and RTSP on every address, go2rtc's API on loopback only"):
        listening = pi.succeed("ss -ltnH")
        print(listening)
        assert re.search(r"(\*|0\.0\.0\.0|\[::\]):8000 ", listening), "ONVIF does not listen on all addresses"
        assert re.search(r"(\*|0\.0\.0\.0|\[::\]):8554 ", listening), "RTSP does not listen on all addresses"
        assert re.search(r"127\.0\.0\.1:1984 ", listening), "go2rtc's API is not on loopback"
        assert not re.search(r"(\*|0\.0\.0\.0|\[::\]):1984 ", listening), "go2rtc's API is not loopback only"

    with subtest("ONVIF answers"):
        out = pi.succeed(
            "curl -fsS -m 20 -H 'Content-Type: application/soap+xml' --data-binary "
            + shlex.quote(
                '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
                '<s:Body><GetSystemDateAndTime xmlns="http://www.onvif.org/ver10/device/wsdl"/></s:Body></s:Envelope>'
            )
            + " http://127.0.0.1:8000/onvif/device_service"
        )
        assert "GetSystemDateAndTimeResponse" in out, out

    with subtest("snapshots need the device's password"):
        assert snapshot_status() == "401"
        assert snapshot_status("onvif:wrong") == "401"
        # Without a camera there is no frame, but the password is accepted.
        assert snapshot_status("onvif:" + password) != "401"

    with subtest("the password stays out of units and command lines"):
        pi.fail("grep -rlF " + shlex.quote(password) + " /etc/systemd/system/")
        pi.fail("cat /proc/[0-9]*/cmdline | tr '\\0' ' ' | grep -F -f " + password_file)
  '';
}

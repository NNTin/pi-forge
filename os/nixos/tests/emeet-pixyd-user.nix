{ emeet-pixyd }:
{ ... }:
{
  name = "pi-forge-emeet-pixyd-user";
  requiredFeatures.kvm = false;
  globalTimeout = 10 * 60;

  node.specialArgs = { inherit emeet-pixyd; };

  nodes.pi =
    { lib, pkgs, ... }:
    {
      imports = [ ../modules/emeet-pixyd.nix ];

      # Declared by base.nix, which needs a Raspberry Pi board.
      options.services.pi-forge.lanOnlyPorts = lib.mkOption {
        type = lib.types.listOf lib.types.port;
      };

      config = {
        virtualisation.cores = 2;
        environment.systemPackages = [ pkgs.curl ];
        # Stands for the person who logs in over SSH to forward port 8090.
        users.users.login = {
          isNormalUser = true;
          extraGroups = [ "video" ];
        };
      };
    };

  testScript = ''
    import json


    def uid(user):
        return pi.succeed(f"id -u {user}").strip()

    def unit(user):
        out = pi.succeed(
            f"systemctl --user -M {user}@ show emeet-pixyd.service "
            "-p ActiveState -p ConditionResult -p ConditionTimestampMonotonic"
        )
        return dict(line.split("=", 1) for line in out.splitlines())

    def journal(user):
        return (
            f"journalctl -b _UID={uid(user)} "
            "_SYSTEMD_USER_UNIT=emeet-pixyd.service --no-pager"
        )

    # The service account lingers, so its daemon runs without a login.
    pi.wait_for_unit("multi-user.target")
    pi.wait_until_succeeds("systemctl --user -M pixy@ is-active emeet-pixyd.service")
    pi.wait_for_open_port(8090)

    # What an SSH login does: start that user's manager and its default.target.
    pi.succeed(f"systemctl start user@{uid('login')}.service")
    pi.wait_until_succeeds("systemctl --user -M login@ is-active default.target")

    print(pi.succeed(journal("login")))
    login = unit("login")
    assert login["ConditionTimestampMonotonic"] != "0", f"never attempted: {login}"
    assert login["ConditionResult"] == "no", f"not skipped for a login user: {login}"
    assert login["ActiveState"] == "inactive", f"runs for a login user: {login}"

    pixy = unit("pixy")
    assert pixy["ConditionResult"] == "yes", pixy
    assert pixy["ActiveState"] == "active", pixy

    # Exactly one daemon, owned by the service account.
    owners = pi.succeed("ps -C emeet-pixyd -o user=").split()
    assert owners == ["pixy"], owners

    # It is what answers on the port. Without a camera the stream says why.
    pi.succeed(journal("pixy") + " | grep -F 'EMEET PIXY daemon started'")
    # The pinned emeet-pixyd answers with an RFC 9457 problem document.
    response = pi.succeed("curl -sS -i -m 10 http://127.0.0.1:8090/api/stream")
    assert "503 Service Unavailable" in response, response
    head, _, body = response.replace("\r\n", "\n").partition("\n\n")
    assert "content-type: application/problem+json" in head.lower(), response
    problem = json.loads(body)
    assert problem["code"] == "stream.no_device", problem
    assert problem["family"] == "infrastructure", problem
    assert problem["detail"] == "no camera device", problem
  '';
}

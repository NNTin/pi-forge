# Boot modules/ao.nix in a VM and check that its service starts. The AO bundle
# is ARM64 only, so an x86_64 VM cannot run it: a stand-in program with the
# daemon's path takes its place. The image workflow runs the real programs.
{ }:
{ hostPkgs, ... }:
let
  # Like the real programs, built for the standard Linux loader and without a
  # path to their libraries: only nix-ld can start it.
  standIn = hostPkgs.runCommandCC "ao-host-stand-in" { nativeBuildInputs = [ hostPkgs.patchelf ]; } ''
    mkdir -p bundle/resources/daemon $out
    $CXX -o bundle/resources/daemon/ao ${./fixtures/ao-stand-in.cc}
    patchelf --set-interpreter /lib64/ld-linux-x86-64.so.2 --remove-rpath bundle/resources/daemon/ao
    tar -czf $out/ao-host-linux-arm64.tar.gz -C bundle resources
    echo 0000000000000000000000000000000000000000 > $out/ao-revision
  '';
in
{
  name = "pi-forge-ao-service";
  requiredFeatures.kvm = false;
  globalTimeout = 10 * 60;

  node.specialArgs.ao-host = standIn;

  nodes.pi = {
    imports = [ ../modules/ao.nix ];
    virtualisation.cores = 2;
  };

  testScript = ''
    pi.wait_for_unit("ao.service")
    pi.wait_until_succeeds("journalctl -b -u ao.service | grep -F 'ao stand-in daemon'")
    pid = pi.succeed("systemctl show -p MainPID --value ao.service").strip()
    assert pi.succeed(f"ps -o user= -p {pid}").strip() == "ao"
    assert pi.succeed("stat -c '%U %a' /var/lib/ao").strip() == "ao 700"
    pi.succeed("grep -x 0000000000000000000000000000000000000000 /opt/ao-host/REVISION")

    environ = dict(
        line.split("=", 1)
        for line in pi.succeed(f"tr '\\0' '\\n' < /proc/{pid}/environ").splitlines()
    )
    assert environ["HOME"] == "/var/lib/ao", environ
    assert environ["AO_PORT"] == "3001", environ
    assert environ["SHELL"] == "/run/current-system/sw/bin/bash", environ
    assert environ["NIX_LD"] == "/run/current-system/sw/share/nix-ld/lib/ld.so", environ
    assert environ["NIX_LD_LIBRARY_PATH"] == "/run/current-system/sw/share/nix-ld/lib", environ

    path = environ["PATH"]
    assert path.startswith(
        "/var/lib/ao/.local/bin:/var/lib/ao/.ao/bin:"
        "/opt/ao-host/resources/acp-runtime/node/bin:/opt/ao-host/resources/tmux/bin:"
    ), path
    for tool in ["git", "ssh", "curl", "python3", "bash", "ps", "tar", "gzip", "awk"]:
        pi.succeed(f"env -i PATH={path} bash -c 'command -v {tool}'")
  '';
}

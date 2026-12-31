# pi-forge-agent (pi-forge#89), the program of netinstall/agent that every
# image has: static, without cgo and with Go's standard library only, built
# like pi-forge-install (netinstall/pi-forge-install.nix). The build runs its
# unit tests; the Raspberry Pi OS images build the same source with the same
# flags (os/raspios/actions/build).
{
  lib,
  buildGoModule,
}:
let
  source = ../../../netinstall/agent;
  # The version of every report: main.go's `const version`.
  versions = lib.concatMap (
    line:
    let
      found = builtins.match ''const version = "([^"]+)"'' line;
    in
    if found == null then [ ] else found
  ) (lib.splitString "\n" (builtins.readFile (source + "/main.go")));
in
assert lib.assertMsg (lib.length versions == 1) "netinstall/agent/main.go must define one const version";
buildGoModule {
  pname = "pi-forge-agent";
  version = lib.head versions;
  src = lib.fileset.toSource {
    root = source;
    fileset = lib.fileset.unions [
      (source + "/go.mod")
      (source + "/testdata")
      (lib.fileset.fileFilter (file: file.hasExt "go") source)
    ];
  };
  vendorHash = null;
  env.CGO_ENABLED = "0";
  ldflags = [
    "-s"
    "-w"
  ];
  # Go names the program after its directory, agent: install it under the
  # name the images, the units and the docs use.
  postInstall = ''
    mv $out/bin/agent $out/bin/pi-forge-agent
  '';
  meta = {
    description = "The pi-forge agent: reports the Pi to the network install server on the LAN and carries out its rollouts";
    mainProgram = "pi-forge-agent";
  };
}

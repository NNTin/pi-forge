# pi-forge-install (pi-forge#55), the program of the installer's initramfs:
# static, without cgo and without dependencies beyond Go's standard
# library. The build runs its unit tests.
{
  lib,
  buildGoModule,
  nukeReferences,
  xz,
}:
buildGoModule {
  pname = "pi-forge-install";
  version = "0";
  src = lib.fileset.toSource {
    root = ./pi-forge-install;
    fileset = lib.fileset.unions [
      ./pi-forge-install/go.mod
      (lib.fileset.fileFilter (file: file.hasExt "go") ./pi-forge-install)
    ];
  };
  vendorHash = null;
  env.CGO_ENABLED = "0";
  ldflags = [
    "-s"
    "-w"
  ];
  # The tests decompress a real xz image too.
  nativeCheckInputs = [ xz ];
  # nixpkgs' Go embeds the store paths of tzdata, mailcap and iana-etc as
  # defaults; the installer reads no time zone, MIME type or service name.
  # Without them the static binary refers to nothing else in the store, so
  # nothing else goes into the initramfs with it.
  nativeBuildInputs = [ nukeReferences ];
  postFixup = "nuke-refs $out/bin/pi-forge-install";
  allowedReferences = [ ];
  meta = {
    description = "The pi-forge network installer: writes a release image and its cloud-init files";
    mainProgram = "pi-forge-install";
  };
}

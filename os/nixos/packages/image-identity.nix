# The image identity, /etc/pi-forge/image.json (pi-forge#89): the image's
# name, its release, the pi-forge commit and the build time, as the images
# workflow wrote them (shared/image_identity.py). image-identity is the flake
# input of that name; the identity must name the image `name`. It is checked
# when it is built, not when it is evaluated, so the configurations evaluate
# without it.
{
  pkgs,
  image-identity,
  name,
}:
pkgs.runCommand "pi-forge-image-identity" { nativeBuildInputs = [ pkgs.buildPackages.python3 ]; } ''
  identity=${image-identity}/image.json
  if [[ ! -f $identity ]]; then
    echo "pi-forge: no image identity. An image cannot be built with the placeholder in os/nixos/image-identity." >&2
    echo "Add --override-input image-identity path:DIR, where DIR holds the image.json that" >&2
    echo "shared/image_identity.py write writes, as the build job of .github/workflows/build-os.yml does." >&2
    exit 1
  fi
  python3 ${../../../shared/image_identity.py} check "$identity" --name ${pkgs.lib.escapeShellArg name}
  install -m 444 "$identity" $out
''

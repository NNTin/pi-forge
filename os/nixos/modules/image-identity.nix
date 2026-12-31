# Which image this is: /etc/pi-forge/image.json, as on the Raspberry Pi OS
# images (os/raspios/stage-common). The same for every device that runs the
# image; the device's agent reports it (pi-forge#89).
{
  config,
  pkgs,
  image-identity,
  ...
}:
{
  environment.etc."pi-forge/image.json".source = import ../packages/image-identity.nix {
    inherit pkgs image-identity;
    name = config.image.baseName;
  };
}

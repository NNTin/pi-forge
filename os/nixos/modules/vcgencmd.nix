# vcgencmd, from Raspberry Pi's utils, as Raspberry Pi OS has it: the agent
# reads a Pi 4's EEPROM boot order with `vcgencmd bootloader_config`
# (pi-forge#89). nixos-raspberrypi's board modules add the package too; the
# images name it themselves, so that they keep it whatever those modules do.
# It is built for Raspberry Pi boards only, hence a module of the images and
# not of base.nix, which the x86_64 VM tests use.
{ pkgs, ... }:
{
  environment.systemPackages = [ pkgs.raspberrypi-utils ];
}

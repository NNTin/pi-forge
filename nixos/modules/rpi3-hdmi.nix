{ ... }:
{
  hardware.raspberry-pi.extra-config = ''
    hdmi_force_hotplug=1
  '';
}
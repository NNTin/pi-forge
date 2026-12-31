{
  description = "pi-forge NixOS images for Raspberry Pi";

  inputs = {
    # Pi 3 and 4 boards: vendor kernels, firmware, bootloader and SD images.
    nixos-raspberrypi.url = "github:nvmd/nixos-raspberrypi/main";
    # The daemon and its NixOS module: the commit of NNTin/emeet-pixyd that
    # shared/pins.json pins (emeet-pixyd.commit). shared/pins.py check compares
    # them; the workflow emeet-pixyd-pin.yml changes both, and flake.lock.
    emeet-pixyd.url = "github:NNTin/emeet-pixyd/9cec9439896b8f7586734de2e2c56b4f92d8e4bd";
    # The ONVIF front end for Frigate on the emeet images, pinned to a commit.
    # It is built with the images' nixpkgs (its go.mod needs Go 1.26), so the
    # Pi needs no second nixpkgs or Go toolchain. The check
    # emeet-onvif-bridge-upstream-vm runs its own VM test with that nixpkgs.
    emeet-onvif-bridge = {
      url = "github:NNTin/emeet-onvif-bridge/bab4f647a567d2f36eec8062a2d356cf4041493e";
      inputs.nixpkgs.follows = "nixos-raspberrypi/nixpkgs";
    };
    # The NNTin AO ARM64 host bundle. The directory here is only a placeholder:
    # the images workflow overrides it with the bundle it builds.
    ao-host = {
      url = "path:./ao-host";
      flake = false;
    };
    # The image identity, /etc/pi-forge/image.json. The directory here is
    # only a placeholder: the images workflow overrides it with the identity
    # of the image it builds.
    image-identity = {
      url = "path:./image-identity";
      flake = false;
    };
  };

  # Prebuilt vendor kernels: without this cache every image rebuilds the kernel.
  nixConfig = {
    extra-substituters = [ "https://nixos-raspberrypi.cachix.org" ];
    extra-trusted-public-keys = [
      "nixos-raspberrypi.cachix.org-1:4iMO9LXa8BqhU+Rpg6LQKiGa2lsNh/j2oiYLNOQ5sPI="
    ];
  };

  outputs =
    {
      self,
      nixos-raspberrypi,
      emeet-pixyd,
      emeet-onvif-bridge,
      ...
    }@inputs:
    let
      lib = nixos-raspberrypi.inputs.nixpkgs.lib;

      boards = {
        rpi3 = "raspberry-pi-3";
        rpi4 = "raspberry-pi-4";
      };
      # base: NixOS only. ao: NixOS with the NNTin AO host. emeet: NixOS with
      # emeet-pixyd as a headless appliance and emeet-onvif-bridge for Frigate.
      variants = [
        "base"
        "ao"
        "emeet"
      ];

      mkSystem =
        board: variant:
        nixos-raspberrypi.lib.nixosSystem {
          specialArgs = inputs // {
            piForge = { inherit board variant; };
          };
          modules = [
            {
              imports = [
                nixos-raspberrypi.nixosModules.${boards.${board}}.base
                nixos-raspberrypi.nixosModules.sd-image
              ];
            }
            ./modules/base.nix
            ./modules/image-identity.nix
            ./modules/vcgencmd.nix
            ./modules/pi-forge-agent.nix
          ]
          ++ lib.optional (board == "rpi3") ./modules/rpi3-hdmi.nix
          ++ lib.optional (variant == "ao") ./modules/ao.nix
          ++ lib.optionals (variant == "emeet") [
            ./modules/emeet-pixyd.nix
            ./modules/emeet-onvif-bridge.nix
          ];
        };

      names = lib.concatMap (board: map (variant: { inherit board variant; }) variants) (
        lib.attrNames boards
      );
      nameOf = { board, variant }: "${board}-${variant}";
    in
    {
      nixosConfigurations = lib.listToAttrs (
        map (n: lib.nameValuePair (nameOf n) (mkSystem n.board n.variant)) names
      );

      # nix build .#images.rpi4-emeet
      images = lib.listToAttrs (
        map (
          n: lib.nameValuePair (nameOf n) self.nixosConfigurations.${nameOf n}.config.system.build.sdImage
        ) names
      );

      # The network install's boot files for the Pi 4, from the kernel and
      # firmware of the rpi4 images; CI builds both on ARM (netinstall/).
      packages.aarch64-linux = {
        # The installer (pi-forge#55): writes a release image and its
        # cloud-init files to the SD card or USB drive. The server image
        # (netinstall/server) serves it over TFTP.
        netinstall-installer = import ./netinstall/installer.nix {
          inherit lib;
          inherit (self.nixosConfigurations.rpi4-base) pkgs config;
        };
      };

      checks.x86_64-linux =
        let
          pkgs = import nixos-raspberrypi.inputs.nixpkgs { system = "x86_64-linux"; };
          image = self.nixosConfigurations.rpi4-base.config;
        in
        {
          imager-first-boot = pkgs.testers.runNixOSTest (
            import ./tests/imager-first-boot.nix { inherit image nixos-raspberrypi; }
          );
          emeet-pixyd-user = pkgs.testers.runNixOSTest (
            import ./tests/emeet-pixyd-user.nix { inherit emeet-pixyd; }
          );
          # The pinned commit builds from source and reports the label of
          # shared/pins.json, here and in both emeet image configurations.
          emeet-pixyd-version = import ./tests/emeet-pixyd-version.nix {
            inherit lib pkgs emeet-pixyd;
            configurations = lib.genAttrs [ "rpi3-emeet" "rpi4-emeet" ] (
              name: self.nixosConfigurations.${name}.config
            );
          };
          ao-service = import ./tests/ao-service.nix {
            inherit lib pkgs;
            configurations = lib.genAttrs [ "rpi3-ao" "rpi4-ao" ] (
              name: self.nixosConfigurations.${name}.config
            );
          };
          ao-service-vm = pkgs.testers.runNixOSTest (import ./tests/ao-service-vm.nix { });
          # The installer's initramfs, built for QEMU's x86_64 kernel and its
          # virtual network and disk drivers, against a fake pod.
          netinstall-installer-vm =
            let
              kernel = pkgs.linuxPackages.kernel;
            in
            pkgs.testers.runNixOSTest (
              import ./tests/netinstall-installer-vm.nix {
                inherit kernel;
                initrd = import ./netinstall/installer-initrd.nix {
                  inherit lib pkgs kernel;
                  extraModules = [
                    "virtio_pci"
                    "virtio_net"
                    "sdhci_pci"
                  ];
                };
              }
            );
          emeet-onvif-bridge = import ./tests/emeet-onvif-bridge.nix {
            inherit lib pkgs;
            configurations = lib.genAttrs [ "rpi3-emeet" "rpi4-emeet" ] (
              name: self.nixosConfigurations.${name}.config
            );
          };
          # The bridge's own VM test (fake-pixyd, snapshots, RTSP, privacy mode),
          # here with the images' nixpkgs and go2rtc.
          emeet-onvif-bridge-upstream-vm = emeet-onvif-bridge.checks.x86_64-linux.vm;
          emeet-onvif-bridge-vm = pkgs.testers.runNixOSTest (
            import ./tests/emeet-onvif-bridge-vm.nix { inherit emeet-pixyd emeet-onvif-bridge; }
          );
          emeet-udev-rules = import ./tests/emeet-udev-rules.nix {
            inherit lib pkgs;
            configurations = lib.genAttrs [ "rpi3-emeet" "rpi4-emeet" ] (
              name: self.nixosConfigurations.${name}.config
            );
          };
          # Every image has its identity and vcgencmd.
          image-identity = import ./tests/image-identity.nix {
            inherit lib pkgs;
            configurations = lib.mapAttrs (_: system: system.config) self.nixosConfigurations;
          };
          # Every image has the agent, disabled until configured (pi-forge#89).
          pi-forge-agent = import ./tests/pi-forge-agent.nix {
            inherit lib pkgs;
            configurations = lib.mapAttrs (_: system: system.config) self.nixosConfigurations;
          };
          # The agent starts in a VM, stays quiet until it is enrolled, and
          # reports to the server's device API with fakes behind it.
          pi-forge-agent-vm = pkgs.testers.runNixOSTest (import ./tests/pi-forge-agent-vm.nix { });
          # The identity is checked when it is built: a valid one for the
          # image passes, one of another image or the placeholder fails.
          image-identity-package =
            let
              identity =
                name: source:
                import ./packages/image-identity.nix {
                  inherit pkgs name;
                  image-identity = source;
                };
              fixture = ./tests/fixtures/image-identity;
            in
            pkgs.runCommand "pi-forge-image-identity-package"
              {
                valid = identity "pi-forge-nixos-ao-rpi4" fixture;
                other = pkgs.testers.testBuildFailure (identity "pi-forge-nixos-emeet-rpi4" fixture);
                placeholder = pkgs.testers.testBuildFailure (identity "pi-forge-nixos-ao-rpi4" ./image-identity);
              }
              ''
                cmp "$valid" ${fixture}/image.json
                grep -F "name is 'pi-forge-nixos-ao-rpi4', expected 'pi-forge-nixos-emeet-rpi4'" "$other/testBuildFailure.log"
                grep -F 'pi-forge: no image identity' "$placeholder/testBuildFailure.log"
                touch $out
              '';
          # Building an ao image without the bundle must say what is missing.
          ao-host-placeholder =
            pkgs.runCommand "pi-forge-ao-host-placeholder"
              {
                failed = pkgs.testers.testBuildFailure (
                  import ./packages/ao-host.nix {
                    inherit pkgs;
                    ao-host = ./ao-host;
                  }
                );
              }
              ''
                grep -F 'pi-forge: no AO host bundle' "$failed/testBuildFailure.log"
                touch $out
              '';
        };
    };
}

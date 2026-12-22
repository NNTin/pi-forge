# The NNTin AO host bundle, unpacked: /opt/ao-host on the ao images.
# ao-host is the flake input of that name. It is checked when the bundle is
# built, not when it is evaluated, so the configurations evaluate without it.
{ pkgs, ao-host }:
pkgs.runCommand "pi-forge-ao-host" { } ''
  archive=${ao-host}/ao-host-linux-arm64.tar.gz
  revision=${ao-host}/ao-revision
  if [[ ! -f $archive || ! -f $revision ]]; then
    echo "pi-forge: no AO host bundle. An ao image cannot be built with the placeholder in os/nixos/ao-host." >&2
    echo "Add --override-input ao-host path:DIR, where DIR holds ao-host-linux-arm64.tar.gz and" >&2
    echo "ao-revision from the ao job of .github/workflows/images.yml." >&2
    exit 1
  fi
  mkdir $out
  tar -xzf "$archive" -C $out
  install -m 644 "$revision" $out/REVISION
''

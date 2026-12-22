# emeet-pixyd: upstream's pinned release with pi-forge's patch, whose header says
# why it exists and when to remove it. The build fails if the patch no longer
# applies. The version must equal patched_version in image/emeet-pixyd.pin.
{ emeet-pixyd, system }:
let
  upstream = emeet-pixyd.packages.${system}.emeet-pixyd;
in
(upstream.override { version = "v0.7.0+pi-forge.1"; }).overrideAttrs (old: {
  patches = (old.patches or [ ]) ++ [ ../patches/emeet-pixyd-stream-write-deadline.patch ];
})

# Placeholder for the AO host bundle

The flake input `ao-host` points here, so that every configuration evaluates
without the bundle. Building an `ao` image with this placeholder fails.

The **Build Raspberry Pi images** workflow replaces it with
`--override-input ao-host path:DIR`, where `DIR` holds the two files that its
`ao` job builds from the pinned NNTin/ao commit:

- `ao-host-linux-arm64.tar.gz`
- `ao-revision`

Do not commit a bundle here.

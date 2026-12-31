# Placeholder for the image identity

The flake input `image-identity` points here, so that every configuration
evaluates without it. Building an image with this placeholder fails: an image
must say which build it is (`/etc/pi-forge/image.json`, pi-forge#89).

The **Build Raspberry Pi images** workflow replaces it with
`--override-input image-identity path:DIR`, where `DIR` holds the `image.json`
that its build job writes with `shared/image_identity.py write`: the image's
name, the release tag (`v*` or `nightly`), the pi-forge commit and the build
time. Nothing of a device goes into it.

Do not commit an `image.json` here.

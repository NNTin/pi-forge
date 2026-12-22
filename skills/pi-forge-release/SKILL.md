---
name: pi-forge-release
description: Make a release of NNTin/pi-forge. Decide whether the changes since the last tag warrant one, confirm the pins (NNTin/ao, pi-gen, emeet-pixyd), the version and the commit with the maintainer, push the vX.Y.Z tag, watch the image build, verify the published prerelease against the GitHub API digests, replace the release notes and check the website. Use when the user asks to release pi-forge, cut or tag a new pi-forge version, publish new pi-forge images, write or fix pi-forge release notes, or check a pi-forge release.
---

# Releasing pi-forge

A pi-forge release is a GitHub prerelease of NNTin/pi-forge made by the image
workflow (`.github/workflows/images.yml`) when a `vX.Y.Z` tag is pushed. It
holds the Raspberry Pi OS AO and EMEET images, the four NixOS images, their two
Imager manifests, `SHA256SUMS` and `AO_REVISION`. The website then publishes
the combined Imager manifest.

The worked example is
[v0.3.0](https://github.com/NNTin/pi-forge/releases/tag/v0.3.0)
([build run](https://github.com/NNTin/pi-forge/actions/runs/51029924039),
[Pages run](https://github.com/NNTin/pi-forge/actions/runs/51036315994)),
made by hand with these steps ([pi-forge#24](https://github.com/NNTin/pi-forge/issues/24)).

Run everything from a pi-forge checkout with `gh` logged in with push access to
NNTin/pi-forge. `<skill>` below is this skill's directory. The scripts in
`<skill>/scripts/` need bash, git, jq and curl, and only read from GitHub. The
two steps that change GitHub, pushing the tag and replacing the notes, are the
manual commands in steps 6 and 9.

Show every time to the user in Europe/Berlin (the scripts do; for other
timestamps use `TZ=Europe/Berlin date -d <UTC time>`).

## Rules

- **Release only when an image changed.** A change counts as an image change
  if it changes what users flash or what Imager shows for pi-forge entries:
  image contents, the builds, the pins and the Imager manifests. #23 (manifest
  `capabilities`) counted as an image change. Changes that affect no release
  asset (CI/CD, GitHub Pages, the website, agent skills, docs) never justify a
  release by themselves; they go under **Misc** in the notes. If nothing
  qualifies, stop and report that no release is warranted.
- **Releases are prereleases** until the images are tested on hardware. The
  workflow already creates them as prereleases; do not change that.
- **Version:** semver tags `vX.Y.Z` (v0.3.0 followed v0.2.1).
- **Never** delete or move a tag or release, never re-run the publish job, and
  never change the workflows as part of a release. On any failure, stop and
  report (see [Failures](#failures)).

## Stop and ask: exactly two things

Ask the maintainer, and wait for the answer, about these and nothing else. Ask
both in one message when you can.

1. **The pins, keep or bump, at every release**, each with its upstream
   comparison from `<skill>/scripts/pins` (step 3):
   - NNTin/ao: `ref:` under `repository: NNTin/ao` in `images.yml`, against
     NNTin/ao `main`;
   - pi-gen: `ref:` under `repository: RPi-Distro/pi-gen`, against its `arm64`
     branch;
   - emeet-pixyd: `version` in `image/emeet-pixyd.pin`, which must equal the
     version in `nixos/flake.nix`, against the latest emeet-pixyd release.

   For v0.3.0, AO `1746bc5` was kept although NNTin/ao `main` was one commit
   ahead. A bump is a change to the images: it goes through its own pull
   request, not this release. If the maintainer wants a bump, stop; start again
   from step 1 once it is merged.
2. **The version and the exact commit to release.** Propose the next version
   (before 1.0: a minor bump for new or removed images or features, a patch
   bump for fixes only) and the full SHA of `origin/main`'s head.

Everything else, including classifying the changes, tagging and pushing the
tag, editing the notes and the checks, is done without asking.

## Procedure

### 1. Update the checkout and find the previous tag

```sh
git fetch --tags origin
git tag -l 'v*' --sort=-v:refname | head -1      # previous tag, e.g. v0.2.1
```

### 2. List and classify the changes

```sh
<skill>/scripts/changes PREV_TAG origin/main
```

It lists the commits on `main` since `PREV_TAG` (squash-merged PRs), oldest
first, with the PR link and the paths each changed, and a hint from the paths
(`image` for `image/`, `nixos/` and `images.yml`). The hint is only a start:
read each PR (`gh pr view N`) and classify it by the rule above. A change to
`images.yml` that only touches CI (for example pull request triggers) is Misc;
a change outside those paths that changes an image or a manifest is an image
change. Note which PRs removed assets or images.

Exit status 3 means no change touched image paths. If, after reading the PRs,
no change qualifies, stop and report that no release is warranted, with the
list.

### 3. Compare the pins with upstream

```sh
<skill>/scripts/pins origin/main
```

It prints each pin, how far upstream is ahead (with the newer commits) and
whether the emeet-pixyd pin file and `nixos/flake.nix` agree. A mismatch
(exit 1) is a failure: stop and report.

### 4. Ask the maintainer

Ask the two questions above: the pins with the comparison from step 3, and the
version and commit. Include your classification from step 2 so the maintainer
sees why a release is warranted.

### 5. Preconditions

```sh
<skill>/scripts/preflight TAG COMMIT
```

It checks that `TAG` is semver and above every existing tag, that no tag and
no release (drafts included) exist for it on GitHub, and that `COMMIT` is the
head of `main` on GitHub and in the local `origin/main`. Every line must be
`ok`; otherwise stop and report. If `main` moved since the maintainer agreed,
ask again about the commit.

### 6. Tag and push the tag

```sh
git tag -a TAG -m "pi-forge TAG" COMMIT
git push origin refs/tags/TAG
```

Push nothing else. The push starts the image workflow.

### 7. Watch the build

```sh
gh run list --workflow images.yml --branch TAG --json databaseId,status,createdAt,url
gh run watch RUN_ID --exit-status --interval 60
```

The run may take a few seconds to appear. v0.3.0 took about 32 minutes for 9
jobs. The last job publishes the release with a generic body. If the run
fails, stop and report (see [Failures](#failures)).

### 8. Verify the release

```sh
<skill>/scripts/verify-release TAG COMMIT | tee /tmp/pi-forge-TAG-verify-before.txt
```

Use these fixed paths outside the repository (with `TAG` replaced, for example
`/tmp/pi-forge-v0.4.0-verify-before.txt`): step 9 compares against this file,
and shell variables do not carry over between commands.

It checks, without downloading the ~7.5 GB of images, that the release is a
published prerelease named `pi-forge TAG`, that the tag points at `COMMIT`, the
asset set (10 assets), that `SHA256SUMS` lists every other asset as
`<sha256>  <name>` with the asset's API digest, `AO_REVISION` against the
NNTin/ao pin, and that both manifests point at `releases/download/TAG/`, offer
`passwordless_sudo` and give each image's download size and
`image_download_sha256` equal to its API digest. Releases up to v0.3.0 are
checked in their older format (see [SHA256SUMS and download
hashes](#current-behaviour-worth-knowing)); the output says which format it
used. Any `FAIL`: stop and report.

### 9. Replace the release notes

Write the notes to `/tmp/pi-forge-TAG-notes.md` (outside the repository), in
the order of the [template](#release-notes). Check each line's summary against
its PR before publishing. Then:

```sh
gh release edit TAG --notes-file /tmp/pi-forge-TAG-notes.md
<skill>/scripts/verify-release TAG COMMIT > /tmp/pi-forge-TAG-verify-after.txt
diff /tmp/pi-forge-TAG-verify-before.txt /tmp/pi-forge-TAG-verify-after.txt
```

Pass no other option to `gh release edit`. The `diff` must print nothing (the
notes are not part of the output), so the assets and the prerelease flag did
not change. If it shows a difference, stop and report it.

This is the current flow: the workflow publishes with its generic body and the
notes are replaced afterwards. [pi-forge#27](https://github.com/NNTin/pi-forge/issues/27)
may move the notes into the repository or a draft; follow the workflow if it
changes.

### 10. Check the website

```sh
<skill>/scripts/site-check TAG
```

It shows the build run and the Pages runs since, and checks the Pages run that
deploys the release: the first `workflow_run` or `release` run since the build
started that was not skipped (see
[which trigger deploys](#current-behaviour-worth-knowing)). It counts skipped
`workflow_run` runs in a note; they come from pull request or
`workflow_dispatch` image runs and are normal. It then checks that the live
combined manifest (`https://nntin.xyz/pi-forge/imager/pi-forge-combined.rpi-imager-manifest`),
the old manifest URL (`.../imager/pi-forge.rpi-imager-manifest`) and the home
page show every image of `TAG`.

Pages starts when the image run completes and takes a few minutes. If it
reports no Pages run, a run that is still queued or in progress, or an old
version, wait and run it again. If the Pages run did not deploy (failure or
cancelled), stop and report.

### 11. Report

Report the release URL, the build and Pages runs (with Europe/Berlin times),
the verification result and the notes. Say that the images are prereleases that
still need hardware validation.

## Release notes

Keep them short, in this order. Leave out **Removed** or **Misc** when there is
nothing to list. Every item links its PR.

```markdown
## Image changes

- One line per image change ([#N](https://github.com/NNTin/pi-forge/pull/N)).

## Removed

- Removed images or assets ([#N](https://github.com/NNTin/pi-forge/pull/N)).

## Pinned revisions

- Release commit [`SHORT`](https://github.com/NNTin/pi-forge/commit/FULL_SHA)
- NNTin/ao [`SHORT`](https://github.com/NNTin/ao/commit/FULL_SHA)
- pi-gen [`SHORT`](https://github.com/RPi-Distro/pi-gen/commit/FULL_SHA)
- emeet-pixyd [`vX.Y.Z`](https://github.com/LarsArtmann/emeet-pixyd/releases/tag/vX.Y.Z)

## Misc (no image impact)

- One line per change without image impact ([#N](https://github.com/NNTin/pi-forge/pull/N)).

## Using the images

Verify SHA256SUMS before flashing. Open pi-forge.rpi-imager-manifest
for Raspberry Pi OS or pi-forge-nixos.rpi-imager-manifest for NixOS
in Raspberry Pi Imager, then select your board and image. Set the
hostname and credentials for each device. AO_REVISION records the
source revision used for the AO bundle.

These prerelease images still require hardware validation.
```

The last section is the flashing and verification text of the workflow's
default body, unchanged. Take the pinned revisions from `pins TAG` (the tagged
commit), not from memory. The default body also lists the images and has the
EMEET tip `ssh -L 8090:127.0.0.1:8090 user@pi`; the v0.3.0 notes dropped both,
and whether the template keeps them is open in
[pi-forge#27](https://github.com/NNTin/pi-forge/issues/27) (the web UI is
reached differently on the images, [pi-forge#19](https://github.com/NNTin/pi-forge/issues/19)).

The [v0.3.0 notes](https://github.com/NNTin/pi-forge/releases/tag/v0.3.0) are
an example.

## Failures

Stop and report: what failed, the run or job URL, and the state of the tag and
the release. Read the release state with
`gh release view TAG --json isDraft,isPrerelease,assets` (it also finds
drafts). Do not delete, move or recreate the tag or the release, do not re-run
any job, and do not edit the workflow. The maintainer decides.

What the maintainer needs to know, from
[pi-forge#27](https://github.com/NNTin/pi-forge/issues/27):

- If a build job failed, the publish job did not run and there is no release
  yet; only the tag exists.
- The publish job creates a draft, uploads the assets, then publishes it. While
  the release is still a **draft**, re-running the publish job uploads the
  assets again (`--clobber`) and publishes it.
- Once the release is **published**, re-running the publish job fails on
  purpose ("Release TAG is already published"). A published release cannot be
  published twice.

## Current behaviour worth knowing

- **Which trigger deploys a release**
  ([pi-forge#25](https://github.com/NNTin/pi-forge/issues/25)). The Pages
  workflow (`.github/workflows/pages.yml`) has both, and it depends on who
  publishes:
  - A tag release, published by the image workflow with `GITHUB_TOKEN`,
    deploys through `workflow_run`, when the image run for the tag push
    succeeds. Events caused by `GITHUB_TOKEN` start no other workflows, so
    `release: published` does not fire. v0.3.0 deployed this way.
  - A release published by hand with a personal token fires
    `release: published`, which deploys it. The trigger stays for that case.

  Image runs for pull requests or `workflow_dispatch` produce **skipped**
  `workflow_run` Pages runs; that is normal. Every Pages run, whatever started
  it, builds the newest published release. Editing the notes starts no Pages
  run, and none is needed: the site does not use the notes.
- **The official Raspberry Pi OS Lite entry changes on its own schedule**
  ([pi-forge#25](https://github.com/NNTin/pi-forge/issues/25)). The site fetches
  it from Raspberry Pi at every build (`site/build.py`) and a weekly cron in
  `pages.yml` refreshes it, independently of pi-forge releases, so a different
  Lite version on the site is not a release problem (v0.3.0 showed trixie
  2026-12-22). `site-check` only prints it.
- **SHA256SUMS and download hashes changed after v0.3.0**
  ([pi-forge#26](https://github.com/NNTin/pi-forge/issues/26)).
  `image/release-checksums.py` writes every `SHA256SUMS` line as
  `<sha256>  <name>`, `AO_REVISION` included, and the manifests give each
  image's `image_download_sha256`: the hash of the `.img.xz` as downloaded,
  so equal to the asset's API digest. Releases up to v0.3.0
  (`LAST_LEGACY_RELEASE` in `scripts/common.sh`, `site/build.py` likewise)
  have the older format: NixOS lines say `./name` (a plain `join` against the
  API digests reported 4 false mismatches for v0.3.0), `AO_REVISION` is not in
  `SHA256SUMS` and the manifests have no download hash. `verify-release`
  checks each release in its own format and prints notes for what v0.3.0
  lacks; a later release without any of the three fails.
  Imager 2.1.0 itself does not read `image_download_sha256` (it verifies the
  written image with `extract_sha256`); its `create_local_json.py
  --verify-checksums` compares local downloads with it.
- **Verify the images against the API digests instead of downloading them.**
  `gh api repos/NNTin/pi-forge/releases/tags/TAG` gives every asset a
  `digest` (`sha256:...`); comparing those with `SHA256SUMS` avoids
  downloading about 7.5 GB.
- **`gh ... --jq` takes a single expression.** Pipes inside it are fine, but
  it accepts no jq options (`--arg`, `-s`, `-r`; strings are already printed
  raw) and no second expression. For more, pipe the JSON into `jq`
  (`gh api ... | jq -r --arg t "$TAG" '...'`). `gh api --paginate` prints one
  array per page; combine them with `jq -s 'add'`.
- **Drafts are not found by tag.** `gh api .../releases/tags/TAG` returns 404
  for a draft; `gh release view TAG` and the release list show it.

When #25, #26 or #27 change this behaviour, update this skill and its scripts
in the same pull request.

## Scripts

All read-only against GitHub. Exit status 0 means all checks passed, 1 a check
failed, 2 a usage or lookup error.

- `preflight TAG COMMIT`: preconditions for step 5; prints the previous tag.
- `changes PREV_TAG [COMMIT]`: changes since the previous tag, with paths and a
  hint; local git only. Exit 3 when no change touches image paths.
- `pins [COMMIT]`: the pins and their upstream comparison.
- `verify-release TAG [COMMIT]`: checks a published release; deterministic
  output to diff before and after the notes edit. The expected asset list is
  `EXPECTED_ASSETS` in `scripts/common.sh`; a pull request that adds or removes
  release assets changes it too.
- `site-check TAG`: the Pages run that deployed `TAG`, live manifests and the
  home page.

## Tests

`bash <skill>/tests/run.sh` runs every script against a temporary git
repository and fake `gh` and `curl` (`tests/fake-bin/`) that serve the v0.3.0
data in `tests/fixtures/v0.3.0/` and refuse every call that could change
GitHub. No network.

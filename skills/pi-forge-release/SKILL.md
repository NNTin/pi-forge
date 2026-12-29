---
name: pi-forge-release
description: Make a release of NNTin/pi-forge. Decide whether the changes since the last tag warrant one, confirm the pins (NNTin/ao, pi-gen, emeet-pixyd), the version and the commit with the maintainer, write the release notes in releases/vX.Y.Z.md and merge them, push the vX.Y.Z tag, watch the image build, verify the published prerelease (assets against the GitHub API digests, body against the notes) and check the website. Use when the user asks to release pi-forge, cut or tag a new pi-forge version, publish new pi-forge images, write or fix pi-forge release notes, or check a pi-forge release.
---

# Releasing pi-forge

A pi-forge release is a GitHub prerelease of NNTin/pi-forge made by the image
workflow (`.github/workflows/images.yml`) when a `vX.Y.Z` tag is pushed. It
holds the Raspberry Pi OS AO and EMEET images, the four NixOS images, their two
Imager manifests, `SHA256SUMS` and `AO_REVISION`. Its body is composed from
`releases/TAG.md` at the tagged commit, which is merged before the tag is
pushed, followed by `releases/common.md`
([pi-forge#27](https://github.com/NNTin/pi-forge/issues/27)). The website then
publishes the combined Imager manifest and shows the feature table that the
tagged commit has in `site/features.json`
([pi-forge#28](https://github.com/NNTin/pi-forge/issues/28)).

The same workflow also keeps a rolling prerelease with the tag `nightly`,
built daily from the default branch's head
([pi-forge#41](https://github.com/NNTin/pi-forge/issues/41)). It is not a
release in the sense of this skill: it has no notes file, no version and no
website, and this procedure never makes, checks or touches it (see
[the nightly](#the-nightly-prerelease)).

The worked example is
[v0.3.0](https://github.com/NNTin/pi-forge/releases/tag/v0.3.0)
([build run](https://github.com/NNTin/pi-forge/actions/runs/51029924039),
[Pages run](https://github.com/NNTin/pi-forge/actions/runs/51036315994)),
made by hand with these steps ([pi-forge#24](https://github.com/NNTin/pi-forge/issues/24))
before the notes moved into the repository; its notes were edited in after
publishing. `releases/v0.3.0.md` holds them, as published, as an example of the
format.

Run everything from a pi-forge checkout with `gh` logged in with push access to
NNTin/pi-forge. `<skill>` below is this skill's directory. The scripts in
`<skill>/scripts/` need bash, git, jq, curl and python3, and only read from
GitHub. The two steps that change GitHub, the notes pull request and pushing
the tag, are the manual commands in steps 5 and 7.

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
- **The notes are merged before the tag.** The workflow publishes the body
  composed from `releases/TAG.md` at the tagged commit; a tag without that file
  fails before any image is built and gets no release. The notes are not edited
  after publishing, except to [correct them](#correcting-the-published-notes).
- **The feature table is merged before the tag, too.** The website reads
  `site/features.json` from the release's tag, never from `main`, so the file
  must describe the images of the release at the commit that is tagged.
  Whenever a release changes an image's features, the file is updated first, in
  a pull request of its own (step 2). A tag cannot get it afterwards: a wrong
  table stays on the website until the next release.
- **Never** delete or move a `v*` tag or release, never re-run a job, and
  never change the workflows as part of a release. On any failure, stop and
  report (see [Failures](#failures-and-recovery)).
- **`nightly` is the only tag that automation replaces.** The image workflow
  deletes and recreates the `nightly` release and tag on every nightly build.
  Do not create, move or delete it by hand either, and never use it as a
  release: it is not `vX.Y.Z`, and the scripts are for `vX.Y.Z` releases only.

## Stop and ask: exactly two things

Ask the maintainer, and wait for the answer, about these and nothing else. Ask
both in one message when you can.

1. **The pins, keep or bump, at every release**, each with its upstream
   comparison from `<skill>/scripts/pins` (step 3):
   - NNTin/ao: `ao.revision` in `shared/pins.json`, against NNTin/ao `main`;
   - pi-gen: `pi-gen.revision`, against its `arm64` branch;
   - emeet-pixyd: `emeet-pixyd.commit` of NNTin/emeet-pixyd, the fork both
     image families build, with its version label `emeet-pixyd.version`,
     against the fork's `master`. `os/nixos/flake.nix` and its `flake.lock`
     must name the same commit. The fork has no releases: pi-forge keeps the
     label ([pi-forge#69](https://github.com/NNTin/pi-forge/issues/69)).

   For v0.3.0, AO `1746bc5` was kept although NNTin/ao `main` was one commit
   ahead. A bump is a change to the images: it goes through its own pull
   request, not this release. If the maintainer wants a bump, stop; start again
   from step 1 once it is merged. An emeet-pixyd bump is a run of the **Pin
   emeet-pixyd** workflow (`.github/workflows/emeet-pixyd-pin.yml`), which
   opens that pull request; see README.md, "Updating the emeet-pixyd pin".
2. **The version and the exact commit to release.** Propose the next version
   (before 1.0: a minor bump for new or removed images or features, a patch
   bump for fixes only) and the full SHA of `origin/main`'s head, `BASE`. The
   commit that is tagged is the merge of the notes pull request on top of
   `BASE` (step 5), which adds only `releases/TAG.md`.

Everything else, including classifying the changes, writing the notes and
opening their pull request, tagging and pushing the tag, and the checks, is done
without asking. Show the maintainer the notes with the pull request.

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
(`image` for `os/`, `shared/`, `images.yml` and `build-os.yml`, and for
`image/` and `nixos/`, which held those files up to pi-forge#45). The hint is
only a start: read each PR (`gh pr view N`) and classify it by the rule above.
A change to `images.yml` or `build-os.yml` that only touches CI (for example
pull request triggers) is Misc;
a change outside those paths that changes an image or a manifest is an image
change. Note which PRs removed assets or images.

Exit status 3 means no change touched image paths. If, after reading the PRs,
no change qualifies, stop and report that no release is warranted, with the
list.

**Then check the feature table.** Compare `site/features.json` at
`origin/main` with every image change since `PREV_TAG`. The file holds the
table's columns (board and operating system), one group of rows per variant
(`base` for every image, then one per website group, with the image of each
column) and one cell per row and column: `✓` included by default, `○`
optional, chosen in Raspberry Pi Imager, `–` not available. It needs a change
when a release:

- adds a feature to an image or removes one: add or remove its row. Rows are
  only for features that an image ships;
- changes where or how a feature is available (for example from Imager's
  choice to always on, or to another operating system): change its cells;
- adds, removes or renames an image, a variant or a board: change the
  `images` of its group, or add or remove the group or the column.

Verify every cell you change against the code at `origin/main`, and for
Raspberry Pi OS against pi-gen at the pinned revision; do not copy it from a
pull request's description. The table makes no claim about hardware testing.
If the file needs a change, it is a change of its own: open a pull request
that changes it, with the source of each changed cell, run
`python3 -m unittest discover -s site -p 'test_*.py'`, and stop; start again
from step 1 once it is merged. It goes under **Misc** in the notes. The notes
pull request (step 5) cannot carry it, because it changes only
`releases/TAG.md`. If the file is right, say so with your classification in
step 4.

### 3. Compare the pins with upstream

```sh
<skill>/scripts/pins origin/main
```

It prints each pin, how far upstream is ahead (with the newer commits) and
whether `shared/pins.json` and `os/nixos/flake.nix` name the same emeet-pixyd
commit of NNTin/emeet-pixyd. A mismatch (exit 1) is a failure: stop and report.

`pins` reads any commit, also an old release such as `pins v0.3.0`: before
[pi-forge#46](https://github.com/NNTin/pi-forge/issues/46) the NNTin/ao and
pi-gen pins were the checkout `ref:` lines in `images.yml` and the emeet-pixyd
pin was `emeet-pixyd.pin`, in `os/raspios/` and before
[pi-forge#45](https://github.com/NNTin/pi-forge/issues/45) in `image/`, with
the flake in `nixos/`. Up to pi-forge#69 the emeet-pixyd pin was a
LarsArtmann/emeet-pixyd release (`emeet-pixyd.version` and
`emeet-pixyd.linux_arm64_sha256`), which `pins` compares with that
repository's latest release. The output names the files it read. A commit from
before the EMEET images has no emeet-pixyd pin; `pins` says so and does not
fail.

### 4. Ask the maintainer

Ask the two questions above: the pins with the comparison from step 3, and the
version and `BASE`. Include your classification from step 2 so the maintainer
sees why a release is warranted.

### 5. Write the release notes and merge them

On a branch from `BASE`, write `releases/TAG.md` in the format of
[Release notes](#release-notes), with the pinned revisions from `pins BASE`.
Check each line's summary against its PR.

```sh
git switch -c release-notes-TAG BASE
```

Then check the file as the workflow will (it must print
`releases/TAG.md is valid`) and open a pull request that changes only this
file:

```sh
python3 shared/release-notes.py check releases NNTin/pi-forge TAG "$(git rev-parse BASE)"
git add releases/TAG.md
git commit -m "docs: release notes for TAG"
git push -u origin release-notes-TAG
gh pr create --base main --title "docs: release notes for TAG" --body "Release notes for TAG, from BASE."
```

The pull request's CI checks every notes file too. It is reviewed and merged
like any other pull request; do not merge it yourself unless the maintainer
asks. Its merge commit on `main` is `COMMIT`, the commit to tag.

### 6. Preconditions

```sh
git fetch origin
git diff --name-only BASE COMMIT
<skill>/scripts/preflight TAG COMMIT
```

The `git diff` must print only `releases/TAG.md`: anything else means `main`
moved since the maintainer agreed; ask again about the commit. `preflight`
checks that `TAG` is semver and above every existing tag, that no tag and no
release (drafts included) exist for it on GitHub, that `COMMIT` is the head of
`main` on GitHub and in the local `origin/main`, and that `releases/TAG.md` at
`COMMIT` is valid (checked by `shared/release-notes.py` of `COMMIT`, as the
workflow will) and links the NNTin/ao, pi-gen and emeet-pixyd pins of `COMMIT`
(emeet-pixyd: the NNTin/emeet-pixyd commit, with its label as the link text).
Every line must be `ok`; otherwise stop and report. A notes problem is fixed
with another pull request, then start this step again with its merge commit.

### 7. Tag and push the tag

```sh
git tag -a TAG -m "pi-forge TAG" COMMIT
git push origin refs/tags/TAG
```

Push nothing else. The push starts the image workflow.

### 8. Watch the build

```sh
gh run list --workflow images.yml --branch TAG --json databaseId,status,createdAt,url
gh run watch RUN_ID --exit-status --interval 60
```

The run may take a few seconds to appear. Its first job, "Check the release
notes", takes seconds; every build waits for it. Then "Build NNTin AO ARM64
bundle" builds the one bundle of both AO variants, and the jobs of each OS
follow, named "Raspberry Pi OS / ..." and "NixOS / ...": "Check", one
"Build (IMAGE, ...)" and one "Verify (IMAGE, ...)" per image, and "Package",
which writes the Imager manifest and the checksums of that OS
(`.github/workflows/build-os.yml`). The last job, "Publish Raspberry Pi OS
and NixOS prerelease", composes the body from the notes and publishes the
release. v0.3.0, built before these jobs existed, took about 32 minutes. If
the run fails, stop and report (see [Failures](#failures-and-recovery)).

### 9. Verify the release

```sh
<skill>/scripts/verify-release TAG COMMIT | tee /tmp/pi-forge-TAG-verify.txt
```

Use this fixed path outside the repository (with `TAG` replaced, for example
`/tmp/pi-forge-v0.4.0-verify.txt`): a [correction](#correcting-the-published-notes)
compares against it, and shell variables do not carry over between commands.

It checks, without downloading the ~7.5 GB of images, that the release is a
published prerelease named `pi-forge TAG`, that the tag points at `COMMIT`,
that the body equals the one the workflow composes from `releases/TAG.md` at
the tagged commit (it prints a diff if not), the asset set (10 assets), that
`SHA256SUMS` lists every other asset as
`<sha256>  <name>` with the asset's API digest, `AO_REVISION` against the
NNTin/ao pin, and that both manifests point at `releases/download/TAG/`, offer
`passwordless_sudo` and give each image's download size and
`image_download_sha256` equal to its API digest. Releases up to v0.3.0 are
checked in their older format (see [SHA256SUMS and download
hashes](#current-behaviour-worth-knowing)); the output says which format it
used. Releases up to v0.3.0 also had their notes edited by hand, so their body
is not compared (a `note` says so). Any `FAIL`: stop and report.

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
page show every image of `TAG`, and that the home page shows the feature
table of `site/features.json` at `TAG` in the local checkout, row for row:
each feature with its group and the symbol of each cell (no table if `TAG` has
no such file, as for releases up to v0.3.0). A difference is listed row by
row.

Pages starts when the image run completes and takes a few minutes. If it
reports no Pages run, a run that is still queued or in progress, or an old
version, wait and run it again. If the Pages run did not deploy (failure or
cancelled), stop and report.

### 11. Report

Report the release URL, the notes pull request, the build and Pages runs (with
Europe/Berlin times) and the verification result. Say that the images are
prereleases that still need hardware validation.

## Release notes

`releases/TAG.md` holds the part of the notes that is particular to a release.
The workflow publishes it followed by `releases/common.md`: the list of images,
the EMEET camera page tip (the SSH tunnel on both EMEET images, HTTPS on the
LAN on NixOS EMEET, [pi-forge#19](https://github.com/NNTin/pi-forge/issues/19)),
flashing and verification, and the hardware-validation line. Change
`common.md` in its own pull request when the images change (a test checks that
it names every image asset); never copy it into `TAG.md`.

Keep the notes short, in this order. Leave out **Removed** or **Misc** when
there is nothing to list. Every item links its PR.

```markdown
## Image changes

- One line per image change ([#N](https://github.com/NNTin/pi-forge/pull/N)).

## Removed

- Removed images or assets ([#N](https://github.com/NNTin/pi-forge/pull/N)).

## Pinned revisions

- NNTin/ao [`SHORT`](https://github.com/NNTin/ao/commit/FULL_SHA)
- pi-gen [`SHORT`](https://github.com/RPi-Distro/pi-gen/commit/FULL_SHA)
- emeet-pixyd [`LABEL`](https://github.com/NNTin/emeet-pixyd/commit/FULL_SHA)

## Misc (no image impact)

- One line per change without image impact ([#N](https://github.com/NNTin/pi-forge/pull/N)).
```

Take the pinned revisions from `pins BASE`, not from memory; `preflight`
checks the links against the pins of the release commit. The emeet-pixyd link
is the pinned commit of NNTin/emeet-pixyd with its label as the link text, such
as ``[`v0.7.0-721-g4a4352d`](https://github.com/NNTin/emeet-pixyd/commit/4a4352d5c989616d7f0adbeb929539ca438e7e8f)``;
`releases/v0.3.0.md` links an upstream release page, as the images of that
release used. The notes cannot name
the release commit, since they are part of it: the workflow adds
``- Release commit [`SHORT`](https://github.com/NNTin/pi-forge/commit/FULL_SHA)``
as the first pinned revision. (`releases/v0.3.0.md`, written after its tag,
names it itself; the script then adds nothing.)

`shared/release-notes.py` checks the file: it starts with a `##` heading, has
**Image changes** and **Pinned revisions** with at least one `- ` item each, no
empty or repeated section, no level-1 heading and none of the headings of
`common.md`. Other sections are allowed.
[v0.3.0](https://github.com/NNTin/pi-forge/releases/tag/v0.3.0) and
`releases/v0.3.0.md` are an example.

## Correcting the published notes

Only when the published body turns out wrong, for example a wrong summary or
link; not as a step of a normal release. Write the corrected body to a file,
starting from the published one, publish it and verify the release again:

```sh
gh release view TAG --json body --jq .body > /tmp/pi-forge-TAG-notes.md
```

Correct `/tmp/pi-forge-TAG-notes.md`; keep everything else as it is. Then:

```sh
gh release edit TAG --notes-file /tmp/pi-forge-TAG-notes.md
<skill>/scripts/verify-release TAG COMMIT --body /tmp/pi-forge-TAG-notes.md > /tmp/pi-forge-TAG-verify-after.txt
diff /tmp/pi-forge-TAG-verify.txt /tmp/pi-forge-TAG-verify-after.txt
```

Pass no other option to `gh release edit`. `verify-release` must pass. The
`diff` (against the output saved in step 9) must show only the body check (and,
if step 9 failed on the body, its diff lines and the summary line), so the
assets and the prerelease flag did not change. Otherwise stop and report. Then
make the same correction in `releases/TAG.md` with a pull request, so the
repository has the published notes; `verify-release` keeps composing from the
tagged commit, so pass `--body` to verify this release later.

## Failures and recovery

Stop and report: what failed, the run or job URL, and the state of the tag and
the release. Read the release state with
`gh release view TAG --json isDraft,isPrerelease,assets` (it also finds
drafts). Do not delete, move or recreate the tag or the release, do not re-run
any job, and do not edit the workflow. The maintainer decides; the run is at
the tagged commit, so a re-run uses the same notes and pins.

What the maintainer needs to know, by where the run stopped
([pi-forge#27](https://github.com/NNTin/pi-forge/issues/27)):

- **"Check the release notes" failed** (no or invalid `releases/TAG.md` at the
  tagged commit): no image was built and there is no release. Re-running cannot
  help, because the notes must be part of the tagged commit and the tag is never
  moved. The tag stays without a release; the way forward is the next version,
  with its notes merged first. `preflight` catches this before tagging.
- **A check, build, verify or package job failed:** the publish job did not
  run and there is no release yet; only the tag exists. Re-running the failed
  jobs starts them again
  (for example after the NixOS first-boot hang,
  [pi-forge#31](https://github.com/NNTin/pi-forge/issues/31)).
- **The publish job failed and there is no release** (`gh release view TAG`
  finds none): it failed before creating the draft, for example while verifying
  or composing. Re-running it creates the release.
- **The release is still a draft** (`isDraft` true): the publish job failed
  after creating it, while uploading or publishing. Re-running the publish job
  uploads all assets again (`--clobber`), sets the composed body and publishes
  it. Then verify it (step 9).
- **The release is published** (`isDraft` false): re-running the publish job
  fails on purpose ("Release TAG is already published") and changes nothing; a
  published release cannot be published twice. Run `verify-release`. If only
  the body is wrong, [correct the notes](#correcting-the-published-notes). If an
  asset is wrong, the release stays as it is (people may have downloaded it);
  the fix is a new version.

After a re-run publishes the release, check the website (step 10); if no Pages
run deployed it, the maintainer can start the Pages workflow by hand
(`workflow_dispatch`).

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

  Image runs for pull requests, `workflow_dispatch` or the nightly schedule
  produce **skipped** `workflow_run` Pages runs; that is normal. Every Pages run, whatever started
  it, builds the newest published release. Merging the notes pull request
  starts one (a push to `main`) that still shows the previous release; that is
  normal and publishes nothing new. Correcting the notes starts no Pages run,
  and none is needed: the site does not use the notes.
- **The feature table comes from the tag**
  ([pi-forge#28](https://github.com/NNTin/pi-forge/issues/28)).
  `site/build.py` reads `site/features.json` at the tag of the release it
  shows and fails the build if the file does not fit that release: a cell that
  is missing or not `✓`, `○` or `–`, a published variant without a group, or
  an image that the release does not publish. A tag without the file gets no
  table; v0.3.0 has none, so the table first appears with the release after
  it. A change to the file on `main` shows on the website only with the next
  release.
- **The official Raspberry Pi OS Lite entry changes on its own schedule**
  ([pi-forge#25](https://github.com/NNTin/pi-forge/issues/25)). The site fetches
  it from Raspberry Pi at every build (`site/build.py`) and a weekly cron in
  `pages.yml` refreshes it, independently of pi-forge releases, so a different
  Lite version on the site is not a release problem (v0.3.0 showed trixie
  2026-12-22). `site-check` only prints it.
- **SHA256SUMS and download hashes changed after v0.3.0**
  ([pi-forge#26](https://github.com/NNTin/pi-forge/issues/26)).
  `shared/release-checksums.py` writes every `SHA256SUMS` line as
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

- **The nightly prerelease** (see [below](#the-nightly-prerelease)) is newer
  than every release. `gh release list` shows it; the GitHub "Latest" badge,
  the website and the scripts never pick it.

When the workflow's behaviour changes (as in #25, #26, #27 and #41), or the
pins move (as in #45 and #46), update this skill and its scripts in the same
pull request.

## The nightly prerelease

A scheduled run of the image workflow (daily) or a `workflow_dispatch` with
`nightly` ticked builds every image of the default branch's head, the
default branch being looked up at run time. Only a run on the default branch
publishes. When every image has been built, verified and packaged, the
`release` job
uploads the assets to a draft (`nightly-draft-RUN_ID`), then deletes the
previous `nightly` release and tag and publishes the draft as the `nightly`
prerelease of that commit, titled `pi-forge nightly`, never Latest. A failed
run publishes nothing and leaves the previous nightly as it is; a draft it
left is removed by the next run. A run for the commit the published nightly
already has builds nothing and succeeds. Nightly runs of a branch queue one
behind another.

Its body is composed by `shared/release-notes.py nightly`, without a notes
file: the source commit and build date, that the build is untested and
unversioned, the commits since the newest published `v*` release, then
`releases/common.md`. Its assets are those of a release (`EXPECTED_ASSETS`),
with manifest URLs under `releases/download/nightly/`.

For a release, ignore it: `preflight` and `changes` read only `vX.Y.Z` tags,
and the website builds the newest `v*` release. `verify-release` and
`site-check` are for `vX.Y.Z` releases; do not run them on `nightly` (it has
no notes file to compare and the website does not show it). A nightly that
failed or looks wrong is reported to the maintainer, not repaired by hand.

## Scripts

All read-only against GitHub. Exit status 0 means all checks passed, 1 a check
failed, 2 a usage or lookup error.

- `preflight TAG COMMIT`: preconditions for step 6, the notes at `COMMIT`
  included; prints the previous tag. `COMMIT` must be the head of `main`, so
  it always has `shared/release-notes.py`; for an older commit that lacks the
  script, `preflight` reports that instead of checking notes.
- `changes PREV_TAG [COMMIT]`: changes since the previous tag, with paths and a
  hint; local git only. Exit 3 when no change touches image paths.
- `pins [COMMIT]`: the pins and their upstream comparison, for any commit:
  from `shared/pins.json`, or from `images.yml` and `emeet-pixyd.pin` for a
  commit from before pi-forge#46 (`scripts/common.sh` lists the places).
- `verify-release TAG [COMMIT] [--body FILE]`: checks a published release,
  its body against the notes composed at the tagged commit, or against `FILE`
  after a correction; deterministic output to diff before and after a
  correction. It reads the NNTin/ao pin of the tagged commit as `pins` does,
  so it also checks v0.3.0 and older releases. The expected asset list is
  `EXPECTED_ASSETS` in `scripts/common.sh`; a pull request that adds or removes
  release assets changes it too.
- `site-check TAG`: the Pages run that deployed `TAG`, live manifests and the
  home page with its feature table.

## Tests

`bash <skill>/tests/run.sh` runs every script against a temporary git
repository and fake `gh` and `curl` (`tests/fake-bin/`) that serve the v0.3.0
data in `tests/fixtures/v0.3.0/` and refuse every call that could change
GitHub. The repository has the pins where pi-forge had them at each time
(`image/` and `nixos/` at v0.3.0, then `os/`, then `shared/pins.json`), and
`pins` is tested on each. It also runs step 9 and the correction as written
here. No network.
The notes script and the workflow steps that use it are tested in
`shared/test_release_notes.py`.

# Bumping the pinned KiCad container image

Every KiCad-dependent CI job in `.github/workflows/ci.yml` runs inside (or
`docker run`s) a container pinned by digest at the workflow level:

```yaml
env:
  KICAD_IMAGE: kicad/kicad@sha256:<digest>
  KICAD_CI_IMAGE: ghcr.io/2amlogic/kicad-tools-ci@sha256:<digest>
```

`KICAD_IMAGE` is the **single source of truth** for the upstream pin (#5682).
It exists because Docker Hub republished the floating `kicad/kicad:10.0` tag
from KiCad 10.0.5 to 10.0.6 on 2026-09-22 with no repo-visible signal,
silently changing measured native behaviour and — because the native
mask-to-copper gate is not `continue-on-error` — skipping every later step of
the `Test` job (#5678). A digest pin makes the next tag move an announced,
reviewable event instead.

`KICAD_CI_IMAGE` is the **derived CI image** (issue #11384): that same
`kicad/kicad` image plus everything the container jobs used to install per
job — the apt packages, a version-pinned uv and the checksum-verified
actionlint — built from `docker/ci/Dockerfile` and published to GHCR by
`.github/workflows/ci-image.yml`. It is a second digest, not a second copy of
the first: `kicad_pin` checks live that the derived image is `FROM` the
`KICAD_IMAGE` digest (see "Adoption: the `kicad_pin` bridge" below), so the
two cannot silently disagree.

How each value reaches its consumers:

- The 13 container jobs use `image: ${{ needs.kicad_pin.outputs.image }}`.
  GitHub does not allow the `env` context in `jobs.<job_id>.container.image`
  (only `github`, `inputs`, `matrix`, `needs`, `strategy`, `vars`), so the
  tiny `kicad_pin` bridge job republishes `KICAD_CI_IMAGE` into the `needs`
  context. Do not "simplify" this back to `${{ env.KICAD_CI_IMAGE }}` at the
  `image:` lines — it fails workflow parsing. The package is public, so the
  jobs declare no `container.credentials` and a fork PR pulls it with no
  secret.
- The `routed-pcb-drc-check` job's `docker run` step uses `"$KICAD_IMAGE"`
  (workflow env is inherited by every step's shell): it is not a container
  job, and `scripts/ci/run_native_routed_drc.sh` installs its own uv inside
  whatever image it is given, so it stays on the upstream image.
- `scripts/ci/run_observed.py` records `configured_image` from the same
  `KICAD_IMAGE` env var, so the observer's identity metadata cannot drift
  from the workflow.

- kct's own Docker fallback (`KCT_KICAD_DOCKER=1`, issue #6962) defaults to
  the same digest: `kicad_tools.cli.kicad_toolchain.pinned_kicad_image()`
  reads `KICAD_IMAGE` from `ci.yml` when run from a checkout. Its packaged
  mirror `PINNED_KICAD_IMAGE` (used from an installed wheel) is held equal to
  the workflow value by `tests/test_kicad_toolchain_6962.py`. Those consumers
  locate the pin by the `KICAD_IMAGE:` line and ignore `KICAD_CI_IMAGE` (a
  different key), so the upstream line keeps its exact spelling.

- The derived CI image (`docker/ci/Dockerfile`, issue #11383) is `FROM` that
  value. Its `ARG KICAD_IMAGE` default is a mirror held equal to the workflow
  value by `tests/test_ci_image_workflow.py`, and `.github/workflows/ci-image.yml`
  passes the `ci.yml` value explicitly on every build. See "The derived CI
  image" below.

Note: `scripts/check_fill_fragment_bonding_vs_native.py` carries its own
independent `KICAD_IMAGE` digest pin. That is deliberate (it predates this
one and is the pattern's precedent); it is NOT governed by the workflow value
and is bumped only when that script's own oracle is re-measured.

## The derived CI image

`docker/ci/Dockerfile` builds the image the KiCad container jobs run (stage 2
of #11377, issue #11384) instead of installing their prerequisites per job:
the pinned `kicad/kicad` image plus `ca-certificates curl git cmake
build-essential nodejs jq`, a version-pinned uv and the checksum-verified
actionlint 1.7.12. It is the single place that package list and those pins
live — `ci.yml` installs none of them per job any more, and
`tests/test_ci_image_workflow.py` fails if a container job starts again. It
ends as `USER kicad`, the base's default, so a consumer sees the same image
it would get from the base. Each container job keeps its `kicad-cli --version`
probe (so a missing kicad-cli still fails early and attributably) and its
pinned-library init ahead of every native run.

`.github/workflows/ci-image.yml` builds and publishes it as
`ghcr.io/2amlogic/kicad-tools-ci:<base12>-<recipe12>`: the first 12 hex
characters of the base digest, and of `sha256(docker/ci/Dockerfile)`. The tag
is derived from the content, so the same base + recipe always maps to the same
tag, anyone can compute the tag for a given pin + recipe without listing the
registry, and nothing floats. The image carries the full values as labels:
`org.opencontainers.image.base.digest` (the `sha256:...` half of the pin) and
`io.github.2amlogic.kicad-tools.recipe-sha256`. The Dockerfile refuses to
build without a recipe hash. `ci.yml` never references the tag: it pins the
published image by digest (`KICAD_CI_IMAGE`), which cannot be pushed again
under the same name.

Who may push what is pinned by `tests/test_ci_image_workflow.py`:

- A **pull request** touching the Dockerfile, the workflow or `ci.yml` runs the
  `build` job only: it builds the image and never pushes. That job holds
  `contents: read` and never logs in to GHCR, so a fork PR cannot publish.
- A **push to `main`** (same path filter), or a **`workflow_dispatch` on
  `main`**, runs `publish`: the one job granted `packages: write`. Its gate
  excludes `pull_request` and every ref but `main`, so a PR run never mints a
  write token. `pull_request_target` is not a trigger. `publish` skips the
  build when the content tag already exists, which is what happens on most
  `ci.yml` edits, and then verifies what the registry holds against the inputs.
- The `meta` job reads the pin from `ci.yml`; neither the workflow nor the
  Dockerfile's `FROM` carries a second copy of the digest.

### Adoption: the `kicad_pin` bridge

`ci.yml` adopts a published image through one line, `env.KICAD_CI_IMAGE`. The
`kicad_pin` job republishes that value into the `needs` context the 13
container jobs run on, and — before any of them pulls a layer — checks that
the image really is built from the pin:

- It fetches an **anonymous** GHCR pull token, the manifest by the pinned
  digest and the manifest's config blob with `curl` and `jq`: three small
  metadata requests, no `docker pull` of the multi-GB layers and no
  credential (the package is public, exactly as the container jobs pull it).
- It fails closed — the job, and with it every container job — if any request
  errors, a body does not hash to the digest it was asked for, the
  `org.opencontainers.image.base.digest` label is missing, or that label is
  not the `sha256:...` half of `KICAD_IMAGE`. So a `KICAD_CI_IMAGE` that was
  published from a different KiCad than the workflow pins can never run a job.
- It logs `io.github.2amlogic.kicad-tools.recipe-sha256` and compares it with
  `sha256(docker/ci/Dockerfile)` of the commit being run, but never enforces
  that comparison: a recipe-only PR legitimately runs on the previous image
  until its merge publishes the new one ("Publish, then adopt" below).
- The step is gated on `steps.green.outputs.skip != 'true'`, like the
  container jobs, so a skipped hourly run pays no network cost.

`tests/test_ci_image_workflow.py` executes that step's script against a
loopback registry (matching and mismatched base digest, missing label, HTTP
error, a body that does not hash to its digest, and the three recipe
outcomes), and pins the wiring: `KICAD_IMAGE` stays the single
`kicad/kicad` literal, `KICAD_CI_IMAGE` is a digest reference that appears
once, every container job consumes the bridge output and declares no
`credentials`.

### Publish, then adopt

Stage 1 (#11383) published the image and changed no consumer; stage 2
(#11384) adopted it by giving `ci.yml` the `KICAD_CI_IMAGE` line. Every later
change to the image follows the same order — **publish first, verify the
published digest, adopt second** — never the other way round, because a
consumer pointed at a digest that does not exist yet fails every job at
`Initialize containers` (and now fails `kicad_pin` first, with a clearer
message).

**The first image.**

1. Merge the PR that adds the Dockerfile and the workflow. The push to `main`
   runs `publish`, which creates the package `2amlogic/kicad-tools-ci`. GHCR
   creates it **private**.
2. A maintainer makes the package public, once: the organization's Packages
   page, `kicad-tools-ci`, "Package settings", "Change visibility" → Public.
   The workflow cannot do this; its token has no permission to. Until it is
   done, `kicad_pin`'s anonymous token request is refused and the base-digest
   check fails closed ("is the package public?").
3. Until then, nothing else is needed — the image content does not change with
   visibility. If the first `publish` run failed (GHCR outage, a recipe
   problem), fix and dispatch `CI image` on `main` by hand; it skips the build
   once the tag exists.
4. Verify anonymously, with no registry credentials, and record the output in
   the adoption PR:

   ```bash
   # The tag, computed the way the meta job computes it:
   base="$(sed -nE 's|^[[:space:]]*KICAD_IMAGE:[[:space:]]*(kicad/kicad@sha256:[0-9a-f]{64})[[:space:]]*$|\1|p' .github/workflows/ci.yml)"
   recipe="$(sha256sum docker/ci/Dockerfile | cut -d' ' -f1)"
   tag="${base#*@sha256:}"; tag="${tag:0:12}-${recipe:0:12}"
   # Anonymous manifest fetch: succeeds only once the package is public.
   docker buildx imagetools inspect "ghcr.io/2amlogic/kicad-tools-ci:${tag}"
   ```

5. Pull **by the digest that fetch reports** and record the tool versions in
   the image. The `publish` job's step summary holds the same three lines from
   the run that pushed; re-running them from a clean machine is the check that
   the pull works without credentials:

   ```bash
   ref="ghcr.io/2amlogic/kicad-tools-ci@sha256:<digest from step 4>"
   docker run --rm "$ref" kicad-cli --version      # 10.0.6
   docker run --rm "$ref" uv --version             # uv 0.13.5 (...)
   docker run --rm "$ref" actionlint -version      # 1.7.12
   docker inspect --format '{{json .Config.Labels}}' "$ref"   # base.digest, recipe-sha256
   ```

   Check that `org.opencontainers.image.base.digest` is the `ci.yml` digest
   and `io.github.2amlogic.kicad-tools.recipe-sha256` is the `recipe` from
   step 4 before anything adopts the digest. `kicad_pin` makes the first of
   these two checks on every CI run; it makes the second one visible in its
   log.

6. Adopt: set `KICAD_CI_IMAGE` in `ci.yml` to that `image@sha256:<digest>`
   reference — the digest, never the content tag. Stage 2 (#11384) did this
   for the first image; every later adoption is one of the two sequences
   below.

**A KiCad pin bump (`KICAD_IMAGE` moves).** The base-digest check makes this
a strictly ordered sequence: a derived image built from the new pin cannot
exist until it is published, `ci-image.yml` publishes only from `main`, and
`kicad_pin` refuses to run the container jobs on an image that is not built
from the pinned KiCad.

1. Open the bump PR with `ci.yml`'s `KICAD_IMAGE`, the Dockerfile's two ARG
   defaults and the toolchain constants (steps 2–4 of the bump procedure), and
   leave `KICAD_CI_IMAGE` on the previous digest. Expected: the PR's
   `ci-image.yml` build goes green — the first gate that the new base carries
   everything the recipe installs — while its `ci.yml` run fails at
   `kicad_pin` with "is built from <old digest>, but KICAD_IMAGE pins <new>".
   That is the check working, not a reason to widen it: without it the PR's
   native gates would silently re-run on the previous KiCad.
2. Publish the image for the new pin **before** merging, so the PR's own run
   can be the evidence for step 5 of the bump procedure. A maintainer builds
   and pushes it the way `publish` does (same platform, no attestation
   manifest, the three build arguments `meta` computes, the content tag), and
   records the digest the registry reports:
   ```bash
   base="$(sed -nE 's|^[[:space:]]*KICAD_IMAGE:[[:space:]]*(kicad/kicad@sha256:[0-9a-f]{64})[[:space:]]*$|\1|p' .github/workflows/ci.yml)"
   recipe="$(sha256sum docker/ci/Dockerfile | cut -d' ' -f1)"
   tag="${base#*@sha256:}"; tag="${tag:0:12}-${recipe:0:12}"
   docker buildx build --platform linux/amd64 --provenance=false --push \
     -t "ghcr.io/2amlogic/kicad-tools-ci:${tag}" \
     --build-arg "KICAD_IMAGE=${base}" --build-arg "BASE_DIGEST=${base#*@}" \
     --build-arg "RECIPE_SHA256=${recipe}" docker/ci
   docker buildx imagetools inspect "ghcr.io/2amlogic/kicad-tools-ci:${tag}" \
     --format '{{.Manifest.Digest}}'
   ```
   Push `KICAD_CI_IMAGE` to that `image@sha256:<digest>` in the same PR; its
   `ci.yml` run then goes green with the native gates on the new KiCad, and
   `kicad_pin`'s log is the live check that the image is built from the new
   pin.
3. On merge, the push to `main` runs `publish`, which finds the content tag
   already there, skips the build and verifies the registry holds an image
   whose labels match the inputs. An old tag stays in the registry untouched,
   so a consumer can be rolled back by pointing `KICAD_CI_IMAGE` at the
   previous digest.

**A recipe change (the Dockerfile moves, the pin does not).**

1. The PR touches just `docker/ci/Dockerfile`. Leave `KICAD_CI_IMAGE` alone.
2. The PR's own run builds the image on a fresh runner and nothing more; let
   it go green before requesting review. Its `ci.yml` run stays green too: the
   previous image is built from the same pin, and `kicad_pin` logs the recipe
   mismatch (`::notice::the image was built from recipe ...`) without failing.
3. On merge, the push to `main` publishes the new content tag and its step
   summary records the three tool versions against the new digest.
4. Only then open the adoption PR that moves `KICAD_CI_IMAGE` to the new
   digest, with the step summary and the anonymous fetch from "The first
   image" step 4 attached. Until it merges, the container jobs keep running
   on the previous image: nothing in `ci.yml` consumes the new tag implicitly.

The `kicad/kicad` manifest list carries `linux/amd64` only (2026-12-01), and
the workflow builds for that platform explicitly; do not add a second platform
to the Dockerfile's installs without re-qualifying the native gates under it.

## Bump procedure

A version bump is a **reviewable PR** that does all of the following in the
same change:

1. **Resolve the new digest** from the tag you want to move to, and confirm
   the version it actually is before touching the workflow:

   ```bash
   docker manifest inspect kicad/kicad:<tag>   # sanity: the tag exists
   docker run --rm kicad/kicad:<tag> kicad-cli --version
   ```

   Compare against
   `https://registry-1.docker.io/v2/kicad/kicad/manifests/<tag>`'s
   `Docker-Content-Digest` header if you need the canonical tag→digest
   mapping without a local Docker daemon.

2. **Update the single `KICAD_IMAGE` env value** in
   `.github/workflows/ci.yml`. It is the workflow's only `KICAD_IMAGE:` line
   (`kicad_toolchain`, `ci-image.yml` and the nightly workflows each require
   exactly one) and its only `kicad/kicad` digest literal; do not add another
   of either. In the same change, update the two mirrors of it in
   `docker/ci/Dockerfile`: the `ARG KICAD_IMAGE` default and the `ARG
   BASE_DIGEST` default (`sha256:<digest>`, the half after `@`).
   `tests/test_ci_image_workflow.py` fails while they disagree. The bump PR's
   own run builds the derived image; publishing follows on merge ("The derived
   CI image" below), and `KICAD_CI_IMAGE` — the separate digest of the derived
   image the container jobs run on — moves per "A KiCad pin bump" there.

3. **Update `QUALIFIED_NATIVE_VERSIONS`** in
   `src/kicad_tools/validate/mask_copper_geometry.py` so the new KiCad
   version is admitted by the native mask-to-copper gate. The constant is a
   tuple of `kicad-cli` version strings (e.g. `("10.0.5", "10.0.6")`); add
   the new version only after step 5's gates pass against the new image.

4. **Update the evidence toolchain** in
   `src/kicad_tools/cli/kicad_toolchain.py`: `PINNED_KICAD_IMAGE` (the
   wheel mirror of the digest) and `PINNED_KICAD_VERSION` (the image's
   `kicad-cli --version`; evidence producers refuse any other release). If the
   image's stock tables changed, refresh the pinned copies and commit them:

   ```bash
   docker run --rm --platform linux/amd64 -v "$PWD/src/kicad_tools/data/kicad-config/10.0:/out" \
     --entrypoint sh kicad/kicad@sha256:<digest> \
     -c 'cp /usr/share/kicad/template/fp-lib-table /usr/share/kicad/template/sym-lib-table /out/'
   ```

   Then regenerate any committed native evidence whose `kicad_version`
   changed, through the new image.

5. **Re-run the native gates against the new image** — this is what the PR's
   own CI run provides as reviewable evidence, so push the branch and let it
   go green before requesting review. The container jobs run the derived
   image, so this evidence exists only once `KICAD_CI_IMAGE` points at an
   image built from the new pin: until then `kicad_pin` fails the run on
   purpose ("A KiCad pin bump" above, step 2).

   - native mask-to-copper (`Test` job's `mask-copper` observed group),
   - native zone acceptance (`Run native zone acceptance`),
   - native physical-stitch acceptance (`Run native physical-stitch
     acceptance`),
   - fill-fragment bonding (`scripts/check_fill_fragment_bonding_vs_native.py`
     — its oracle must be re-measured under the new image before its own pin
     moves; file a separate PR for that if the measurements differ).

6. **Link the evidence** in the PR body: the digest resolution output, the
   `kicad-cli --version` output, and the green native-gate jobs.

Treat any gate failure under the new image as a behaviour change to
investigate (as in #5678/#5683, where 10.0.6 was measured byte-identical to
10.0.5 for everything the native gates check and then admitted) — never as a
reason to widen a tolerance quietly.

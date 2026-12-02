# Bumping the pinned KiCad container image

Every KiCad-dependent CI job in `.github/workflows/ci.yml` runs inside (or
`docker run`s) the container pinned by the workflow-level `env:` value:

```yaml
env:
  KICAD_IMAGE: kicad/kicad@sha256:<digest>
```

That one line is the **single source of truth** for the pin (#5682). It exists
because Docker Hub republished the floating `kicad/kicad:10.0` tag from
KiCad 10.0.5 to 10.0.6 on 2026-09-22 with no repo-visible signal, silently
changing measured native behaviour and — because the native mask-to-copper
gate is not `continue-on-error` — skipping every later step of the `Test` job
(#5678). A digest pin makes the next tag move an announced, reviewable event
instead.

How the value reaches each consumer:

- The 12 container jobs use `image: ${{ needs.kicad_pin.outputs.image }}`.
  GitHub does not allow the `env` context in `jobs.<job_id>.container.image`
  (only `github`, `inputs`, `matrix`, `needs`, `strategy`, `vars`), so the
  tiny `kicad_pin` bridge job republishes the env value into the `needs`
  context. Do not "simplify" this back to `${{ env.KICAD_IMAGE }}` at the
  `image:` lines — it fails workflow parsing.
- The `routed-pcb-drc-check` job's `docker run` step uses `"$KICAD_IMAGE"`
  (workflow env is inherited by every step's shell).
- `scripts/ci/run_observed.py` records `configured_image` from the same env
  var, so the observer's identity metadata cannot drift from the workflow.

- kct's own Docker fallback (`KCT_KICAD_DOCKER=1`, issue #6962) defaults to
  the same digest: `kicad_tools.cli.kicad_toolchain.pinned_kicad_image()`
  reads `KICAD_IMAGE` from `ci.yml` when run from a checkout. Its packaged
  mirror `PINNED_KICAD_IMAGE` (used from an installed wheel) is held equal to
  the workflow value by `tests/test_kicad_toolchain_6962.py`.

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

`docker/ci/Dockerfile` builds the image the KiCad container jobs are meant to
run instead of installing their prerequisites per job (issue #11377): the
pinned `kicad/kicad` image plus `ca-certificates curl git cmake build-essential
nodejs jq`, a version-pinned uv and the checksum-verified actionlint 1.7.12 that
`ci.yml`'s `Test` job installs today. It ends as `USER kicad`, the base's
default, so a consumer sees the same image it would get from the base.

`.github/workflows/ci-image.yml` builds and publishes it as
`ghcr.io/2amlogic/kicad-tools-ci:<base12>-<recipe12>`: the first 12 hex
characters of the base digest, and of `sha256(docker/ci/Dockerfile)`. The tag
is derived from the content, so the same base + recipe always maps to the same
tag, anyone can compute the tag for a given pin + recipe without listing the
registry, and nothing floats. The image carries the full values as labels:
`org.opencontainers.image.base.digest` (the `sha256:...` half of the pin) and
`io.github.2amlogic.kicad-tools.recipe-sha256`. The Dockerfile refuses to
build without a recipe hash.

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

### Publish, then adopt

Stage 1 (#11383) publishes and changes no consumer. Nothing in `ci.yml` uses
the image until an adoption PR (stage 2) points the `kicad_pin` bridge at a
published digest. The order is always **publish first, verify the published
digest, adopt second** — never the other way round, because a consumer pointed
at a digest that does not exist yet fails every job at `Initialize containers`.

**The first image.**

1. Merge the PR that adds the Dockerfile and the workflow. The push to `main`
   runs `publish`, which creates the package `2amlogic/kicad-tools-ci`. GHCR
   creates it **private**.
2. A maintainer makes the package public, once: the organization's Packages
   page, `kicad-tools-ci`, "Package settings", "Change visibility" → Public.
   The workflow cannot do this; its token has no permission to.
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
   step 4 before anything adopts the digest.

**A pin bump, or any recipe change.**

1. In the bump PR, update `ci.yml`'s `KICAD_IMAGE` and the Dockerfile's two
   ARG defaults together (step 2 of the bump procedure). A recipe-only change
   touches just the Dockerfile.
2. The PR's own run builds the image on a fresh runner and nothing more; let it
   go green before requesting review. This is the first gate that the new base
   still carries everything the image installs.
3. On merge, the push to `main` publishes the new content tag and its step
   summary records the three tool versions against the new digest. An old tag
   stays in the registry untouched, so a consumer can be rolled back by
   pointing it at the previous tag's digest.
4. Only then open the adoption PR for the new digest, with the step summary and
   the anonymous fetch from step 4 attached. Until `kicad_pin` adopts it, the
   container jobs keep running on the previous image: nothing in `ci.yml`
   consumes the new tag implicitly.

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
   `.github/workflows/ci.yml`. There is exactly one digest literal in the
   workflow; do not add another. In the same change, update the two mirrors
   of it in `docker/ci/Dockerfile`: the `ARG KICAD_IMAGE` default and the
   `ARG BASE_DIGEST` default (`sha256:<digest>`, the half after `@`).
   `tests/test_ci_image_workflow.py` fails while they disagree. The bump PR's
   own run builds the derived image; publishing follows on merge ("The derived
   CI image" below).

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
   go green before requesting review:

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

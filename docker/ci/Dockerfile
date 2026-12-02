# Derived CI job image: the digest-pinned KiCad image plus everything its
# container jobs in .github/workflows/ci.yml install per job (Issue #11383,
# stage 1 of #11377). Nothing consumes it yet; stage 2 points ci.yml's
# `kicad_pin` bridge at the published digest.
#
# The base is NOT a literal on the FROM line. ci.yml's `env.KICAD_IMAGE` is the
# single upstream pin (docs/contributing/kicad-image-pin.md); ci-image.yml reads
# that value and passes it in as a build argument on every build. The ARG
# defaults below are mirrors held equal to the workflow value by
# tests/test_ci_image_workflow.py, so a bare local build also works:
#
#   docker build -f docker/ci/Dockerfile \
#     --build-arg KICAD_IMAGE=kicad/kicad@sha256:<digest> \
#     --build-arg BASE_DIGEST=sha256:<digest> \
#     --build-arg RECIPE_SHA256="$(sha256sum docker/ci/Dockerfile | cut -d' ' -f1)" .
#
# Published as ghcr.io/2amlogic/kicad-tools-ci:<base12>-<recipe12>, the first
# 12 hex characters of the base digest and of sha256(this file). The tag is
# derived from the content, so the same base + recipe always maps to the same
# tag and nothing floats (the #5682 lesson).

ARG KICAD_IMAGE=kicad/kicad@sha256:18693567392b80da435f9fa952ce3a3e534c66eb5a6033f5b9c80aa3b19dd3ec
FROM ${KICAD_IMAGE}

# An ARG before FROM is in scope for FROM only; re-declare it for RUN/LABEL.
ARG KICAD_IMAGE
# The `sha256:<64 hex>` half of KICAD_IMAGE, for the spec-shaped base-digest
# label. The first RUN checks it against KICAD_IMAGE so the two cannot disagree.
ARG BASE_DIGEST=sha256:18693567392b80da435f9fa952ce3a3e534c66eb5a6033f5b9c80aa3b19dd3ec
# sha256 of this file, passed in by the publisher (a Dockerfile cannot hash
# itself into a LABEL). Required: a build without it fails.
ARG RECIPE_SHA256
ARG ACTIONLINT_VERSION=1.7.12
ARG ACTIONLINT_SHA256=8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8

LABEL org.opencontainers.image.base.digest="${BASE_DIGEST}" \
      org.opencontainers.image.title="kicad-tools-ci" \
      org.opencontainers.image.description="Digest-pinned kicad/kicad image with ci.yml's apt packages, uv and actionlint baked in" \
      org.opencontainers.image.source="https://github.com/2AMLogic/kicad-tools" \
      io.github.2amlogic.kicad-tools.recipe-sha256="${RECIPE_SHA256}"

# The base image ends as USER kicad; apt and the installs need root.
USER root

# Fail before the expensive layers when the provenance labels cannot be right.
RUN printf '%s' "${RECIPE_SHA256}" | grep -Eq '^[0-9a-f]{64}$' \
      || { echo "RECIPE_SHA256 must be sha256(docker/ci/Dockerfile); see the header" >&2; exit 1; } \
 && test "${KICAD_IMAGE#*@}" = "${BASE_DIGEST}" \
      || { echo "BASE_DIGEST must be the digest half of KICAD_IMAGE (${KICAD_IMAGE#*@})" >&2; exit 1; }

# The package list of ci.yml's Test job: curl and ca-certificates for checkout
# and the uv bootstrap, cmake and build-essential for the C++ router backend,
# nodejs for the workflow JavaScript tests, jq. --no-install-recommends and
# the list cleanup mirror the base image.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl git cmake build-essential nodejs jq \
 && rm -rf /var/lib/apt/lists/*

# uv by exact version from astral's own image (its /uv and /uvx), never the
# unpinned astral.sh installer. /usr/local/bin is on the base PATH for every
# user. The version is a literal here on purpose: the legacy builder does not
# expand an ARG in `COPY --from`, and the recipe hash covers this line.
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /usr/local/bin/

# Pinned actionlint with checksum verification: the same version, sha256 and
# retry / fail-on-mismatch behaviour as ci.yml's `Install pinned actionlint`
# step (tests/test_ci_image_workflow.py holds the pins equal). A failed
# download or a bad checksum fails the build.
RUN set -eu; \
    tarball="actionlint_${ACTIONLINT_VERSION}_linux_amd64.tar.gz"; \
    dir="$(mktemp -d)"; \
    curl -fsSL --retry 3 -o "$dir/$tarball" \
      "https://github.com/rhysd/actionlint/releases/download/v${ACTIONLINT_VERSION}/${tarball}"; \
    echo "${ACTIONLINT_SHA256}  $dir/$tarball" | sha256sum -c -; \
    tar -xzf "$dir/$tarball" -C "$dir" actionlint; \
    install -m 0755 "$dir/actionlint" /usr/local/bin/actionlint; \
    rm -rf "$dir"

# Build-time self-check: the image is not published unless every tool runs.
RUN kicad-cli --version \
 && uv --version \
 && actionlint -version

# Restore the base's default user so the derived image behaves like it.
USER kicad

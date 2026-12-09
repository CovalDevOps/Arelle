# syntax=docker/dockerfile:1.7
#
# Arelle validation image for Vercel Sandbox (one microVM per job).
#
# The taxonomy files come from Arelle's own web cache, filled beforehand by service/warm_cache.py and passed
# in as the named build context "taxonomy" (a directory holding cache/ and cache-manifest.json). The build
# itself downloads no taxonomies, so rebuilding for a code change reuses the exact same files. The warm-up
# fails unless every file matches service/taxonomy-cache.lock.json.
#
#   .tmp/venv/bin/python service/warm_cache.py --dest .tmp/taxonomy/cache --report .tmp/taxonomy/cache-manifest.json \
#       --lock service/taxonomy-cache.lock.json
#   docker buildx build --platform linux/amd64 -f service/Dockerfile \
#       --build-context taxonomy=.tmp/taxonomy -t arelle-sandbox:dev .
#
# (service/build_image.sh does both.)
#
# Notes for Vercel Sandbox:
# - Sandbox never runs ENTRYPOINT or CMD for a custom image (https://vercel.com/docs/sandbox/concepts/images):
#   nothing starts until the caller runs it with runCommand(). Confirmed 8 December 2026: a sandbox created from
#   arelle-sandbox:qa with COVAL_API_TOKEN set ran only Vercel's sandbox-init, and /health stayed 502 for 90 s.
#   Use absolute paths (/opt/venv/bin/python /app/...).
# - Environment variables given to Sandbox.create({ env }) are inherited by every runCommand(), so pass
#   COVAL_API_TOKEN and PORT there once. Whether this image's own ENV lines reach runCommand() is not documented;
#   start_server.sh sets the variables it needs itself, so the API does not depend on them.
# - Jobs run Arelle with: --internetConnectivity offline --cacheDirectory /opt/arelle/cache --httpsRedirectCache
# - REST API: /app/service/start_server.sh starts the CoVal API (service/plugin/coval_api.py) on PORT (default
#   8080). Start it after creating the sandbox, then wait for GET /health to return 200 (3.5 s in the 8 December
#   2026 test):
#     sandbox = await Sandbox.create({ image: "arelle-sandbox:<version>", ports: [8080],
#                                      env: { COVAL_API_TOKEN: token, PORT: "8080" } })
#     await sandbox.runCommand({ cmd: "/app/service/start_server.sh", detached: true })
#   CMD below runs the same script for hosts that honour it (docker run -e COVAL_API_TOKEN=... -p 8080:8080).
# - Layers are ordered from least to most often changed: dependencies, taxonomy cache, code.

ARG PYTHON_VERSION=3.14.7

## ---------- dependencies: venv with trimmed requirements, versions pinned by upstream ----------
FROM python:${PYTHON_VERSION}-slim AS deps
COPY requirements.txt /build/constraints.txt
COPY service/requirements.txt /build/requirements.txt
RUN python -m venv /opt/venv \
  && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
  && /opt/venv/bin/pip install --no-cache-dir -c /build/constraints.txt -r /build/requirements.txt

## ---------- taxonomy cache, split into layers ----------
# VCR rejects any compressed layer over 2 GB, and the cache outgrew one layer. This stage moves the cache's files into
# CACHE_LAYERS directories of roughly equal size (files in path order, so a taxonomy's files mostly stay together),
# each copied into the runtime image as its own layer. Fails if a layer would exceed MAX_LAYER_MB: raise
# CACHE_LAYERS (and add a COPY line below) when that happens. This stage itself is never pushed.
FROM python:${PYTHON_VERSION}-slim AS cache-layers
ARG CACHE_LAYERS=4
ARG MAX_LAYER_MB=1500
COPY --from=taxonomy cache /src/cache
RUN python - <<'EOF'
import os, sys
from pathlib import Path
src, layers = Path("/src/cache"), int(os.environ["CACHE_LAYERS"])
files = sorted(p for p in src.rglob("*") if p.is_file())
total = sum(p.stat().st_size for p in files)
target, limit = total / layers, int(os.environ["MAX_LAYER_MB"]) * 1024 * 1024
sizes, layer, filled = [0] * layers, 0, 0
for p in files:
    size = p.stat().st_size
    if filled + size / 2 > target * (layer + 1) and layer < layers - 1:
        layer += 1
    dest = Path(f"/layers/{layer}") / p.relative_to(src)
    dest.parent.mkdir(parents=True, exist_ok=True)
    p.rename(dest)
    sizes[layer] += size
    filled += size
for i in range(layers):
    Path(f"/layers/{i}").mkdir(parents=True, exist_ok=True)
    print(f"cache layer {i}: {sizes[i] / 1024 / 1024:.0f} MB")
if max(sizes) > limit:
    sys.exit(f"A cache layer is over {limit // 1024 // 1024} MB: raise CACHE_LAYERS in service/Dockerfile.")
EOF

## ---------- runtime ----------
FROM python:${PYTHON_VERSION}-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH=/opt/venv/bin:$PATH \
    ARELLE_APP_DIR=/app \
    ARELLE_CACHE_DIR=/opt/arelle/cache \
    ARELLE_CACHE_MANIFEST=/opt/arelle/cache-manifest.json \
    XDG_CONFIG_HOME=/var/lib/arelle \
    ARELLE_WORK_OFFLINE=true

# Writable for whichever user the sandbox runs commands as (not documented by Vercel).
RUN mkdir -p /var/lib/arelle /work && chmod 1777 /var/lib/arelle /work

COPY --from=deps /opt/venv /opt/venv

# Read-only for jobs: offline Arelle only reads the cache, and a job must not be able to alter it for later use
# of the same image. One COPY per directory made by the cache-layers stage (CACHE_LAYERS); each is its own layer and
# they merge into one directory tree.
COPY --from=cache-layers --chmod=755 /layers/0/ /opt/arelle/cache/
COPY --from=cache-layers --chmod=755 /layers/1/ /opt/arelle/cache/
COPY --from=cache-layers --chmod=755 /layers/2/ /opt/arelle/cache/
COPY --from=cache-layers --chmod=755 /layers/3/ /opt/arelle/cache/
COPY --from=taxonomy --chmod=444 cache-manifest.json /opt/arelle/cache-manifest.json

WORKDIR /app
COPY arelleCmdLine.py ./
COPY arelle ./arelle
COPY service ./service

# Build metadata, also read by jobs so results record which image produced them.
ARG SERVICE_VERSION=dev
ARG GIT_SHA=unknown
ARG TAXONOMY_CACHE_SHA256=unknown
LABEL org.opencontainers.image.title="arelle-sandbox" \
      org.opencontainers.image.version="${SERVICE_VERSION}" \
      org.opencontainers.image.revision="${GIT_SHA}" \
      com.coval.taxonomy-cache-manifest-sha256="${TAXONOMY_CACHE_SHA256}"
RUN printf '{"version": "%s", "git_sha": "%s", "taxonomy_cache_manifest_sha256": "%s"}\n' \
      "${SERVICE_VERSION}" "${GIT_SHA}" "${TAXONOMY_CACHE_SHA256}" > /app/BUILD_INFO.json \
  && python -m compileall -q /app/arelle /app/service /app/arelleCmdLine.py

EXPOSE 8080
CMD ["/app/service/start_server.sh"]

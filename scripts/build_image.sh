#!/usr/bin/env bash
# Build the exact OCI image locally from the current working tree.
#
# The image is tagged locally and never pushed: registry promotion happens
# only through the governed release path described in docs/migration-plan.md
# and .github/workflows/publish.yml. This script stops after printing the
# local image digest for verification.
set -euo pipefail

cd "$(dirname "$0")/.."

PYTHON_BIN="${PYTHON_BIN:-python3}"

echo "==> building the exact wheel from the working tree"
rm -rf dist
"$PYTHON_BIN" -m build --wheel --outdir dist
WHEEL_PATH="$(ls dist/*.whl)"
WHEEL_SHA256="$(sha256sum "$WHEEL_PATH" | awk '{print $1}')"
echo "wheel: $WHEEL_PATH"
echo "sha256: $WHEEL_SHA256"

echo "==> locking runtime dependencies and populating the wheelhouse"
"$PYTHON_BIN" -m pip install --quiet --disable-pip-version-check build==1.3.0
"$PYTHON_BIN" -m pip install --dry-run --ignore-installed \
    --report /tmp/runtime-dependencies.json dist/*.whl
"$PYTHON_BIN" scripts/lock_wheelhouse.py \
    /tmp/runtime-dependencies.json requirements.lock
rm -rf wheelhouse
"$PYTHON_BIN" -m pip download --quiet --disable-pip-version-check \
    --require-hashes --requirement requirements.lock --dest wheelhouse

echo "==> building the local OCI image (no registry push)"
IMAGE_TAG="local-home-devices-mcp:local-$(git rev-parse --short HEAD)"
docker build -t "$IMAGE_TAG" .
IMAGE_ID="$(docker image inspect --format '{{index .RepoDigests 0}}' "$IMAGE_TAG" 2>/dev/null || docker image inspect --format '{{.Id}}' "$IMAGE_TAG")"
echo "image: $IMAGE_TAG"
echo "image id/digest: $IMAGE_ID"
echo "done; the image was built locally and was NOT pushed"

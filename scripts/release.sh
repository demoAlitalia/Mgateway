#!/usr/bin/env bash
# YanMen Gateway release helper.
#
# Usage:
#   GITHUB_TOKEN=<pat> ./scripts/release.sh           # test + build + tag + GitHub release
#   ./scripts/release.sh --skip-tests                 # build/tag/release without running pytest
#   ./scripts/release.sh --local-only                 # build + tag only (no push/release)
#
# The version is read from pyproject.toml; the tag is `v<version>`.
# Artifacts land in dist/ (wheel + sdist) plus a SHA256SUMS manifest.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"

RUN_TESTS=1
LOCAL_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --skip-tests) RUN_TESTS=0 ;;
    --local-only) LOCAL_ONLY=1 ;;
    *) echo "unknown arg: $arg" >&2; exit 2 ;;
  esac
done

VERSION="$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -n1)"
[ -n "$VERSION" ] || { echo "cannot read version from pyproject.toml" >&2; exit 1; }
export TAG="v${VERSION}"

echo "== release ${TAG} =="

# 1. guards ---------------------------------------------------------------
if [ -n "$(git status --porcelain)" ]; then
  echo "working tree is dirty; commit or stash first" >&2
  git status --porcelain >&2
  exit 1
fi
if git rev-parse "$TAG" >/dev/null 2>&1; then
  echo "tag $TAG already exists" >&2
  exit 1
fi

# 2. tests -----------------------------------------------------------------
if [ "$RUN_TESTS" -eq 1 ]; then
  echo "== tests =="
  .venv/bin/python -m pytest tests -q
  .venv/bin/python -m pytest laya/tests -q
fi

# 3. build ------------------------------------------------------------------
echo "== build =="
rm -rf dist build *.egg-info
.venv/bin/python -m build
( cd dist && { shasum -a 256 * 2>/dev/null || sha256sum *; } | sort -k2 > SHA256SUMS )

# 4. tag ---------------------------------------------------------------------
git tag -a "$TAG" -m "release $TAG"
echo "tagged $TAG"

# 5. publish -----------------------------------------------------------------
if [ "$LOCAL_ONLY" -eq 1 ]; then
  echo "local-only: tag $TAG created; run 'git push origin $TAG' to publish"
  exit 0
fi

git push origin "$TAG"
echo "pushed tag $TAG"

# 6. GitHub release -----------------------------------------------------------
if [ -z "${GITHUB_TOKEN:-}" ]; then
  echo "GITHUB_TOKEN not set; skipping GitHub release (tag already pushed)"
  exit 0
fi

# release notes: the CHANGELOG section for this version
export BODY="$(awk -v v="$VERSION" '
  $0 ~ "^## \\[" v "\\]" {found=1}
  found {print}
  found && /^## \[/ && !($0 ~ "^## \\[" v "\\]") {exit}
' CHANGELOG.md)"

create_payload=$(.venv/bin/python - <<PY
import json, os
print(json.dumps({
    "tag_name": os.environ["TAG"],
    "name": "YanMen Gateway ${VERSION}",
    "body": os.environ["BODY"],
    "draft": False,
    "prerelease": False,
}))
PY
)
API="https://api.github.com/repos/demoAlitalia/Mgateway"
RELEASE_JSON="$(curl -sS -X POST "$API/releases" \
  -H "Authorization: Bearer ${GITHUB_TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  -d "$create_payload")"
UPLOAD_URL="$(printf '%s' "$RELEASE_JSON" | .venv/bin/python -c "import sys,json;print(json.load(sys.stdin).get('upload_url','').split('{')[0])")"
if [ -z "$UPLOAD_URL" ] || [ "$UPLOAD_URL" = "None" ]; then
  echo "failed to create release:" >&2
  printf '%s\n' "$RELEASE_JSON" >&2
  exit 1
fi

for asset in dist/*; do
  [ -f "$asset" ] || continue
  name="$(basename "$asset")"
  echo "uploading $name"
  curl -sS -X POST "$UPLOAD_URL?name=$name" \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Content-Type: application/octet-stream" \
    --data-binary @"$asset" >/dev/null
done
echo "release $TAG published with assets"

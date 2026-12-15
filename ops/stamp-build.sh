#!/bin/sh
# Record which commit this copy of the scanner is, so Settings and GET /system
# can show it after deploy. Run it in a git clone right before copying files to
# the laptop (it writes scanner/BUILD_INFO.json, which is git-ignored and is
# copied into the Docker image with the rest of scanner/).
#   ops/stamp-build.sh
set -eu
cd "$(dirname "$0")/.."
commit=$(git rev-parse HEAD)
branch=$(git rev-parse --abbrev-ref HEAD)
committed_at=$(git show -s --format=%cI HEAD)
stamped_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then dirty=true; else dirty=false; fi
cat > scanner/BUILD_INFO.json <<JSON
{"commit": "$commit", "branch": "$branch", "committed_at": "$committed_at", "stamped_at": "$stamped_at", "dirty": $dirty}
JSON
echo "Stamped $(printf %.7s "$commit") ($branch)$( [ "$dirty" = true ] && echo ', with uncommitted changes')"

#!/bin/sh
# Self-updating server (Dec 24). Run every 15 minutes on the laptop (cron or a
# scheduled task); see ops/README.md "Self-updating server".
#
# It deploys only the `release` branch, which Julio moves on purpose (the
# "Release" workflow on GitHub, or `git push origin main:release`). New merges
# to main never go live by themselves.
#
# Each run:
#   1. Fetch origin/release. Same commit as running: nothing to do.
#   2. Read /health before (ok, degraded, ... or "down" when it doesn't answer).
#   3. Move the local release branch to the new commit, stamp it, rebuild api
#      and worker (`docker compose -p sam-scanner up -d --build api worker`).
#   4. Wait up to HEALTH_WAIT seconds for /health to answer, then read it again.
#   5. Roll back to the commit that was running only when the deploy made things
#      worse: it was ok and now isn't, or it answered and now doesn't. A server
#      that was already degraded (a state listing check failing, say) and is
#      still degraded keeps the new code. A rolled-back commit is not tried
#      again; the next release commit is.
#
# Never touches .env, the database or the backups. It stops, changing nothing,
# when a tracked file was edited on the laptop (git reset --keep refuses).
# Every run that does something writes one line to logs/auto-update.log.
set -eu
cd "$(dirname "$0")/.."

BRANCH=${DEPLOY_BRANCH:-release}
HEALTH_URL=${HEALTH_URL:-http://127.0.0.1:8000/health}
HEALTH_WAIT=${HEALTH_WAIT:-240}
PROJECT=${COMPOSE_PROJECT:-sam-scanner}
STATE=.auto-update
LOG=logs/auto-update.log
mkdir -p "$STATE" logs

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*" | tee -a "$LOG"; }

# One run at a time (a slow build can take longer than 15 minutes).
if ! mkdir "$STATE/lock" 2>/dev/null; then
  if [ -n "$(find "$STATE/lock" -maxdepth 0 -mmin +60 2>/dev/null)" ]; then
    rmdir "$STATE/lock"; mkdir "$STATE/lock"          # left by a run that was killed
  else
    exit 0
  fi
fi
trap 'rmdir "$STATE/lock" 2>/dev/null || true' EXIT

health() {
  body=$(curl -fsS --max-time 10 "$HEALTH_URL" 2>/dev/null) || { echo down; return; }
  s=$(printf '%s' "$body" | sed -n 's/.*"status"[[:space:]]*:[[:space:]]*"\([a-z_]*\)".*/\1/p')
  echo "${s:-unknown}"
}

wait_health() {
  waited=0
  while [ "$waited" -lt "$HEALTH_WAIT" ]; do
    h=$(health)
    [ "$h" != down ] && { echo "$h"; return; }
    sleep 10; waited=$((waited + 10))
  done
  echo down
}

build() {    # stamp and rebuild whatever is checked out
  ops/stamp-build.sh >/dev/null || return 1
  docker compose -p "$PROJECT" up -d --build api worker >>"$LOG" 2>&1 || return 1
}

rollback() { # $1 = commit to go back to
  if git reset -q --keep "$1" 2>>"$LOG" && build; then
    log "rolled back to $(short "$1"); health now $(wait_health)"
  else
    log "ROLLBACK FAILED: run 'git reset --keep $(short "$1")' and 'docker compose -p $PROJECT up -d --build api worker' by hand"
  fi
}

short() { printf %.7s "$1"; }

if [ "$(git rev-parse --abbrev-ref HEAD)" != "$BRANCH" ]; then
  log "STOPPED: this clone is on $(git rev-parse --abbrev-ref HEAD), not $BRANCH. Run the one-time setup in ops/README.md."
  exit 1
fi

git fetch -q origin "$BRANCH"
running=$(git rev-parse HEAD)
target=$(git rev-parse FETCH_HEAD)
[ "$running" = "$target" ] && exit 0
if [ -f "$STATE/rolled-back" ] && [ "$(cat "$STATE/rolled-back")" = "$target" ]; then
  exit 0                                    # this commit already failed once; wait for a new one
fi

before=$(health)
log "deploying $(short "$target") over $(short "$running") (health before: $before)"
if ! git reset -q --keep "$target" 2>>"$LOG"; then
  log "STOPPED: a tracked file was changed on the laptop, so git won't move. Nothing was changed. See git status."
  exit 1
fi
if ! build; then
  log "build failed for $(short "$target"); rolling back to $(short "$running")"
  echo "$target" >"$STATE/rolled-back"
  rollback "$running"
  exit 1
fi
after=$(wait_health)

worse=false
[ "$before" = ok ] && [ "$after" != ok ] && worse=true
[ "$before" != down ] && [ "$after" = down ] && worse=true
if [ "$worse" = true ]; then
  log "health went from $before to $after after $(short "$target"); rolling back to $(short "$running")"
  echo "$target" >"$STATE/rolled-back"
  rollback "$running"
  exit 1
fi
rm -f "$STATE/rolled-back"
log "live: $(short "$target") (health $before -> $after)"

#!/usr/bin/env bash
# Poll origin and deploy when a new commit lands — for a cron job or systemd timer on the
# box. Idempotent: exits 0 with no action when already up to date. Self-locating.
#
#   deploy/autopull.sh
# Env: BRANCH (default main), APP_DIR (default = checkout root).
set -euo pipefail

_SD="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${APP_DIR:-$(dirname "$_SD")}"
BRANCH="${BRANCH:-main}"

cd "$APP_DIR"

# Edge-trigger the deploy cheaply: ask the remote for the branch tip with `git ls-remote`
# (one ref query, NO objects fetched / nothing written to .git) instead of a full fetch
# every tick. Only when the remote SHA differs do we hand off to deploy.sh, which does the
# real fetch + reset + restart. So the common "nothing changed" tick is a single network
# round-trip. (Interim until the push-webhook path lands — see deploy/webhook/README.md.)
LOCAL="$(git rev-parse HEAD)"
REMOTE="$(git ls-remote origin "refs/heads/${BRANCH}" 2>/dev/null | awk 'NR==1{print $1}')"
if [ -z "$REMOTE" ]; then
  echo "$(date '+%F %T') autopull: git ls-remote failed (remote unreachable?)" >&2
  exit 1
fi
if [ "$LOCAL" = "$REMOTE" ]; then
  exit 0   # nothing new — no fetch, no objects written, stay quiet
fi

echo "$(date '+%F %T') autopull: ${LOCAL:0:8} -> ${REMOTE:0:8} on ${BRANCH} — deploying"
exec "$_SD/deploy.sh"   # local deploy: fetch + reset + symlink + pip + restart

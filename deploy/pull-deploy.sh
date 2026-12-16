#!/usr/bin/env bash
# One-command git-pull deploy for the GC Agent — run ON the box (no deploy-server hop).
# Pre-snapshot → fetch → hard-reset to origin → conditional pip → stamp BUILD_COMMIT →
# restart. `.env.local` (secrets) and `.venv` (bin/, lib/) are gitignored → never touched.
#
# Usage:   deploy/pull-deploy.sh [branch]
# Env:
#   APP_DIR        app root / git checkout        (default: /apps/gc_agent)
#   BRANCH         branch to deploy               (default: main, or $1)
#   SERVICE        supervisor program name        (default: ai-agent-service)
#   SKIP_SNAPSHOT  1 = skip the pre-deploy snapshot (use until the OS snapshot repo is
#                  registered; otherwise a failed backup aborts the deploy — by design)
#   SKIP_RESTART   1 = pull only, don't restart
set -euo pipefail

# Self-locating: the checkout root is the parent of this deploy/ dir — so the script works
# from any deploy folder without assuming a path. Override with APP_DIR if needed.
_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${APP_DIR:-$(dirname "$_SCRIPT_DIR")}"
BRANCH="${1:-${BRANCH:-main}}"
SERVICE="${SERVICE:-ai-agent-service}"
PIP="${APP_DIR}/bin/pip"

_sha() { (sha256sum "$1" 2>/dev/null || shasum -a 256 "$1") | awk '{print $1}'; }

cd "$APP_DIR"
echo "==> GC Agent deploy | dir=${APP_DIR} branch=${BRANCH}"

# 0. Pause the auto-deploy timer for the duration of this manual deploy. Otherwise
#    gc-agent-autopull.timer can fire its own deploy (autopull.sh → deploy.sh) on the
#    same commit at the same moment — a second git-reset + restart that shows up as the
#    widget's "reconnecting / waking up" blip. Restored on exit (success OR failure) via
#    a trap, and only if it was active to begin with — a box where the timer is
#    intentionally off stays off. Skip with SKIP_AUTOPULL_PAUSE=1.
AUTOPULL_TIMER="${AUTOPULL_TIMER:-gc-agent-autopull.timer}"
AUTOPULL_SERVICE="${AUTOPULL_SERVICE:-gc-agent-autopull.service}"
_autopull_was_active=0
_resume_autopull() {
  if [ "$_autopull_was_active" = "1" ]; then
    echo "==> Resuming ${AUTOPULL_TIMER} ..."
    sudo systemctl start "$AUTOPULL_TIMER" 2>/dev/null || true
  fi
}
if [ "${SKIP_AUTOPULL_PAUSE:-0}" != "1" ] && command -v systemctl >/dev/null 2>&1 \
    && systemctl is-active --quiet "$AUTOPULL_TIMER" 2>/dev/null; then
  _autopull_was_active=1
  echo "==> Pausing ${AUTOPULL_TIMER} for this deploy ..."
  sudo systemctl stop "$AUTOPULL_TIMER" 2>/dev/null || true
  trap _resume_autopull EXIT
  # Let any already-running autopull deploy finish before we touch the working tree.
  for _i in $(seq 1 30); do
    systemctl is-active --quiet "$AUTOPULL_SERVICE" 2>/dev/null || break
    [ "$_i" = "1" ] && echo "==> Waiting for an in-flight autopull run to finish ..."
    sleep 2
  done
fi

# 1. Pre-deploy snapshot (the OLD, still-running agent takes it). A failed backup aborts.
if [ "${SKIP_SNAPSHOT:-0}" != "1" ]; then
  git fetch --quiet --prune origin "$BRANCH"
  target="$(git rev-parse --short "origin/${BRANCH}" 2>/dev/null || echo deploy)"
  echo "==> Pre-deploy snapshot (label=pre-${target}) ..."
  bash "${APP_DIR}/deploy/os-snapshot.sh" "pre-${target}"
else
  echo "==> Skipping pre-deploy snapshot (SKIP_SNAPSHOT=1)"
fi

# 2. Fetch + hard-reset — working tree becomes exactly origin/BRANCH.
req_before="$(_sha requirements.txt || true)"
echo "==> Fetching origin/${BRANCH} ..."
git fetch --prune origin "$BRANCH"
old="$(git rev-parse --short HEAD 2>/dev/null || echo none)"
git reset --hard "origin/${BRANCH}"
new="$(git rev-parse --short HEAD)"
echo "==> ${old} -> ${new}"
if [ "$old" = "$new" ]; then
  echo "==> Already up to date."
fi

# 2b. Deploy convention: git ships the package as app/, but the target runs it as
# app_<name>. A *rename* would break git pull (git tracks app/); instead expose the
# renamed name as a symlink → app, and locally-ignore it so git status stays clean.
# The runner prefers app_<name>, so it runs under that name; git only ever manages app/.
PKG="${AGENT_PKG:-app_gc_agent}"
if [ "$PKG" != "app" ] && [ -d app ]; then
  if [ ! -L "$PKG" ]; then
    rm -rf "$PKG"                     # drop a stale real dir from a prior rsync deploy
    ln -s app "$PKG"
    echo "==> linked ${PKG} -> app"
  fi
  grep -qxF "/$PKG" .git/info/exclude 2>/dev/null || echo "/$PKG" >> .git/info/exclude
fi

# 3. Reinstall deps only if requirements.txt changed.
if [ "$(_sha requirements.txt || true)" != "$req_before" ]; then
  echo "==> requirements.txt changed — installing deps ..."
  "$PIP" install -q -r requirements.txt
else
  echo "==> requirements.txt unchanged — skipping pip install"
fi

# 4. Stamp the deployed commit into .env (gitignored; the app loads it via dotenv) so
#    /actuator/info reports the real build instead of "unknown".
touch .env
sed -i.bak '/^BUILD_COMMIT=/d; /^BUILD_TIME=/d' .env && rm -f .env.bak
{
  echo "BUILD_COMMIT=${new}"
  echo "BUILD_TIME=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
} >> .env

# 5. Restart.
if [ "${SKIP_RESTART:-0}" = "1" ]; then
  echo "==> Pulled ${new} (SKIP_RESTART=1 — not restarting)."
  exit 0
fi
echo "==> Restarting ${SERVICE} ..."
sudo supervisorctl restart "$SERVICE"

echo "==> Done. Deployed ${new}."
echo "    Verify: curl -s http://localhost:17024/actuator/info \\"
echo "      | python3 -c 'import sys,json;d=json.load(sys.stdin);print(\"commit:\",d[\"build\"][\"commit\"],\"| tools:\",d[\"runtime\"][\"tools_loaded\"])'"

"""
services/deploy_service.py
──────────────────────────
Backs the admin console **Deploy** tab: show where the running agent sits relative to
origin/<branch>, and trigger a deploy on demand from the console (an in-VPN, IP-guarded,
authenticated alternative to the every-minute autopull poll).

The deploy restarts THIS service (pull-deploy.sh → `supervisorctl restart`), so `trigger()`
must never wait on it: it spawns pull-deploy.sh **detached** (its own session, so the
restart can't kill it) and returns immediately. A lock file holds the running deploy's pid
so the console can show "deploying…" and refuse a concurrent trigger; it goes stale on its
own once the pid exits. Status is read-only git (`rev-parse` + `ls-remote`, no fetch).
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from ..commons.logger import get_logger

log = get_logger(__name__)

# app/services/deploy_service.py → app/services → app → checkout root (/apps/gc_agent).
# .resolve() follows the app_<name> symlink to the real app/ dir first.
_APP_DIR = Path(__file__).resolve().parent.parent.parent
_DEPLOY_SCRIPT = _APP_DIR / "deploy" / "pull-deploy.sh"
_LOCK = _APP_DIR / "deploy" / ".console-deploy.lock"
_LOGFILE = _APP_DIR / "deploy" / "console-deploy.log"
BRANCH = os.environ.get("DEPLOY_BRANCH", "main")


class DeployError(Exception):
    """A deploy could not be started (already running, script missing, spawn failed)."""


def _git(*args: str, timeout: int = 20) -> str:
    try:
        return (
            subprocess.check_output(
                ["git", *args], cwd=str(_APP_DIR), stderr=subprocess.DEVNULL, timeout=timeout
            )
            .decode()
            .strip()
        )
    except Exception:  # noqa: BLE001 — status is best-effort; a git hiccup must not 500 the console
        return ""


def _lock_pid() -> int | None:
    """The pid of an in-flight deploy, or None if no live deploy holds the lock (a lock whose
    pid has exited is treated as stale)."""
    try:
        pid = int(_LOCK.read_text().split()[0])
    except Exception:  # noqa: BLE001 — missing/garbled lock = no deploy
        return None
    try:
        os.kill(pid, 0)   # signal 0 just tests existence/permission
        return pid
    except OSError:
        return None       # pid gone → stale lock


def status() -> dict:
    """Where the running checkout sits vs origin/<branch>. Read-only."""
    local = _git("rev-parse", "HEAD")
    ls = _git("ls-remote", "origin", f"refs/heads/{BRANCH}")
    remote = ls.split("\t")[0].split()[0] if ls else ""
    pid = _lock_pid()
    last_deploy = None
    try:
        if _LOGFILE.exists():
            last_deploy = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(_LOGFILE.stat().st_mtime))
    except Exception:  # noqa: BLE001
        pass
    return {
        "branch": BRANCH,
        "local": local,
        "local_short": local[:8],
        "remote": remote,
        "remote_short": remote[:8],
        "remote_reachable": bool(remote),
        "up_to_date": bool(local) and local == remote,
        "build_commit": os.environ.get("BUILD_COMMIT", ""),
        "subject": _git("log", "-1", "--pretty=%s"),
        "committed": _git("log", "-1", "--pretty=%cI"),
        "deploying": pid is not None,
        "deploy_pid": pid,
        "last_deploy": last_deploy,
        "script_present": _DEPLOY_SCRIPT.exists(),
    }


def trigger() -> dict:
    """Start a deploy of origin/<branch> in the background. Returns once it's launched — the
    deploy itself restarts this service, so the caller must not wait."""
    if _lock_pid() is not None:
        raise DeployError("a deploy is already in progress")
    if not _DEPLOY_SCRIPT.exists():
        raise DeployError(f"deploy script not found: {_DEPLOY_SCRIPT}")
    try:
        logf = open(_LOGFILE, "ab", buffering=0)  # noqa: SIM115 — handed to the child, closed below
    except OSError as exc:
        raise DeployError(f"cannot open deploy log: {exc}") from exc
    try:
        proc = subprocess.Popen(
            ["bash", str(_DEPLOY_SCRIPT), BRANCH],
            cwd=str(_APP_DIR),
            stdout=logf,
            stderr=logf,
            stdin=subprocess.DEVNULL,
            start_new_session=True,   # detach: survive the supervisorctl restart the deploy runs
            env=os.environ.copy(),
        )
    except Exception as exc:  # noqa: BLE001
        logf.close()
        raise DeployError(f"failed to launch deploy: {exc}") from exc
    finally:
        try:
            logf.close()   # the child keeps its own fd
        except Exception:  # noqa: BLE001
            pass
    try:
        _LOCK.write_text(f"{proc.pid} {int(time.time())}\n")
    except Exception:  # noqa: BLE001 — lock is advisory; the deploy still runs
        pass
    log.bind(func="console_deploy", pid=proc.pid, branch=BRANCH).info(
        f"console-triggered deploy started (pid={proc.pid}, branch={BRANCH})"
    )
    return {"started": True, "pid": proc.pid, "branch": BRANCH}

"""Each `raster build` works in its own git checkout, so builds can run side by side.

A build's prompt reads the code on disk (its own last near-miss, the other modules' APIs), its
unit test collects the whole `tests/` tree, and a pass commits with `git add -A`. In ONE shared
`code/` two builds at once would read, collect and commit each other's half-written files. Once
trundlr ran independent tasks in parallel on the GPU pool (DigiPros, 2026-12-17), that stopped
being hypothetical.

So a build checks out the current main commit into a private worktree,
`<root>/.haarpi/raster_wt/<task>_<stamp>/code` (the folder is still named `code`, which the
prompts name), and does all its attempts there. A task starts only once its prerequisites are
done and landed, so that checkout already holds everything it depends on. On a pass it commits
in its worktree, then, under one lock per repo, cherry-picks that commit onto main in `code/`.
A commit that does not apply (two tasks wrote the same file, which the single-owner rule should
make impossible) fails the task loudly instead of overwriting. A passed build's worktree is
removed; a failed one's is kept for inspection.

Gates, freeze-review and checkpoints keep running in `code/` itself: they run after the tasks
they check have landed. With no git repo (or RASTER_WORKTREE=0, or RASTER_GIT_PUSH=0) a build
works in `code/` as before.
"""
from __future__ import annotations

import dataclasses
import fcntl
import os
import re
import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from raster import execlib
from raster.runlog import log

LOCK = "raster-land.lock"


def _git(where: Path, *args, identity=None) -> subprocess.CompletedProcess:
    pre = []
    if identity:
        pre = ["-c", f"user.name={identity[0]}", "-c", f"user.email={identity[1]}"]
    return subprocess.run(["git", "-C", str(where), *pre, *args], capture_output=True, text=True)


def enabled(project) -> bool:
    if not execlib.GIT_PUSH:
        return False
    if os.environ.get("RASTER_WORKTREE", "1").lower() in ("0", "false", "no", ""):
        return False
    if not (project.code / ".git").exists():
        return False
    return _git(project.code, "rev-parse", "--verify", "HEAD").returncode == 0


def open_for(project, task_id: str):
    """A copy of `project` whose `code` is a fresh worktree at main's HEAD, or None (shared tree)."""
    if not enabled(project):
        return None
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", task_id)
    base = project.root / ".haarpi" / "raster_wt" / f"{safe}_{time.strftime('%y%m%d_%H%M%S')}"
    path = base / "code"
    base.mkdir(parents=True, exist_ok=True)
    r = _git(project.code, "worktree", "add", "--detach", str(path), "HEAD")
    if r.returncode != 0:
        log(f"  worktree: could not create one ({(r.stderr or r.stdout).strip()[:200]}) — "
            f"building in the shared {project.code} instead")
        shutil.rmtree(base, ignore_errors=True)
        return None
    head = _git(path, "rev-parse", "--short", "HEAD").stdout.strip()
    log(f"  worktree: building in {path} (main at {head})")
    return dataclasses.replace(project, code=path)


@contextmanager
def _locked(repo: Path):
    git_dir = _git(repo, "rev-parse", "--git-common-dir").stdout.strip() or ".git"
    fp = (repo / git_dir) if not Path(git_dir).is_absolute() else Path(git_dir)
    with open(fp / LOCK, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def land(main, wt, message: str) -> bool:
    """Commit the worktree's changes and put that commit onto main. False if it cannot apply."""
    ident = (main.cfg.git_author_name, main.cfg.git_author_email)
    _git(wt.code, "add", "-A")
    if _git(wt.code, "diff", "--cached", "--quiet").returncode == 0:
        log("  git: no changes to commit")
        return True
    c = _git(wt.code, "commit", "-m", message, identity=ident)          # no Co-Authored-By trailer
    if c.returncode != 0:
        log(f"  git: commit failed in the worktree: {(c.stderr or c.stdout).strip()[:200]}")
        return False
    sha = _git(wt.code, "rev-parse", "HEAD").stdout.strip()
    with _locked(main.code):
        p = _git(main.code, "cherry-pick", sha, identity=ident)
        if p.returncode != 0:
            _git(main.code, "cherry-pick", "--abort")
            log(f"  git: this task's commit {sha[:8]} does not apply onto main "
                f"({(p.stderr or p.stdout).strip()[:300]}). Another task changed the same file(s); "
                f"nothing was overwritten. The work is kept in {wt.code}.")
            return False
        log(f"  git: landed on main — {message.splitlines()[0]}")
        if _git(main.code, "remote").stdout.strip():
            q = _git(main.code, "push", "origin", "HEAD")
            log("  git: pushed to origin" if q.returncode == 0
                else f"  git: push FAILED (landed locally): {(q.stderr or q.stdout).strip()[:200]}")
    return True


def close(main, wt, keep: bool) -> None:
    if keep:
        log(f"  worktree: kept for inspection at {wt.code}")
        return
    _git(main.code, "worktree", "remove", "--force", str(wt.code))
    shutil.rmtree(wt.code.parent, ignore_errors=True)
    _git(main.code, "worktree", "prune")

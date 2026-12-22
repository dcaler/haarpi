"""`raster plan` — interactive design-doc authoring (human + Claude).

Launches an interactive Claude session seeded with a prompt that points it at the
in-repo planning playbook (`code/designdocs/PLANNING.md`). The session reads the
build brief + the project's materials, then drafts DESIGN.md and tasks.yaml with
you. `--no-launch` (or no `claude` on PATH) falls back to just printing the
playbook path so you can open a session by hand.
"""

import time
import shutil
import subprocess
from pathlib import Path

PLAN_PROMPT = (
    "You are running the `raster plan` step. Read code/designdocs/PLANNING.md and follow it. "
    "FIRST, if this project has a committed experiment design, read it — the minted preregistration "
    "in design/output/ (the `…_prereg` doc) and design/designdocs/EXPERIMENTS.md + experiments.yaml. "
    "That design is your BUILD TARGET: its analytical approach and its 'Data infrastructure required' "
    "section state exactly what code/data infrastructure this build must provide, so code/designdocs/"
    "DESIGN.md and code/designdocs/tasks.yaml must be designed to SATISFY it. Also absorb the build "
    "brief (code/raster.yaml `brief:`) and the project's materials (litReview/, paper/, root files). "
    "Then design DESIGN.md and tasks.yaml interactively with me, and write the generated one-line "
    "`description:` into code/raster.yaml. If there is no design/ prereg, fall back to the brief. "
    "Never run GPU work from this session, in the foreground or the background: no `raster build` "
    "(except --dry-run), no `raster test`, no script looping over tasks. Phase 0 and the build run "
    "only as the trundlr chain `raster queue` submits, which is this session's last act. "
    "Start by reading PLANNING.md."
)


def _print_manual(playbook: Path, reason: str) -> None:
    print(reason)
    print(f"  {playbook}")
    print("It reads the brief + project materials, drafts DESIGN.md and tasks.yaml,")
    print("and refines them with you interactively.")


def run_plan(args) -> int:
    root = Path(args.dir).resolve() if args.dir else Path.cwd()
    playbook = root / "code" / "designdocs" / "PLANNING.md"
    if not playbook.is_file():
        print("No code/designdocs/PLANNING.md found — run `raster init` first.")
        return 1

    if getattr(args, "no_launch", False):
        _print_manual(playbook, "Open a Claude session in this folder and follow:")
        return 0
    if shutil.which("claude") is None:
        _print_manual(playbook, "`claude` is not on PATH — open a session yourself and follow:")
        return 0

    print(f"[raster plan] launching an interactive Claude session in {root} …")
    # Run from the project root so the session sees code/ AND the sibling litReview/ and
    # paper/ one level up. Inherits this terminal's stdio, so it's fully interactive;
    # returns control to the shell when you exit the session.
    started = time.time()
    from haarpi.designdocs import with_current_docs      # the design's datestamped framework
    rc = subprocess.run(["claude", with_current_docs(PLAN_PROMPT, root)], cwd=str(root)).returncode
    if rc == 0:      # the session runs on into `raster handoff`, which emits the methods digest
        from haarpi import project as _hproject, signoff
        signoff.after_session(_hproject.find_root(root), "build", started)
    return rc

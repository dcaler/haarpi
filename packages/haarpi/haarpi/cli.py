"""haarpi umbrella CLI.

Two jobs today:

  * passthrough dispatch — `haarpi <tool> <args…>` runs that tool's CLI. This
    is how the new stack coexists with the standalone installs on the runner
    box: old trundlr chains say `rabbitHole revise …` and keep hitting old
    code; new chains say `haarpi rabbithole revise …` and hit this stack,
    regardless of PATH order. Queued commands keep this form permanently —
    a stored command that names its stack is a provenance feature.
  * doctor — report which stack each binary name on PATH resolves to.

The pipeline verbs (init, next, status, queue) land with the planner harness.
"""

from __future__ import annotations

import importlib
import os
import shutil
import sys
from pathlib import Path
from haarpi import runlog

# canonical package name <- accepted spellings on the command line
TOOLS = {
    "rabbithole": "rabbithole",
    "rabbitHole": "rabbithole",
    "raconteur": "raconteur",
    "ramus": "ramus",
    "raster": "raster",
    "rayleigh": "rayleigh",
    "razzle": "razzle",
}

_USAGE = """\
haarpi — Human Authored Agentic Research Pipeline

usage:
  haarpi init [--name N --short-title S --brief B --question Q… --initials I --priority 1-4 --no-trundlr]
        one interview -> haarpi.yaml, stage skeleton, trundlr project + first chain
  haarpi next [--stage S] [--file F] [--dry-run] [--no-queue]
        read the finished markup: mint a release, or classify + queue rework
        (runs automatically as the last task of every queued chain)
  haarpi authors            wizard: who the paper is by, in authorship order
  haarpi authors [list | add | set | remove] [--name N --initials I --affiliation A
                 (repeatable) --email E --orcid O --position K --corresponding]
        the same list, non-interactively — for scripts and queued tasks
  haarpi ground [methods] [--dry-run]
                            size the claim grounding from the card store and queue it
                            as a graph (the `cards-plan` step that follows `build`);
                            `methods` grounds the methods review, ending in its gate
  haarpi status             stages: released / in flight / unlocked / waiting / stale
  haarpi queue              register the trundlr project / queue the opening chain
  haarpi <tool> <args…>     run a stage tool (rabbithole | ramus | raster | rayleigh | raconteur | razzle)
  haarpi doctor             report which stack each binary on PATH resolves to

example:
  haarpi rabbithole gather
"""


def _pipeline_verb(cmd: str, rest: list[str]) -> int:
    import argparse
    from pathlib import Path

    from . import planner, project

    if cmd == "init":
        ap = argparse.ArgumentParser(prog="haarpi init")
        ap.add_argument("--name")
        ap.add_argument("--short-title")
        ap.add_argument("--brief")
        ap.add_argument("--initials")
        ap.add_argument("--priority", type=int,
                        help="trundlr priority band, 1 (urgent) .. 4 (background); "
                             "asked in the interview if omitted")
        ap.add_argument("--no-trundlr", action="store_true")
        ap.add_argument("--question", action="append", dest="questions",
                        help="a research question the work answers; repeatable. Asked in the "
                             "interview if omitted (blank there: drafted from the brief)")
        ap.add_argument("--dir", default=".")
        a = ap.parse_args(rest)
        return planner.run_init(Path(a.dir).resolve(), name=a.name,
                                short_title=a.short_title, brief=a.brief,
                                initials=a.initials, priority=a.priority,
                                no_trundlr=a.no_trundlr, questions=a.questions)

    root = project.find_root()
    if root is None:
        print("haarpi: no haarpi.yaml found here or above — run `haarpi init` first.",
              file=sys.stderr)
        return 2
    if cmd == "status":
        return planner.run_status(root)
    if cmd == "queue":
        return planner.run_queue(root)
    if cmd == "authors":
        ap = argparse.ArgumentParser(prog="haarpi authors")
        # No action = the wizard (or a plain listing when nobody is at the terminal).
        ap.add_argument("action", nargs="?", default="",
                        choices=["", "list", "add", "set", "remove"])
        ap.add_argument("--name", default="")
        ap.add_argument("--initials", default="")
        # Repeatable: a joint appointment is ordinary. On `set` the flags state what the
        # affiliations ARE and replace the list wholesale.
        ap.add_argument("--affiliation", action="append", default=[],
                        help="repeat for a second affiliation")
        ap.add_argument("--email", default="")
        ap.add_argument("--orcid", default="")
        ap.add_argument("--position", type=int,
                        help="1-based authorship order; appended if omitted")
        ap.add_argument("--corresponding", action="store_true", default=None,
                        help="publish this author's email as the contact address")
        ap.add_argument("--no-corresponding", dest="corresponding",
                        action="store_false", help="drop the corresponding flag")
        a = ap.parse_args(rest)
        return planner.run_authors(root, action=a.action, name=a.name,
                                   initials=a.initials, affiliation=a.affiliation,
                                   email=a.email, orcid=a.orcid, position=a.position,
                                   corresponding=a.corresponding)
    if cmd == "ground":
        ap = argparse.ArgumentParser(prog="haarpi ground")
        ap.add_argument("review", nargs="?", choices=("literature", "methods"), default="literature",
                        help="which review to ground (default: the literature review)")
        ap.add_argument("--dry-run", action="store_true", help="say what would be queued")
        a = ap.parse_args(rest)
        return planner.run_ground(root, dry_run=a.dry_run, review=a.review)
    if cmd == "next":
        ap = argparse.ArgumentParser(prog="haarpi next")
        ap.add_argument("--stage")
        ap.add_argument("--file", type=Path)
        ap.add_argument("--dry-run", action="store_true")
        ap.add_argument("--no-queue", action="store_true",
                        help="mint and record the gate, but queue nothing in trundlr")
        a = ap.parse_args(rest)
        return planner.run_next(root, stage=a.stage, file=a.file,
                                dry_run=a.dry_run, no_queue=a.no_queue)
    return 2


def _init_dir(rest: list[str]) -> Path:
    """Where `haarpi init` made its project (its --dir, else the cwd)."""
    for i, a in enumerate(rest):
        if a == "--dir" and i + 1 < len(rest):
            return Path(rest[i + 1]).resolve()
        if a.startswith("--dir="):
            return Path(a.split("=", 1)[1]).resolve()
    return Path(".").resolve()


def _write_status(verb: str, init_dir: Path | None = None, command: str = "") -> None:
    """Refresh the project's .haarpi/status.json after any verb (raDash reads it). On every exit
    path, errors included, and never at the cost of the verb's own result. ``command`` is the
    full command line, so the run's own still-in-progress task is not reported as running."""
    from . import project, status
    root = init_dir if init_dir is not None else project.find_root()
    status.write_status(root, generated_by=verb, finished=command)


def _dispatch(tool_pkg: str, args: list[str]) -> int:
    mod = importlib.import_module(f"{tool_pkg}.cli")
    # tools read sys.argv via argparse; present ourselves as the tool
    sys.argv = [tool_pkg] + args
    try:
        rc = mod.main()
    except SystemExit as e:  # argparse --help/--version and friends
        return int(e.code or 0)
    return int(rc or 0)


def _migrate(paths: list[str]) -> int:
    """`haarpi doctor --migrate [DIR...]` — bring project files to the post-split names.

    A shim already resolves the old names at read time, so this is housekeeping rather than
    repair: it makes the manifests say what is true, and lets the shim be deleted a cycle
    from now. Takes project roots, or a directory of them; defaults to the cwd.
    """
    from haarpi import project as _project
    roots: list[Path] = []
    for raw in (paths or ["."]):
        p = Path(raw).expanduser().resolve()
        if (p / "haarpi.yaml").is_file():
            roots.append(p)
        elif p.is_dir():
            roots += sorted(c for c in p.iterdir() if (c / "haarpi.yaml").is_file())
    if not roots:
        print("haarpi doctor --migrate: no haarpi projects found.", file=sys.stderr)
        return 1

    touched = 0
    for r in roots:
        changed = _project.migrate_tool_names(r)
        if changed:
            touched += 1
            print(f"{r.name}")
            for c in changed:
                print(f"  {c}")
    print(f"\n{touched} of {len(roots)} project(s) migrated."
          if touched else f"\nAll {len(roots)} project(s) already current.")
    return 0


def _doctor() -> int:
    """Which stack does each name resolve to? During the oddjob transition both
    generations coexist; this makes the state inspectable rather than remembered."""
    import haarpi
    prefix = sys.prefix
    print(f"haarpi stack : {haarpi.__version__} in {prefix}")
    shadows = 0
    for name in ("haarpi", "rabbitHole", "raconteur", "ramus", "raster", "rayleigh", "razzle"):
        found = shutil.which(name)
        if not found:
            print(f"  {name:<11}: not on PATH")
            continue
        # Resolve the symlink: the single exposed `haarpi` binary is a shim in
        # ~/.local/bin pointing into this venv, so classify by its real target.
        ours = os.path.realpath(found).startswith(prefix)
        tag = "this stack" if ours else "OTHER stack (legacy standalone?)"
        if not ours and name != "haarpi":
            shadows += 1
        print(f"  {name:<11}: {found}  [{tag}]")
    if shadows:
        print(f"\n{shadows} classic name(s) resolve outside this stack — expected during "
              "the transition. Old trundlr chains use them; new chains must be queued "
              "as `haarpi <tool> <verb>`.")
    return 0


def main(argv: list[str] | None = None) -> int:
    runlog.stamp_output()
    args = sys.argv[1:] if argv is None else list(argv)
    if not args or args[0] in ("-h", "--help"):
        print(_USAGE, end="")
        return 0
    cmd, rest = args[0], args[1:]
    # Tee the run to the project's `.haarpi/runlog/` before dispatching. Anchored to the project
    # ROOT, not the cwd: a verb run from a stage directory belongs to the same project, and a
    # command run outside a project leaves no litter behind. `init` is excluded — there is no
    # root to write into until it has made one.
    if cmd in TOOLS or cmd in ("next", "status", "queue", "authors", "ground"):
        from . import project
        root = project.find_root()
        if root is not None:
            verb = f"{cmd}_{rest[0]}" if cmd in TOOLS and rest else cmd
            fp = runlog.to_file(root, verb)
            if fp:
                print(f"[runlog] {fp}")
    if cmd in TOOLS:
        try:
            return _dispatch(TOOLS[cmd], rest)
        finally:
            _write_status(f"haarpi {cmd} {rest[0]}" if rest else f"haarpi {cmd}",
                          command=" ".join(["haarpi", cmd, *rest]))
    if cmd == "doctor":
        if "--migrate" in rest:
            return _migrate([a for a in rest if a != "--migrate"])
        return _doctor()
    if cmd in ("init", "next", "status", "queue", "authors", "ground"):
        try:
            return _pipeline_verb(cmd, rest)
        finally:
            _write_status(f"haarpi {cmd}", init_dir=_init_dir(rest) if cmd == "init" else None,
                          command=" ".join(["haarpi", cmd, *rest]))
    print(f"haarpi: unknown command '{cmd}'\n\n{_USAGE}", end="", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())

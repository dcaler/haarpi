"""raster CLI — `raster <init|plan|build>`."""

import argparse

from raster import __version__
from haarpi import runlog


def _common(p):
    p.add_argument("--dir", help="project root (default: cwd)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="raster",
                                 description="Offline-first, test-driven code builder.")
    ap.add_argument("--version", action="version", version=f"raster {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser("init", help="scaffold a project's code/ tree, repo, design-doc stubs")
    _common(init)
    init.add_argument("--name", help="project name (= repo name; import name is its slug)")
    init.add_argument("--brief", help="long-form 'what do you want to build' (else prompted)")
    init.add_argument("--visibility", choices=["private", "public"],
                      help="GitHub repo visibility (asked if omitted)")
    init.add_argument("--trundlr-project-id", dest="trundlr_project_id",
                      help="existing trundlr project id (blank/omit to skip trundlr)")
    init.add_argument("--kind", help="'abm' for an agent-based model (unlocks `raster odd`); else blank")
    init.add_argument("--no-git", action="store_true", help="skip git init/commit")
    init.add_argument("--no-remote", action="store_true",
                      help="git init/commit locally but do NOT create/push the GitHub repo")

    plan = sub.add_parser("plan", help="(interactive) author DESIGN.md + tasks.yaml")
    _common(plan)
    plan.add_argument("--no-launch", action="store_true",
                      help="don't start Claude; just print the planning playbook path")

    queue = sub.add_parser("queue", help="linearize tasks.yaml -> submit the trundlr chain")
    _common(queue)
    queue.add_argument("--dry-run", action="store_true", help="print the chain, create nothing")
    queue.add_argument("--exec-cmd", help="command the runner invokes (default: raster)")

    build = sub.add_parser("build", help="run one coding task (LLM implements/authors)")
    _common(build)
    build.add_argument("task", help="task id, e.g. M2.T2 or P0.M2")
    build.add_argument("--dry-run", action="store_true", help="print the prompt and exit")
    build.add_argument("--max-attempts", type=int, default=0, help="override repair attempts")

    test = sub.add_parser("test", help="run a gate or unit-test assessment (no LLM)")
    _common(test)
    test.add_argument("id", help="gate id (e.g. G2) or task id (e.g. M2.T1)")
    test.add_argument("--dry-run", action="store_true", help="print the command and exit")

    lint = sub.add_parser("lint", help="cross-reference linter over the frozen test suite")
    _common(lint)

    freeze_review = sub.add_parser("freeze-review",
                                   help="pre-queue gate: lint + executed red-before-green over the frozen suite")
    _common(freeze_review)
    harden = sub.add_parser("harden",
                            help="after a module passes: plant wrong versions of its rules, add tests that catch them")
    harden.add_argument("module", help="module id, e.g. M2")
    _common(harden)

    handoff = sub.add_parser("handoff",
                             help="emit a Methods Digest (for raconteur) from DESIGN.md + tasks.yaml + frozen tests")
    _common(handoff)
    handoff.add_argument("--out", "-o", help="output path (default: {root}/code/output/{YYMMDD}_{slug}_methods_ra.md)")
    handoff.add_argument("--dry-run", action="store_true", help="print the digest to stdout, write nothing")

    odd = sub.add_parser("odd",
                         help="write the ODD protocol for an ABM (end of build; the paper's appendix)")
    _common(odd)
    odd.add_argument("--out", "-o", help="output path (default: {root}/code/output/{YYMMDD}_{slug}_odd_ra.md)")
    odd.add_argument("--dry-run", action="store_true", help="print the protocol to stdout, write nothing")
    odd.add_argument("--force", action="store_true",
                     help="write one even though raster.yaml does not say `kind: abm`")

    return ap


def main(argv=None) -> int:
    runlog.stamp_output()
    args = build_parser().parse_args(argv)
    if args.cmd == "init":
        from raster.init import run_init
        return run_init(args)
    if args.cmd == "plan":
        from raster.plan import run_plan
        return run_plan(args)
    if args.cmd == "queue":
        from raster.queue import run_queue
        return run_queue(args)
    if args.cmd == "build":
        from raster.build import run_build
        return run_build(args)
    if args.cmd == "test":
        from raster.assess import run_assess
        return run_assess(args)
    if args.cmd == "lint":
        from raster.freezelint import run_lint
        return run_lint(args)
    if args.cmd == "harden":
        from raster.harden import run_harden
        return run_harden(args)
    if args.cmd == "freeze-review":
        from raster.freeze_review import run_freeze_review
        return run_freeze_review(args)
    if args.cmd == "handoff":
        from raster.report import run_report
        return run_report(args)
    if args.cmd == "odd":
        from raster.odd import run_odd
        return run_odd(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

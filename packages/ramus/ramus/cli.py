"""ramus CLI — one verb, `init`."""
from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        prog="ramus",
        description="ramus — the preregistration half of the experiment workflow. From the "
                    "minted literature review and the project brief it co-designs the research "
                    "questions and the analytical approach, and specifies what raster must build.")
    sub = p.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="open or roll a research cycle and run the design session")
    init.add_argument("-C", "--dir", default=".", help="project directory (default: cwd)")
    init.add_argument("--name", help="project name (default: derived from the working-dir name)")
    init.add_argument("--brief", help="starting research brief (else from the prior spec / project)")
    init.add_argument("--new-cycle", action="store_true",
                      help="open a new datestamped cycle; the current one's docs stay beside it, superseded")
    init.add_argument("--no-launch", action="store_true",
                      help="scaffold and write the prompt, but do not launch the session")
    init.add_argument("--model", default="", help="override the design-session model")
    design = sub.add_parser(
        "design",
        help="bind the methods and plan the study — the session AFTER the methods review")
    design.add_argument("-C", "--dir", default=".", help="project directory (default: cwd)")
    design.add_argument("--no-launch", action="store_true",
                        help="write the prompt but do not launch the session")
    design.add_argument("--model", default="", help="override the session model")

    args = p.parse_args(argv)
    if args.command == "init":
        from ramus.init import run_init
        return run_init(args)
    if args.command == "design":
        from ramus.design import run_design
        return run_design(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())

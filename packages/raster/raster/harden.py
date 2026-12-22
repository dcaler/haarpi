"""`raster harden <module>`: strengthen a module's tests once its code exists (bake-off B4, lever B;
Cale, 2026-12-22: after each module, before the next builds on it).

Phase 0 tests are written before any code, so nothing can show the model which bugs they miss. Once a
module's implementation has passed its frozen tests, this step tries to break that code on purpose,
the way MuTAP, MutGen and Meta's ACH do (references in PLAN_raster_b4.html):

  1. wrong versions   for each of the plan's rules (raster/rules.py), the model writes one or two
                      plausible wrong versions of the code that implements it, as exact edits;
  2. survivors        each edit is applied to a scratch copy and the module's tests are run; an edit
                      they catch is dropped, one they miss is a blind spot;
  3. a catching test  for each blind spot the model writes one test, tagged with the rule. It is kept
                      only if it passes on the real code and fails on the wrong version;
  4. the plan check   a test pins whatever the code does, right or wrong (the test oracle problem), so a
                      model from another family must agree that the rule says what the test asserts.

The kept tests go in tests/harden_<module>.py, a file no task delivers, so no implementation task can
edit it: from here on they are frozen like Phase 0's. The frozen Phase 0 files are never touched. What
happened is written to .haarpi/raster/harden/<module>.report.json (the bench reads it).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from raster import execlib, ollama, rules as rules_mod, worktree
from raster.runlog import fmt_secs, log
from raster.spec import find_task, load_project, module_by_id

MUTANTS_PER_RULE = int(os.environ.get("RASTER_HARDEN_MUTANTS", 2))
TEST_ATTEMPTS = int(os.environ.get("RASTER_HARDEN_ATTEMPTS", 2))
RUN_TIMEOUT = int(os.environ.get("RASTER_HARDEN_TIMEOUT", 600))
# In raster's own flow the module's tests pass on its code (its gate did). On the bake-off bench the
# "implementation" is the reference build, which fails some of a run's tests; with this set, those
# tests are set aside (deselected) rather than the step refusing to run.
SET_ASIDE_FAILING = os.environ.get("RASTER_HARDEN_SET_ASIDE_FAILING", "0") not in ("0", "false", "no", "")
_DESELECT: list[str] = []


# ── what the module is ──────────────────────────────────────────────────────────

def module_parts(project, mid: str):
    """(rules, {product file: [rules]}, the module's test files, the hardening file) for module `mid`."""
    module = module_by_id(project.spec, mid) or {}
    _, p0 = find_task(project.spec, f"P0.{mid}")
    rs = (rules_mod.load(project, f"P0.{mid}") or (rules_mod.task_rules(project, p0) if p0 else []))
    targets, gate = rules_mod.test_targets(project, p0) if p0 else ({}, None)
    all_products = [p for ps in targets.values() for p in ps if p.endswith(".py")]
    by_file: dict[str, list] = {}
    for r in rs:
        prods = [p for p in targets.get(r.test_file, all_products) if p.endswith(".py")] or all_products
        for p in prods:
            by_file.setdefault(p, []).append(r)
    tests = [str((t.get("unit_test") or {}).get("file", "")).lstrip("/") for t in module.get("tasks", [])]
    tests = [t for t in tests if t]
    if gate:
        tests.append(gate)
    return rs, by_file, tests, f"tests/harden_{mid.lower()}.py"


# ── running tests on the real code and on a wrong version ───────────────────────

def _copy(code: Path) -> Path:
    dst = Path(tempfile.mkdtemp(prefix="raster_harden_")) / "code"
    shutil.copytree(code, dst, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"))
    return dst


def run_tests(code: Path, files: list[str], timeout: int = RUN_TIMEOUT) -> tuple[bool, str]:
    files = [f for f in files if (Path(code) / f).is_file()]
    if not files:
        return True, "no tests"
    files = [f for f in files if f not in _DESELECT]
    cmd = [sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", *files]
    for node in _DESELECT:
        if "::" in node:
            cmd += ["--deselect", node]
    try:
        p = subprocess.run(cmd, cwd=code, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s"
    return p.returncode == 0, p.stdout + p.stderr


def failing_tests(code: Path, files: list[str], timeout: int = RUN_TIMEOUT) -> list[str]:
    """Node ids that fail on this code, and whole files that do not collect."""
    files = [f for f in files if (Path(code) / f).is_file()]
    cmd = [sys.executable, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider", *files]
    try:
        p = subprocess.run(cmd, cwd=code, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return list(files)
    out = []
    for line in (p.stdout + p.stderr).splitlines():
        m = re.match(r"(?:FAILED|ERROR) (\S+?)(?: - .*)?$", line.strip())
        if m:
            out.append(m.group(1))
    return sorted(set(out))


def apply_edit(code: Path, edit: dict) -> bool:
    path = Path(code) / edit["file"]
    try:
        src = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if src.count(edit["old"]) != 1 or edit["old"] == edit["new"]:
        return False
    path.write_text(src.replace(edit["old"], edit["new"]), encoding="utf-8")
    return True


# ── asking ──────────────────────────────────────────────────────────────────────

def _json_list(text: str) -> list:
    m = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.S)
    raw = m.group(1) if m else text[text.find("["): text.rfind("]") + 1]
    try:
        out = json.loads(raw)
    except ValueError:
        return []
    return [d for d in out if isinstance(d, dict) and {"file", "old", "new"} <= set(d)]


def mutant_prompt(project, rule, product: str, source: str, n: int) -> str:
    return (
        f"You are testing the tests of the {project.name} project. Its plan (designdocs/DESIGN.md, "
        f"{rule.section}) states this rule:\n\n  {rule.id}: {rule.text}\n\n"
        f"Here is the implementation in {product}:\n```python\n{source}\n```\n\n"
        f"Write up to {n} plausible WRONG versions of this code, each breaking THIS rule the way a careful "
        "programmer might misread it (> for >=, 4 neighbours for 8, uncapped for capped, one side updated "
        "instead of both, off by one). Each must still run, and must change some result the rule "
        "governs. Give each as an exact edit: `old` is a snippet copied character for character from the "
        "file, occurring exactly once; `new` replaces it.\n\n"
        "Answer with a JSON list only:\n"
        f'```json\n[{{"file": "{product}", "old": "...", "new": "...", "why": "which reading of the rule this is"}}]\n```\n'
        "If no part of this file implements the rule, answer []."
    )


def test_prompt(project, rule, edit: dict, harden_file: str, current: str, helpers: str) -> str:
    return "\n\n".join(p for p in [
        f"You are writing a frozen pytest test for the {project.name} project.",
        execlib.output_contract(project.package, project.code.name),
        f"The plan (designdocs/DESIGN.md, {rule.section}) states:\n  {rule.id}: {rule.text}",
        f"This wrong version of {edit['file']} breaks that rule, and every existing test still passes:\n"
        f"```\n- {edit['old']}\n+ {edit['new']}\n```\n({edit.get('why', '')})",
        f"Write ONE test that passes on the real code and FAILS on this wrong version, asserting what the "
        f"rule states (not whatever the current code happens to do beyond it). Tag it "
        f'`@pytest.mark.rule("{rule.id}")`. Add it to {harden_file} and return the WHOLE file, keeping '
        "everything already in it unchanged. Do not change any other file.",
        f"## {harden_file} as it stands\n```python\n{current}\n```" if current else
        f"{harden_file} does not exist yet: write it with the imports it needs.",
        f"## The module's existing tests (reuse their helpers and fixtures' style)\n{helpers}" if helpers else "",
    ] if p)


def check_prompt(rule, test_src: str) -> str:
    return (
        "A test was written to check one rule of a software plan. Decide whether the test asserts what "
        "the rule states, or what follows from it, and nothing the rule does not say.\n\n"
        f"Rule ({rule.section}): {rule.text}\n\nTest:\n```python\n{test_src}\n```\n\n"
        "Answer YES or NO on the first line, then one sentence why. NO if the test pins a value, order or "
        "behaviour the rule leaves open, or contradicts the rule."
    )


def _function_src(path: Path, rule_id: str) -> str:
    """The source of the test(s) tagged with this rule in the hardening file."""
    import ast
    try:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src)
    except (OSError, SyntaxError):
        return ""
    out = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(rule_id in rules_mod._mark_ids(d) for d in node.decorator_list):
                out.append(ast.get_source_segment(src, node) or "")
    return "\n\n".join(out)


# ── the step ────────────────────────────────────────────────────────────────────

def run_harden(args) -> int:
    project = load_project(args.dir)
    mid = args.module
    main = project
    wt = worktree.open_for(project, f"H{mid}")
    rc = 1
    try:
        rc = harden(wt or project, main, mid)
        return rc
    finally:
        if wt is not None:
            worktree.close(main, wt, keep=rc != 0)


def _models(project) -> tuple[str, str]:
    ladder = project.ladder()
    hardener = project.model_for(ladder[-1]["worker"]) if ladder else project.model_for("strong")
    checker = (project.meta.get("workers") or {}).get("checker") or os.environ.get("RASTER_CHECKER")
    return hardener, checker or hardener


def harden(project, main, mid: str) -> int:
    code = Path(project.code)
    rs, by_file, tests, hfile = module_parts(project, mid)
    hardener, checker = _models(project)
    host = project.ollama_host()
    t0 = time.monotonic()
    report = {"module": mid, "hardener": hardener, "checker": checker, "rules": len(rs),
              "mutants": [], "kept": [], "dropped_by_check": [], "failed_asks": 0}
    if not rs:
        log(f"harden {mid}: no rules for this module in the plan — nothing to do")
        return _finish(project, main, mid, report, t0, hfile, kept=False)
    _DESELECT.clear()
    ok, out = run_tests(code, tests + [hfile])
    if not ok and SET_ASIDE_FAILING:
        _DESELECT.extend(failing_tests(code, tests + [hfile]))
        report["set_aside"] = list(_DESELECT)
        log(f"  harden {mid}: {len(_DESELECT)} test(s)/file(s) fail on this code and are set aside")
        ok, out = run_tests(code, tests + [hfile])
    if not ok:
        log(f"FAILED harden {mid}: the module's own tests fail on its code, so a wrong version cannot be "
            f"told from the right one:\n{out[-2000:]}")
        return 1
    if checker == hardener:
        log(f"  harden {mid}: WARNING no checker from another family is set (meta.workers.checker or "
            f"RASTER_CHECKER); {hardener} checks its own tests")
    log(f"START harden {mid}: {len(rs)} rules over {len(by_file)} file(s); hardener {hardener}, checker {checker}")
    helpers = "\n\n".join(f"### {t}\n```python\n{execlib.read_if_exists(project, t)[:4000]}\n```"
                          for t in tests[:2] if execlib.read_if_exists(project, t))
    for product, prs in by_file.items():
        source = execlib.read_if_exists(project, product)
        if not source:
            continue
        for rule in prs:
            reply = ollama.chat(host, hardener, [{"role": "user", "content":
                                mutant_prompt(project, rule, product, source, MUTANTS_PER_RULE)}],
                                label=f"H{mid} {rule.id} wrong versions", think=True)
            edits = [e for e in _json_list(reply) if e["file"] == product][:MUTANTS_PER_RULE]
            for e in edits:
                rec = {"rule": rule.id, "file": product, "why": e.get("why", ""), "status": ""}
                report["mutants"].append(rec)
                scratch = _copy(code)
                try:
                    if not apply_edit(scratch, e):
                        rec["status"] = "not applicable"
                        continue
                    passed, _ = run_tests(scratch, tests + [hfile])
                    if not passed:
                        rec["status"] = "caught by existing tests"
                        continue
                    rec["status"] = "survived"
                    log(f"  {rule.id}: a wrong version survives ({e.get('why', '')[:80]}) — asking for a test")
                    rec["status"] = _catch(project, host, hardener, checker, rule, e, hfile, helpers,
                                           scratch, tests, report)
                finally:
                    shutil.rmtree(scratch.parent, ignore_errors=True)
    return _finish(project, main, mid, report, t0, hfile, kept=bool(report["kept"]))


def _catch(project, host, hardener, checker, rule, edit, hfile, helpers, scratch, tests, report) -> str:
    code = Path(project.code)
    before = execlib.read_if_exists(project, hfile) or ""
    had = rules_mod.test_names(code / hfile) if before else set()
    feedback = None
    for attempt in range(1, TEST_ATTEMPTS + 1):
        msgs = [{"role": "user", "content": test_prompt(project, rule, edit, hfile, before, helpers)}]
        if feedback:
            msgs.append({"role": "user", "content": feedback})
        files = execlib.parse_files(ollama.chat(host, hardener, msgs, label=f"{rule.id} test a{attempt}", think=True))
        if hfile not in files:
            feedback = f"Return {hfile} in full, in the required FILE format."
            continue
        (code / hfile).parent.mkdir(parents=True, exist_ok=True)
        (code / hfile).write_text(files[hfile], encoding="utf-8")
        lost = had - rules_mod.test_names(code / hfile)
        ok_real, out_real = run_tests(code, [hfile])
        shutil.copy(code / hfile, Path(scratch) / hfile)
        ok_wrong, _ = run_tests(scratch, [hfile])
        problems = []
        if lost:
            problems.append(f"the file lost test(s) it had: {', '.join(sorted(lost))}")
        if not ok_real:
            problems.append(f"it fails on the real code:\n{out_real[-2500:]}")
        if ok_wrong:
            problems.append("it still passes on the wrong version, so it does not catch it")
        if rule.id not in rules_mod.tagged(code / hfile):
            problems.append(f'no test is tagged @pytest.mark.rule("{rule.id}")')
        if not problems:
            src = _function_src(code / hfile, rule.id)
            verdict = str(ollama.chat(host, checker, [{"role": "user", "content": check_prompt(rule, src)}],
                                      label=f"{rule.id} plan check")).strip()
            if verdict.upper().startswith("YES"):
                report["kept"].append({"rule": rule.id, "why": edit.get("why", ""), "check": verdict[:300]})
                log(f"  {rule.id}: test kept (catches it; {checker}: {verdict[:80]})")
                return "caught by a new test"
            report["dropped_by_check"].append({"rule": rule.id, "check": verdict[:300]})
            log(f"  {rule.id}: test dropped at the plan check ({checker}: {verdict[:100]})")
            _put_back(code / hfile, before)
            return "new test dropped at the plan check"
        _put_back(code / hfile, before)
        feedback = "Not accepted:\n" + "\n".join(f"- {p}" for p in problems)
    report["failed_asks"] += 1
    return "no accepted test"


def _put_back(path: Path, before: str) -> None:
    if before:
        path.write_text(before, encoding="utf-8")
    elif path.exists():
        path.unlink()


def _finish(project, main, mid, report, t0, hfile, kept: bool) -> int:
    report["seconds"] = round(time.monotonic() - t0)
    st = [m["status"] for m in report["mutants"]]
    report["summary"] = {s: st.count(s) for s in sorted(set(st))}
    p = Path(main.root) / ".haarpi" / "raster" / "harden" / f"{mid}.report.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(report, indent=1))
    log(f"harden {mid}: {report['summary']}; {len(report['kept'])} test(s) kept, "
        f"{len(report['dropped_by_check'])} dropped at the plan check ({fmt_secs(report['seconds'])})")
    if kept:
        msg = f"H{mid} (harden): {len(report['kept'])} test(s) that catch wrong versions of the plan's rules"
        if project is main:
            execlib.git_commit_push(project, msg)
        elif not worktree.land(main, project, msg):
            log(f"FAILED harden {mid}: the commit does not apply onto main")
            return 1
    log(f"DONE harden {mid}")
    return 0

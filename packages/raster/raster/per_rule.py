"""Phase 0 authored as a chain of small asks, one group of the plan's rules at a time (bake-off B4,
lever A; Cale, 2026-12-22).

B3 asked for a module's tests in one reply and got tests that were mostly right but left out rules
the plan states once, in a bullet (M2 caught 5 of 15 planted bugs). Here each rule is put to the
model on its own and checked:

  1. skeleton   every test file the task delivers: docstring, imports from the plan's modules,
                shared constants and helpers, no tests yet;
  2. rules      one ask per group of a few rules (rules.groups): the current file, the rules verbatim,
                tests tagged @pytest.mark.rule("M2.R7") with the rules they pin;
  3. spec       one ask per file for what its task spec (or the module gate's spec) asks beyond the
                rules, so nothing the old single ask covered is lost;
  4. coverage   the task passes only if every rule has a tagged test, the tests collect and they fit
                the plan (plan_api.plan_problems).

Every ask returns its file in full and is accepted only if the file still collects, fits the plan,
keeps every test it had and tags every rule it was given; otherwise the file goes back to what it
was and the ask is retried (up to ASK_ATTEMPTS, climbing the ladder as build.py does). A failed ask
does not stop the chain: its rules are left uncovered and the coverage check fails the task at the end.

Switched on per project by `meta.authoring.per_rule: true` in tasks.yaml, or RASTER_PER_RULE=1.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from raster import execlib, ollama, plan_api, rules as rules_mod, worktree
from raster.runlog import fmt_secs, log
from raster.spec import module_by_id

ASK_ATTEMPTS = int(os.environ.get("RASTER_ASK_ATTEMPTS", 3))
ASK_EXCERPT_CHARS = int(os.environ.get("RASTER_ASK_EXCERPT_CHARS", 6000))

# The parts of execlib._AUTHOR_INSTRUCTIONS (15k chars, written for a whole module in one reply) that
# a few rules need; the ask is meant to be small enough to leave the window to reasoning.
_RULE_INSTRUCTIONS = (
    "You are AUTHORING FROZEN TESTS: implementation tasks cannot edit them, and the implementation does "
    "not exist yet, so the tests must import and collect cleanly now and FAIL until it is written.\n"
    "- Use concrete, hand-computed expected values. Re-derive each one by hand from the rule's own formula "
    "and double-check it; every count must equal the thing it counts.\n"
    "- Pick cases where a plausible WRONG reading of the rule gives a different result (> vs >=, 4 vs 8 "
    "neighbours, capped vs uncapped, one-sided vs both), so the test tells them apart.\n"
    "- An invariant alone (\"stays within bounds\") passes for many wrong implementations: pair it with a "
    "case that checks the exact value.\n"
    "- Keep golden values as importable module-level constants (GOLDEN_X = ...), not fixtures.\n"
    "- pytest.mark.parametrize: the number of names must equal the arity of each row.\n"
    "- Construct product objects exactly as the plan's signatures say, importing from the plan's modules.")


def enabled(project) -> bool:
    env = os.environ.get("RASTER_PER_RULE")
    if env is not None:
        return env not in ("0", "false", "no", "")
    return bool(((project.meta or {}).get("authoring") or {}).get("per_rule"))


# ── prompts ─────────────────────────────────────────────────────────────────────

_TAG = ('Tag each test with the rule(s) it pins: `@pytest.mark.rule("{eg}")` directly above the test '
        'function (several ids in one mark if one test pins several rules). A test may pin a rule only if '
        'it would FAIL for an implementation that breaks that rule: assert the behaviour the rule states, '
        'with a concrete case where a plausible wrong version gives a different result.')


def _header(project, task) -> list[str]:
    desc = f" ({project.description})" if project.description else ""
    return [f"You are an expert Python engineer writing frozen pytest tests for the {project.name} "
            f"project{desc}.",
            execlib.output_contract(project.package, project.code.name),
            f"## Task {task['id']}: {task['title']}"]


def _excerpt(project, product_files: list[str], cap: int = ASK_EXCERPT_CHARS) -> str:
    text = plan_api.design_excerpt(plan_api.design_text(project.code), product_files, cap=cap)
    if not text:
        return ""
    return ("## The plan's interfaces (designdocs/DESIGN.md): BINDING. Import from exactly these module "
            "paths and use exactly these names, signatures, field names and types; a test that departs "
            "from them is rejected even if it collects.\n" + text)


def skeleton_prompt(project, task, files: list[str], product: list[str], rules: list) -> str:
    listing = "\n".join(f"- {r.id} ({r.test_file}): {r.text}" for r in rules)
    parts = _header(project, task) + [
        f"Specification:\n{task['spec']}",
        "## This step: the SKELETON only\n"
        f"Write each of these test files: {files}. Each holds a module docstring, the imports its tests "
        "will need (product names from exactly the plan's module paths), and the shared module-level "
        "constants and helpers its tests will use. Write NO test functions yet: the tests are written in "
        "later steps, a few of the plan's rules at a time, and added to these files. The rules they will "
        "cover are listed below so the helpers fit them.",
        "## The rules the tests will cover\n" + listing,
        _excerpt(project, product, cap=plan_api.MAX_EXCERPT_CHARS),
    ]
    digest = execlib.package_api_digest(project, set())
    if digest:
        parts.append("## Existing package API (signatures):\n" + digest)
    return "\n\n".join(p for p in parts if p)


def rule_context(project, group: list, cap: int = ASK_EXCERPT_CHARS) -> str:
    """The part of DESIGN.md a group of rules comes from: its section's shared bullets and the block or
    bullet each rule sits in (a whole section such as §3.3's three models is 15k chars)."""
    from raster.plan_api import _sections
    design = plan_api.design_text(project.code)
    body = next((b for h, b in _sections(design) if h.lstrip("# ").strip() == group[0].section), "")
    if not body:
        return ""
    head, _, rest = body.partition("\n")
    keep = [head]
    for label, text in rules_mod._items(rest):
        flat = " ".join(text.split())
        if not label or any(r.text[:50] in flat for r in group):
            keep.append(("- " if not text.startswith("**") else "") + text)
    out = "\n".join(keep)
    return out if len(out) <= cap else out[:cap] + "\n…(cut; the rest is in designdocs/DESIGN.md)"


def rules_prompt(project, task, test_file: str, current: str, group: list, product: list[str],
                 impl_spec: str) -> str:
    listing = "\n".join(f"- {r.id}: {r.text}" for r in group)
    ctx = rule_context(project, group)
    parts = _header(project, task) + [
        _RULE_INSTRUCTIONS,
        f"## This step: tests for {len(group)} rule(s) of the plan, in {test_file}\n"
        f"The plan (DESIGN.md, {group[0].section}) states:\n{listing}\n\n"
        + _TAG.format(eg=group[0].id)
        + f"\n\nAdd these tests to {test_file} and return the WHOLE file: keep every import, helper and "
        "test already in it, unchanged, and add the new tests. Do not write implementation.",
        f"## What the implementation task for this file is asked to build\n{impl_spec}" if impl_spec else "",
        f"## {test_file} as it stands\n```python\n{current}\n```",
        ("## Where these rules sit in the plan (designdocs/DESIGN.md): BINDING for names, signatures and "
         "module paths\n" + ctx) if ctx else _excerpt(project, product),
    ]
    return "\n\n".join(p for p in parts if p)


def spec_prompt(project, task, test_file: str, current: str, spec: str, product: list[str]) -> str:
    parts = _header(project, task) + [
        _RULE_INSTRUCTIONS,
        f"## This step: what the specification asks beyond the plan's rules, in {test_file}\n"
        f"{test_file} already tests the plan's rules one by one. Read this specification and add tests for "
        "any behaviour it asks for that no test in the file checks yet (an end-to-end case, a stated "
        "anti-pattern, a worked example). If everything is already tested, return the file unchanged. "
        "Return the WHOLE file: keep every import, helper and test already in it, unchanged.\n\n"
        f"Specification:\n{spec}",
        f"## {test_file} as it stands\n```python\n{current}\n```",
        _excerpt(project, product),
    ]
    return "\n\n".join(p for p in parts if p)


# ── one ask, checked ────────────────────────────────────────────────────────────

class Asker:
    """Runs the asks of one Phase 0 task in one checkout, with build.py's ladder and checks."""

    def __init__(self, project, main, args, task, ladder, start, unit_cmd, owners, stub_pkg):
        from raster.build import resolve_rung, rung_index, ESCALATE_AFTER
        self.p, self.main, self.args, self.task = project, main, args, task
        self.ladder, self.start, self.unit_cmd = ladder, start, unit_cmd
        self.owners, self.stub_pkg = owners, stub_pkg
        self._resolve, self._rung, self._esc = resolve_rung, rung_index, ESCALATE_AFTER
        self.host = project.ollama_host()
        self.log: list[dict] = []

    def _read(self, rel: str) -> str:
        return execlib.read_if_exists(self.p, rel) or ""

    def _restore(self, before: dict[str, str]) -> None:
        for rel, text in before.items():
            path = Path(self.p.code) / rel
            if text:
                path.write_text(text, encoding="utf-8")
            elif path.exists():
                path.unlink()

    def ask(self, name: str, prompt: str, allowed: list[str], keep_names: dict[str, set],
            must_tag: list = ()) -> bool:
        """One ask: up to ASK_ATTEMPTS replies, each written, collected, linted and checked against
        what the file had to keep and tag. True once one passes; on failure the files are restored."""
        before = {rel: self._read(rel) for rel in allowed}
        feedback = None
        t0 = time.monotonic()
        for attempt in range(1, ASK_ATTEMPTS + 1):
            idx = self._rung(self.start, attempt, self._esc, len(self.ladder))
            worker_key, think = self._resolve(self.ladder, idx, self.task, True, self.p.meta)
            model = self.p.model_for(worker_key)
            log(f"--- {self.task['id']} {name}: attempt {attempt}/{ASK_ATTEMPTS} (model={model}, think={think})")
            messages = [{"role": "user", "content": prompt}]
            if feedback:
                messages.append({"role": "user", "content": feedback})
            reply = ollama.chat(self.host, model, messages, label=f"{self.task['id']} {name} a{attempt}", think=think)
            files = execlib.parse_files(reply)
            stray = [f for f in files if f not in allowed]
            files = {f: c for f, c in files.items() if f in allowed}
            if not files:
                diag = execlib.parse_diagnostics(reply, files)
                log(f"  {name}: no usable file in a {len(reply)}-char reply "
                    f"({execlib.parse_failure_reason(diag)}{'; only ' + str(stray) if stray else ''})")
                feedback = (execlib.reprompt_for_parse_failure(diag, self.p.code.name)
                            + f"\nReturn only these file(s): {allowed}.")
                continue
            written = execlib.write_files(self.p, files, allow_tests=True, owners=self.owners,
                                          task_id=self.task["id"]) or []
            problems = self._check(written, keep_names, must_tag)
            if not problems:
                log(f"  {name}: PASS on attempt {attempt} ({fmt_secs(time.monotonic() - t0)})")
                self.log.append({"ask": name, "ok": True, "attempts": attempt,
                                 "seconds": round(time.monotonic() - t0),
                                 "answered_after": getattr(reply, "answered_after", "")})
                return True
            log(f"  {name}: {len(problems)} problem(s): " + " | ".join(problems[:6]))
            self._restore(before)
            feedback = ("Your file(s) were not accepted. Fix each of these and return the WHOLE file(s) "
                        "again:\n" + "\n".join(f"- {p}" for p in problems[:30]))
        log(f"  {name}: FAILED after {ASK_ATTEMPTS} attempts; the file(s) are back as they were")
        self.log.append({"ask": name, "ok": False, "attempts": ASK_ATTEMPTS,
                         "seconds": round(time.monotonic() - t0)})
        return False

    def _check(self, written: list[str], keep_names: dict[str, set], must_tag) -> list[str]:
        ok, output = execlib.run_test(self.p, self.unit_cmd, stub_pkg=self.stub_pkg,
                                      timeout=self.task.get("budget"))
        if not ok:
            return [f"the tests do not collect: {execlib.summarize_pytest(output)}\n"
                    f"{output[-3000:]}"]
        problems = list(plan_api.plan_problems(self.p, written))
        code = Path(self.p.code)
        for rel, names in keep_names.items():
            lost = sorted(names - rules_mod.test_names(code / rel))
            if lost:
                problems.append(f"{rel} lost test(s) it already had: {', '.join(lost)}. Keep every "
                                f"existing test unchanged and add to it.")
            had = keep_names.get(f"{rel}#tags", set())
            lost_tags = sorted(had - set(rules_mod.tagged(code / rel)))
            if lost_tags:
                problems.append(f"{rel} lost the rule tag(s) {', '.join(lost_tags)}; keep them.")
        for r in must_tag:
            if r.id not in rules_mod.tagged(code / r.test_file):
                problems.append(f'no test in {r.test_file} is tagged @pytest.mark.rule("{r.id}"): '
                                f'write one that fails if this is broken: {r.text}')
        return problems


def _keep(code: Path, rels: list[str]) -> dict[str, set]:
    out: dict[str, set] = {}
    for rel in rels:
        out[rel] = rules_mod.test_names(code / rel)
        out[f"{rel}#tags"] = set(rules_mod.tagged(code / rel))
    return out


# ── the chain ───────────────────────────────────────────────────────────────────

def run(project, main, args, module, task, ladder, start, unit_cmd, owners, stub_pkg,
        rules: list) -> int:
    """Author a Phase 0 task as the chain of asks; 0 on a pass (committed and landed), 1 otherwise."""
    code = Path(project.code)
    targets, gate = rules_mod.test_targets(project, task)
    files = [str(d).lstrip("/") for d in task.get("deliverables", []) if str(d).lstrip("/").startswith("tests/")]
    suffix = task["id"].split(".", 1)[1]
    target = module_by_id(project.spec, suffix) or {}
    product = [p for ps in targets.values() for p in ps]
    impl_specs = {}
    for t in target.get("tasks", []):
        tf = str((t.get("unit_test") or {}).get("file", "")).lstrip("/")
        impl_specs[tf] = (impl_specs.get(tf, "") + "\n" + f"{t['id']} {t.get('title', '')}: {t.get('spec', '')}"
                          + (f"\n  test_notes: {t['test_notes']}" if t.get("test_notes") else "")).strip()
    if gate:
        impl_specs[gate] = f"Module gate {target.get('gate', {}).get('id', '')}: {target.get('gate', {}).get('spec', '')}"
    rules_mod.save(main, task["id"], rules)
    a = Asker(project, main, args, task, ladder, start, unit_cmd, owners, stub_pkg)
    grouped = rules_mod.groups(rules)
    log(f"START build={task['id']} ({task['title']}): AUTHOR tests rule by rule: {len(rules)} rules in "
        f"{len(grouped)} group(s) over {len(files)} file(s), then one spec ask per file")
    t0 = time.monotonic()

    if not a.ask("skeleton", skeleton_prompt(project, task, files, product, rules), files + _golden(files),
                 {}):
        log(f"FAILED build={task['id']}: no skeleton was accepted, so no rule ask can run")
        _report(main, task, rules, a, code, t0, passed=False)
        return 1
    for i, g in enumerate(grouped, 1):
        tf = g[0].test_file
        prompt = rules_prompt(project, task, tf, a._read(tf), g, targets.get(tf, product),
                              impl_specs.get(tf, ""))
        a.ask(f"rules {i}/{len(grouped)} ({', '.join(r.id for r in g)})", prompt, [tf], _keep(code, [tf]), g)
    for tf in files:
        spec = impl_specs.get(tf)
        if not spec:
            continue
        a.ask(f"spec {tf}", spec_prompt(project, task, tf, a._read(tf), spec, targets.get(tf, product)),
              [tf], _keep(code, [tf]))

    missing = rules_mod.uncovered(code, rules)
    ok, output = execlib.run_test(project, unit_cmd, stub_pkg=stub_pkg, timeout=task.get("budget"))
    problems = plan_api.plan_problems(project, files) if ok else []
    passed = ok and not problems and not missing
    _report(main, task, rules, a, code, t0, passed=passed, missing=missing)
    if not ok:
        log(f"FAILED build={task['id']}: the finished tests do not collect: {execlib.summarize_pytest(output)}")
        return 1
    if problems:
        log(f"FAILED build={task['id']}: {len(problems)} line(s) contradict the plan: " + " | ".join(problems[:8]))
        return 1
    if missing:
        log(f"FAILED build={task['id']}: {len(missing)} of {len(rules)} rule(s) have no test: "
            + ", ".join(f"{r.id} ({r.text[:60]})" for r in missing[:12]))
        return 1
    msg = (f"{task['id']} (author tests, rule by rule): {task['title']}\n\n"
           f"{len(rules)} rules, each with a tagged test; {len(a.log)} asks.")
    if project is main:
        execlib.git_commit_push(project, msg)
    elif not worktree.land(main, project, msg):
        log(f"FAILED build={task['id']}: the tests passed, but the commit does not apply onto main")
        return 1
    log(f"DONE build={task['id']}: PASS, {len(rules)} rules covered in {fmt_secs(time.monotonic() - t0)}")
    return 0


def _golden(files: list[str]) -> list[str]:
    return [f for f in files if f.startswith("tests/golden/")]


def _report(main, task, rules, asker, code, t0, passed: bool, missing=None) -> None:
    """What the chain did, beside the rule list: the bench reads it (rules covered, asks, empty replies)."""
    missing = missing if missing is not None else rules_mod.uncovered(code, rules)
    p = rules_mod.rules_path(main, task["id"]).with_suffix(".report.json")
    p.write_text(json.dumps({
        "task": task["id"], "passed": passed, "rules": len(rules),
        "covered": len(rules) - len(missing), "uncovered": [r.id for r in missing],
        "asks": asker.log, "seconds": round(time.monotonic() - t0)}, indent=1))

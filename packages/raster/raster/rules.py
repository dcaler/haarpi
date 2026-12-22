"""The plan's rules, one by one, for the model writing a module's frozen tests (bake-off B4).

B3 (review 2363, 2026-12-22): the tests the models wrote were mostly right (qwen3.8: 80% passed on a
correct build) but caught about half the planted bugs, and the misses were rules DESIGN.md states
once, in a bullet: Moore neighbours, growback capped at capacity, "0 neighbours -> happy". Asked for a
whole module at once, a model tests the main behaviour and leaves those out. So:

  task_rules   the rules DESIGN.md states for the product files a Phase 0 task's tests cover, parsed,
               not model-extracted (a model could drop the very rules the tests drop), numbered
               M2.R1, M2.R2, ... and assigned to the test file that tests that product file. A rule
               the plan states for a whole section, not one file, goes to the module's gate.
  groups       the rules in asks of a few at a time, one test file and one section per group.
  uncovered    the coverage check: the rules no test is tagged with (@pytest.mark.rule("M2.R7")).
               A tag is cheap to fake, so it is only a check; planted-bug catch is what is scored.

The parse follows how raster's plans are written: ### sections whose headings name their files,
bullets (with their sub-bullets) and **Label** blocks (a model's paragraph and its bullets). A bullet
or block belongs to a file when it names it ("- `pkg/cohort.py`: ...", "(`pkg/run.py`)"), or when its
label is the file's name (**Schelling** -> schelling.py), or when its section's heading names that
file alone. Sentences inside one bullet are separate rules, and so are its sub-bullets.
"""
from __future__ import annotations

import ast
import builtins
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from raster.plan_api import _CONST, _SIG, _sections, design_text
from raster.spec import module_by_id

GROUP_SIZE = 4
_BUILTINS = set(dir(builtins))
MIN_WORDS = 3


@dataclass(frozen=True)
class Rule:
    id: str            # M2.R7
    test_file: str     # tests/test_schelling.py
    section: str       # "3.3 Models (`digipros/models/`, Mesa 3.5.4)"
    text: str          # verbatim from DESIGN.md


# ── which product file each test file tests ─────────────────────────────────────

def test_targets(project, task: dict) -> tuple[dict[str, list[str]], str | None]:
    """{test file: [product files it tests]} for the module a Phase 0 task freezes, and that module's
    gate file (None if it has none). From tasks.yaml: each implementation task's unit_test file tests
    that task's deliverables."""
    suffix = task["id"].split(".", 1)[1] if "." in task["id"] else ""
    target = module_by_id(project.spec, suffix) if suffix else None
    if not target:
        return {}, None
    mine = {str(d).lstrip("/") for d in task.get("deliverables", [])}
    out: dict[str, list[str]] = {}
    for t in target.get("tasks", []):
        tf = str((t.get("unit_test") or {}).get("file", "")).lstrip("/")
        if tf and (not mine or tf in mine):
            out.setdefault(tf, []).extend(str(d).lstrip("/") for d in t.get("deliverables", [])
                                          if not str(d).lstrip("/").startswith("tests/"))
    gate = str(((target.get("gate") or {}).get("integration_test") or {}).get("file", "")).lstrip("/") or None
    if gate and mine and gate not in mine:
        gate = None
    return out, gate


# ── splitting DESIGN.md into items and rules ────────────────────────────────────

def _items(body: str) -> list[tuple[str, str]]:
    """(label, text) for each top-level bullet and each **Label** block in a section body (the
    heading line removed). A block's own bullets belong to it."""
    lines = body.split("\n")
    items: list[list] = []          # [label, [lines]]
    block_label = ""
    for ln in lines:
        if not ln.strip():
            block_label = ""
            continue
        m = re.match(r"\*\*([^*]+)\*\*", ln)
        if m and not ln.startswith("-"):
            block_label = m.group(1).strip()
            items.append([block_label, [ln]])
        elif ln.startswith("- "):
            own = re.match(r"- \*\*([^*]+)\*\*", ln)        # a bullet that opens with its own label
            items.append([own.group(1).strip() if own else block_label, [ln[2:]]])
        elif items:
            items[-1][1].append(ln)
        else:
            items.append(["", [ln]])
    return [(lab, "\n".join(ls)) for lab, ls in items]


_PROTECT = re.compile(r"`[^`]*`|\([^()]*\)")


def split_rules(text: str) -> list[str]:
    """One item's rules: each sub-bullet, and each sentence (split at '. ' or '; ' before a capital,
    a backtick, a '*' or a '(' — never inside backticks or parentheses)."""
    parts: list[str] = []
    for chunk in re.split(r"\n\s*-\s+", text):
        chunk = " ".join(chunk.split())
        if not chunk:
            continue
        held: list[str] = []

        def hold(m):
            held.append(m.group(0))
            return f"\x00{len(held) - 1}\x00"
        masked = _PROTECT.sub(hold, chunk)
        for s in re.split(r"(?<=[.;])\s+(?=[A-Z`*(\x00])", masked):
            s = re.sub(r"\x00(\d+)\x00", lambda m: held[int(m.group(1))], s).strip()
            # a block's label alone ("**Schelling** (port of Library *Segregation*).") states nothing
            bare = re.sub(r"\*\*[^*]+\*\*|\([^()]*\)", " ", s)
            if len(re.findall(r"\w+", bare)) >= MIN_WORDS or "`" in bare:
                parts.append(s)
    return parts


def _names_file(text: str, path: str) -> bool:
    base = path.rsplit("/", 1)[-1]
    stem = base.rsplit(".", 1)[0]
    if base.endswith(".py") and re.search(r"`" + re.escape(stem) + r"\.[A-Za-z_]\w*\(", text):
        return True                               # `verify.v1(...)`: the module's own function
    return bool(re.search(r"`[^`\n]*\b" + re.escape(path) + r"[^`\n]*`", text)
                or re.search(r"`" + re.escape(base) + r"`", text)
                or re.search(r"[(\s,]`?" + re.escape(base) + r"`?[),\s:]", text))


def _label_is(label: str, path: str) -> bool:
    if not path.endswith(".py"):                  # **Schelling** is the model, not schelling.yaml
        return False
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
    lab = re.sub(r"[^a-z0-9]", "", label.lower())
    return bool(stem) and (lab == stem.replace("_", "") or lab.startswith(stem.replace("_", "")))


def _head_files(head: str) -> list[str]:
    return [t for t in re.findall(r"`([^`]+)`", head) if re.fullmatch(r"[\w/.]+\.py|[\w/]+/", t)]


def _spec_owner(text: str, specs: dict[str, str]) -> str | None:
    """The one test file whose implementation task's spec names what this item defines, if one does:
    a section that lists two files' functions without saying which holds which (§3.6 costs.py and
    omspell.py) is placed by tasks.yaml, which does."""
    names = {m.group(1) for m in _SIG.finditer(text)} | {m.group(1) for m in _CONST.finditer(text)}
    names = {n for n in names if not n.startswith("_") and n not in _BUILTINS}   # super(), __init__
    if not names:
        return None
    hits = {tf for tf, spec in specs.items() if any(re.search(r"\b" + re.escape(n) + r"\b", spec) for n in names)}
    return hits.pop() if len(hits) == 1 else None


def task_rules(project, task: dict, design: str | None = None) -> list[Rule]:
    """The numbered rules for a Phase 0 task, in plan order, each assigned to a test file."""
    targets, gate = test_targets(project, task)
    if not targets:
        return []
    design = design if design is not None else design_text(project.code)
    files = {p: tf for tf, ps in targets.items() for p in ps}
    suffix = task["id"].split(".", 1)[1]
    target = module_by_id(project.spec, suffix) or {}
    specs: dict[str, str] = {}
    for t in target.get("tasks", []):
        tf = str((t.get("unit_test") or {}).get("file", "")).lstrip("/")
        if tf in targets:
            specs[tf] = specs.get(tf, "") + "\n" + str(t.get("spec", ""))
    picked: list[tuple[str, str, str]] = []           # (test file, section, rule text)
    for head, body in _sections(design):
        if not head.startswith("### "):
            continue
        section = head.lstrip("# ").strip()
        # a heading's files decide an item that names none only when the heading names no file
        # outside this task (§3.9 lists seven modules; run.py's being among them says nothing)
        hf = _head_files(head)
        in_head = [p for p in files if _names_file(head, p)]
        if len(hf) > len(in_head) + sum(1 for t in hf if t.endswith("/")):
            in_head = []
        under_dir = [p for p in files if any(t.endswith("/") and p.startswith(t)
                                             for t in re.findall(r"`([^`]+/)`", head))]
        body_only = body.split("\n", 1)[1] if "\n" in body else ""
        for label, text in _items(body_only):
            first = text.split(":", 1)[0] if text.startswith("`") else text.split("\n", 1)[0]
            named = [p for p in files if _names_file(first, p)] or [p for p in files if _names_file(text, p)]
            by_label = [p for p in files if label and _label_is(label, p)]
            own = named or by_label
            if len(own) == 1:
                tf = files[own[0]]
            elif len({files[p] for p in own}) == 1 and own:
                tf = files[own[0]]
            elif own or in_head or under_dir:
                heads = set(in_head) | set(under_dir)
                tfs = {files[p] for p in heads}
                by_spec = _spec_owner(text, specs) if not own else None
                if len(tfs) == 1 and not own:
                    tf = tfs.pop()
                elif by_spec and (by_spec in tfs or own):
                    tf = by_spec
                elif gate:
                    tf = gate                     # the plan states it for several files at once
                else:
                    continue
            else:
                continue
            for r in split_rules(text):
                picked.append((tf, section, r))
    return [Rule(f"{suffix}.R{i}", tf, sec, txt) for i, (tf, sec, txt) in enumerate(picked, 1)]


def groups(rules: list[Rule], size: int = GROUP_SIZE) -> list[list[Rule]]:
    """Rules in asks of up to `size`, never mixing test files or sections."""
    out: list[list[Rule]] = []
    for r in rules:
        if out and len(out[-1]) < size and out[-1][0].test_file == r.test_file and out[-1][0].section == r.section:
            out[-1].append(r)
        else:
            out.append([r])
    return out


# ── the coverage check ──────────────────────────────────────────────────────────

def _mark_ids(deco) -> list[str]:
    """Rule ids in a `@pytest.mark.rule("M2.R7", ...)` decorator (or `@mark.rule`)."""
    if not isinstance(deco, ast.Call):
        return []
    f = deco.func
    if not (isinstance(f, ast.Attribute) and f.attr == "rule"):
        return []
    return [a.value for a in deco.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]


def tagged(path: Path) -> dict[str, list[str]]:
    """{rule id: [test functions tagged with it]} in one test file (classes and their methods too)."""
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return {}
    out: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for d in node.decorator_list:
                for rid in _mark_ids(d):
                    out.setdefault(rid, []).append(node.name)
            # pytestmark = pytest.mark.rule(...) inside a class or at module level
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets):
            vals = node.value.elts if isinstance(node.value, (ast.List, ast.Tuple)) else [node.value]
            for v in vals:
                for rid in _mark_ids(v):
                    out.setdefault(rid, []).append("pytestmark")
    return out


def uncovered(code: Path, rules: list[Rule]) -> list[Rule]:
    """The rules with no test tagged with them in their own test file."""
    seen: dict[str, dict] = {}
    out = []
    for r in rules:
        if r.test_file not in seen:
            seen[r.test_file] = tagged(Path(code) / r.test_file)
        if r.id not in seen[r.test_file]:
            out.append(r)
    return out


def test_names(path: Path) -> set[str]:
    """Every test function and test class name in a file (to check a rewrite kept them all)."""
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return set()
    return {n.name for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and n.name.startswith(("test", "Test"))}


# ── the rule list on disk, where the gate and the bench both read it ────────────

def rules_path(project, task_id: str) -> Path:
    return Path(project.root) / ".haarpi" / "raster" / "rules" / f"{task_id}.json"


def save(project, task_id: str, rules: list[Rule]) -> Path:
    p = rules_path(project, task_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps([asdict(r) for r in rules], indent=1, ensure_ascii=False))
    return p


def load(project, task_id: str) -> list[Rule]:
    try:
        return [Rule(**d) for d in json.loads(rules_path(project, task_id).read_text())]
    except (OSError, ValueError, TypeError):
        return []

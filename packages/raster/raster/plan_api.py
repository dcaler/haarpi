"""The plan's interfaces, held against the frozen tests (raster fix 10, review 2335, 2026-12-19).

In the raster bake-off, 275 of 293 frozen-test failures against a correct build contradicted the
plan: wrong module paths, `RunMeta(n_steps=…)` where DESIGN §3.1 says `n_ticks`, a logger built
without the `run_id` the plan requires. Raster's gate passed those tasks, because it checked only
that the tests collect. So:

  design_excerpt   the DESIGN.md sections that name the files a module builds, shown to the
                   model writing that module's tests (it used to see only the task specs);
  lint_interfaces  a check of each test file a Phase 0 task writes: every name imported from the
                   product package must be one the plan defines, and every call to a function or
                   class whose signature DESIGN.md gives must fit it (no unknown keyword, not too
                   many positional arguments, every required argument given). A call inside
                   `pytest.raises` is left alone: it may be wrong on purpose.

An import must also come from the module the plan puts the name in (the ### heading's file):
B2 (2026-12-20) imported MODEL_REGISTRY from digipros.registry where §3.3 puts it under
digipros/models/, and the name-only check let it through.

A Phase 0 task passes only when its tests collect AND these checks are clean (build.py).
"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

MAX_EXCERPT_CHARS = 16000


def design_text(code: Path) -> str:
    p = Path(code) / "designdocs" / "DESIGN.md"
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return ""


def plan_text(code: Path) -> str:
    """DESIGN.md and tasks.yaml together: every name the plan defines is in one of them."""
    t = Path(code) / "designdocs" / "tasks.yaml"
    try:
        tasks = t.read_text(encoding="utf-8")
    except OSError:
        tasks = ""
    return design_text(code) + "\n" + tasks


# ── what the model writing the tests is shown ───────────────────────────────────

def _sections(design: str) -> list[tuple[str, str]]:
    """(heading line, the section's text) for every ## and ### heading."""
    marks = [m for m in re.finditer(r"^#{2,3} .*$", design, re.M)]
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(design)
        out.append((m.group(0), design[m.start():end].rstrip()))
    return out


def spec_refs(text: str, package: str) -> tuple[list[str], list[str]]:
    """What a task's own text points at in the plan: the product modules it names
    (`digipros.schema.Run` -> digipros/schema.py, and digipros/schema/ in case it is a package)
    and the DESIGN sections it cites (§3.1). For a task that builds no product file, such as the
    shared fixtures task P0.T0: its excerpt cannot come from its deliverables, so it comes from
    these (bake-off B2, 2026-12-20: T0 was held to Run(...) and RunMeta(...) it was never shown)."""
    paths: set[str] = set()
    for m in re.finditer(r"\b" + re.escape(package) + r"((?:\.[A-Za-z_]\w*)+)", text or ""):
        parts = m.group(1).strip(".").split(".")
        for i in range(1, len(parts) + 1):
            paths.add("/".join([package, *parts[:i]]) + ".py")
    secs = sorted(set(re.findall(r"§\s*(\d+(?:\.\d+)*)", text or "")))
    return sorted(paths), secs


def design_excerpt(design: str, paths: list[str], cap: int = MAX_EXCERPT_CHARS,
                   sections: list[str] | None = None) -> str:
    """The DESIGN.md subsections that name any of `paths` (the module's deliverables) or whose
    heading is one of `sections` (§ numbers such as "3.1"), then the rest of the ## section around
    them, opened by its heading so a rule stated there ("every task uses exactly these") travels
    with them. Empty when nothing matches."""
    paths = [str(p).lstrip("/") for p in paths if str(p).endswith(".py") and not str(p).startswith("tests/")]
    sections = list(sections or [])
    if not design or not (paths or sections):
        return ""
    toks = set()
    for p in paths:
        toks |= {p, p.rsplit("/", 1)[-1]}
        if p.count("/") >= 2:                 # a subpackage (pkg/models/x.py), never the package root
            toks.add(p.rsplit("/", 1)[0] + "/")
    pats = [re.compile(r"`[^`\n]*" + re.escape(t) + r"[^`\n]*`") for t in toks]
    # The module's own subsections first, then the rest of each ## section they sit in: the types
    # a module takes are often defined in a sibling (distances take the registry's Vocabulary and
    # the coder's CodedLife, and the bake-off's tests got both wrong, 2026-12-19).
    groups: list[list] = []                 # [parent (head, opening), [(body, matched)]]
    for head, body in _sections(design):
        if head.startswith("## "):
            groups.append([(head, body.split("\n\n", 1)[0]), []])
        elif groups:
            cited = any(re.match(r"###\s+" + re.escape(n) + r"\b", head) for n in sections)
            groups[-1][1].append((body, cited or any(rx.search(body) for rx in pats)))
    keep = []
    for parent, subs in groups:
        if any(m for _, m in subs):
            keep.append(parent[1])
            keep += [b for b, m in subs if m]
            keep += [b for b, m in subs if not m]
    text = "\n\n".join(keep)
    return text if len(text) <= cap else text[:cap] + "\n…(cut; the rest is in designdocs/DESIGN.md)"


# ── signatures ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Sig:
    name: str
    params: tuple          # parameter names in order, self dropped
    required: tuple        # those with no default
    var_pos: bool
    var_kw: bool
    text: str              # as the plan writes it


def _split_top(s: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in s:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur)
    return [x.strip() for x in out]


def _parse_params(s: str):
    params, required, var_pos, var_kw = [], [], False, False
    for p in _split_top(s):
        if not p or p == "/":
            continue
        if p.startswith("**"):
            var_kw = True
            continue
        if p.startswith("*"):
            var_pos = True              # *args, or a bare * (keyword-only after it)
            continue
        m = re.match(r"([A-Za-z_]\w*)\s*(?::[^=]*)?(=.*)?$", p, re.S)
        if not m:
            return None                 # not a parameter list (prose in brackets)
        name = m.group(1)
        if name in ("self", "cls"):
            continue
        params.append(name)
        if not m.group(2):
            required.append(name)
    return params, required, var_pos, var_kw


_SIG = re.compile(r"`(?:@dataclass(?:\([^)]*\))?\s+|class\s+|def\s+)?([A-Za-z_]\w*)\(([^`]*)\)(?:\s*->[^`]*)?`")


def signatures(design: str) -> dict[str, Sig]:
    """Every `name(params)` DESIGN.md writes in backticks. A name written two different ways is
    dropped: the plan does not settle it, so no call can be held to it."""
    seen: dict[str, Sig] = {}
    clash = set()
    for m in _SIG.finditer(design):
        name, inner = m.group(1), m.group(2)
        if name == "__init__":
            continue
        parsed = _parse_params(inner)
        if parsed is None:
            continue
        params, required, vp, vk = parsed
        sig = Sig(name, tuple(params), tuple(required), vp, vk, m.group(0).strip("`"))
        if name in seen and (seen[name].params, seen[name].required) != (sig.params, sig.required):
            clash.add(name)
        seen.setdefault(name, sig)
    return {k: v for k, v in seen.items() if k not in clash}


# ── where the plan puts each name ───────────────────────────────────────────────

_CONST = re.compile(r"`(?:class\s+)?([A-Za-z_]\w*)(?:\s*:\s*[^`=]+)?\s+=\s")   # `NAME = …`, not `burn_in=B`


def _file_mods(text: str, package: str) -> set:
    mods = set()
    for tok in re.findall(r"`([^`]+)`", text):
        tok = tok.strip()
        if re.fullmatch(r"[\w/.]+\.py", tok):
            tok = tok if "/" in tok else f"{package}/{tok}"
            mods.add(tok[:-3].replace("/", "."))
        elif re.fullmatch(r"[\w/]+/", tok) and tok.startswith(package):
            mods.add(tok.rstrip("/").replace("/", ".") + ".")
    return mods


def homes(design: str, package: str) -> dict[str, tuple[set, str]]:
    """name -> (the modules the plan puts it in, the section's heading), from each ### section
    whose heading names its files: `pkg/x.py` (or a bare `x.py`, read as pkg/x.py) is the module
    pkg.x, and `pkg/sub/` is any module under pkg.sub (kept with a trailing dot). A name the
    sections define is defined where its section's heading says. A heading that names several
    files leaves the choice among them open, so any of them is accepted."""
    out: dict[str, tuple[set, str]] = {}
    for head, body in _sections(design):
        if not head.startswith("### "):
            continue
        mods = _file_mods(head, package)
        if not mods:
            continue
        # A bullet that names its own file ("- `digipros/cohort.py`: `burn_in_tick(…)`") places the
        # names it defines there; the rest of the section follows the heading.
        for chunk in re.split(r"\n(?=- )", body.split("\n", 1)[1] if "\n" in body else ""):
            where = _file_mods(chunk.split(":", 1)[0] if chunk.startswith("- `") else "", package) or mods
            names = {m.group(1) for m in _SIG.finditer(chunk)} | {m.group(1) for m in _CONST.finditer(chunk)}
            for n in names:
                prev = out.get(n)
                out[n] = ((prev[0] if prev else set()) | where, prev[1] if prev else head.lstrip("# ").strip())
    return out


def _at_home(module: str, where: set) -> bool:
    return any(module == w or (w.endswith(".") and (module + ".").startswith(w)) for w in where)


# ── the check ───────────────────────────────────────────────────────────────────

def _raises_ranges(tree) -> list[tuple[int, int]]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.With):
            for item in node.items:
                e = item.context_expr
                f = e.func if isinstance(e, ast.Call) else None
                if f is not None and ((isinstance(f, ast.Attribute) and f.attr == "raises")
                                      or (isinstance(f, ast.Name) and f.id == "raises")):
                    out.append((node.lineno, node.end_lineno or node.lineno))
    return out


def lint_interfaces(files: list[Path], package: str, design: str, plan: str) -> list[str]:
    """Violations in these test files against the plan's names and signatures (empty == clean)."""
    sigs = signatures(design)
    home = homes(design, package)
    out = []
    for f in files:
        f = Path(f)
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue                    # a syntax error is lint_frozen_tests' to report
        product_names: set[str] = set()     # names bound to product imports in this file
        product_mods: set[str] = set()      # aliases of imported product modules
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and (
                    node.module == package or node.module.startswith(package + ".")):
                for a in node.names:
                    if a.name == "*":
                        continue
                    if not re.search(r"\b" + re.escape(a.name) + r"\b", plan):
                        out.append(f"{f.name}:{node.lineno}: imports {a.name!r} from {node.module}, a name "
                                   f"the plan (DESIGN.md, tasks.yaml) never defines")
                    elif node.module != package and a.name in home and not _at_home(node.module, home[a.name][0]):
                        where = " or ".join(sorted(w.rstrip(".") + (".*" if w.endswith(".") else "")
                                                   for w in home[a.name][0]))
                        out.append(f"{f.name}:{node.lineno}: imports {a.name!r} from {node.module}, but the "
                                   f"plan puts it in {where} (DESIGN {home[a.name][1]})")
                    product_names.add(a.asname or a.name)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.name == package or a.name.startswith(package + "."):
                        product_mods.add(a.asname or a.name.split(".")[0])
        raises = _raises_ranges(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in product_names:
                name = fn.id
            elif isinstance(fn, ast.Attribute) and (
                    (isinstance(fn.value, ast.Name) and fn.value.id in product_mods | product_names)
                    or isinstance(fn.value, ast.Attribute)):
                name = fn.attr
                if isinstance(fn.value, ast.Attribute) and not _rooted_in(fn.value, product_mods | product_names):
                    continue
            else:
                continue
            sig = sigs.get(name)
            if sig is None or any(a <= node.lineno <= b for a, b in raises):
                continue
            star_args = any(isinstance(a, ast.Starred) for a in node.args)
            star_kw = any(k.arg is None for k in node.keywords)
            kws = [k.arg for k in node.keywords if k.arg]
            npos = len([a for a in node.args if not isinstance(a, ast.Starred)])
            bad = []
            if not sig.var_kw:
                unknown = [k for k in kws if k not in sig.params]
                if unknown:
                    bad.append(f"no parameter {', '.join(unknown)}")
            if not sig.var_pos and not star_args and npos > len(sig.params):
                bad.append(f"{npos} positional arguments, the plan has {len(sig.params)}")
            if not star_args and not star_kw:
                given = set(sig.params[:npos]) | set(kws)
                missing = [r for r in sig.required if r not in given]
                if missing:
                    bad.append(f"missing {', '.join(missing)}")
            if bad:
                out.append(f"{f.name}:{node.lineno}: {name}(…) does not fit the plan's `{sig.text}`: "
                           f"{'; '.join(bad)}")
    return out


def _rooted_in(node, names: set) -> bool:
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name) and node.id in names


def plan_problems(project, written: list[str]) -> list[str]:
    """What the test files a Phase 0 attempt just wrote get wrong against the plan: this module's
    interface check, plus the cross-reference lint's findings in those same files (a module no
    task builds, a skip-on-ImportError, …). Empty == the attempt may pass."""
    from raster.freezelint import lint_frozen_tests
    code = Path(project.code)
    tests = [code / w for w in written if str(w).startswith("tests/") and str(w).endswith(".py")]
    if not tests:
        return []
    out = lint_interfaces(tests, project.package, design_text(code), plan_text(code))
    names = {t.name for t in tests}
    out += [v for v in lint_frozen_tests(code, project.package, project.spec) if v.split(":", 1)[0] in names]
    return out

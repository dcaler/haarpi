"""`raconteur notes` — has the outline addressed everything in the project's notes?

The trundlr project's notes are where the author jots what the work must not forget ("Jen
Badham: policymakers vs politicians", "Sensitivity to input parameters"). Nothing read them,
so a note could fall out of the paper without anyone deciding it should (Cale, 2026-12-17).

After each outline, this step checks every note against it: addressed (where, in the outline's
own words), partly (and what is missing), or not addressed. It writes the check beside the
outline as `<outline stem>.notes.md` — a name the naming chain does not parse, so the gate
never mistakes it for markup — and names that path on the outline's review task. It never
blocks: a note may be out of scope for this paper on purpose, and that call is the author's,
made at the outline review.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .log import log

VERDICTS = ("addressed", "partly", "not")

SYSTEM = """You check an author's working notes against the outline of their paper.

For EACH numbered note, decide whether the outline addresses it:
- "addressed": the outline covers what the note asks for.
- "partly": the outline touches it but leaves part of it out; say what is missing.
- "not": nothing in the outline covers it.

Notes are terse jottings: a name, a topic, a reminder. Read each for what it asks the paper to
do. When the outline addresses a note, give the outline heading it falls under and copy ONE
sentence or bullet from the outline that does it, word for word.

Reply with one JSON object and nothing else, one key per note number:
{"1": {"verdict": "addressed|partly|not", "where": "<outline heading or empty>",
       "quote": "<outline text, verbatim, or empty>", "missing": "<what is missing, or empty>"}}"""


def split_notes(notes: str) -> list[str]:
    """One item per non-blank line, list bullets and numbering stripped."""
    out = []
    for line in (notes or "").splitlines():
        t = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s+", "", line).strip()
        if t:
            out.append(t)
    return out


def _norm(t: str) -> str:
    return " ".join(re.sub(r"[^\w%]+", " ", (t or "").lower()).split())


def _reply(raw: str) -> dict:
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return {}
    try:
        got = json.loads(m.group(0))
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def check(brain, notes: list[str], outline: str) -> list[dict]:
    """Each note with its verdict. A quote not found in the outline is dropped, not trusted; a
    note the model skipped is reported as not checked rather than guessed."""
    numbered = "\n".join(f"{i}. {n}" for i, n in enumerate(notes, 1))
    prompt = f"NOTES\n{numbered}\n\nOUTLINE\n{outline}"
    got = {}
    for _ in range(2):                                   # one retry on an unreadable reply
        got = _reply(brain.coordinator(prompt, SYSTEM))
        if got:
            break
    where_ok = _norm(outline)
    rows = []
    for i, note in enumerate(notes, 1):
        r = got.get(str(i)) or {}
        verdict = str(r.get("verdict") or "").strip().lower()
        verdict = next((v for v in VERDICTS if verdict.startswith(v)), "")
        quote = str(r.get("quote") or "").strip()
        unfound = bool(quote) and _norm(quote) not in where_ok
        rows.append({"note": note, "verdict": verdict or "not checked",
                     "where": str(r.get("where") or "").strip(),
                     "quote": "" if unfound else quote,
                     "quote_unfound": unfound,
                     "missing": str(r.get("missing") or "").strip()})
    return rows


_LABEL = {"addressed": "Addressed", "partly": "Partly addressed", "not": "Not addressed",
          "not checked": "Not checked (the model gave no verdict)"}


def render(rows: list[dict], outline_name: str) -> str:
    counts = {k: sum(r["verdict"] == k for r in rows) for k in _LABEL}
    head = ", ".join(f"{n} {_LABEL[k].lower()}" for k, n in counts.items() if n)
    out = [f"# The project's notes against {outline_name}", "",
           f"{len(rows)} notes: {head}. Nothing here blocks the outline: whether a gap matters "
           "is yours to decide, and a comment on the outline is how to act on it.", ""]
    for k in ("not", "partly", "not checked", "addressed"):
        group = [r for r in rows if r["verdict"] == k]
        if not group:
            continue
        out += [f"## {_LABEL[k]} ({len(group)})", ""]
        for r in group:
            out.append(f"- **{r['note']}**")
            if r["where"]:
                out.append(f"  - Where: {r['where']}")
            if r["quote"]:
                out.append(f"  - Outline: \u201c{r['quote']}\u201d")
            elif r["quote_unfound"]:
                out.append("  - (the model's quote is not in the outline, so it is left out)")
            if r["missing"] and k != "addressed":
                out.append(f"  - Missing: {r['missing']}")
        out.append("")
    return "\n".join(out)


# ── trundlr: the notes in, the path out ───────────────────────────────────────

def _trundlr(project_dir: Path):
    """(api url, trundlr project id), or (None, None) when the project has no board."""
    from haarpi import planner, project
    m = project.load_manifest(project_dir)
    url = planner.pipeline_config().get("trundlr", {}).get("url")
    return (url, m.trundlr_project_id) if url and m.trundlr_project_id else (None, None)


def project_notes(url: str, pid: int) -> str:
    from haarpi import trundlr
    return (trundlr._api(url, "GET", f"/projects/{pid}") or {}).get("notes") or ""


def name_on_review_task(url: str, pid: int, rel: str, venue: str = "") -> int | None:
    """Write the check's path onto the review task waiting on this step. The step is the
    in-progress `raconteur notes` task for this venue; the review is the command-less task that
    depends on it. Returns the task patched, or None when there is none (a run by hand)."""
    from haarpi import trundlr
    tasks = trundlr.list_tasks(url, pid)
    want = "haarpi raconteur notes" + (f" --venue {venue}" if venue else "")
    mine = {t["id"] for t in tasks if t.get("status") == "in_progress"
            and " ".join((t.get("command") or "").split()) == want}
    for t in tasks:
        if (t.get("status") == "todo" and not t.get("command")
                and mine & set(t.get("depends_on_ids") or [])):
            desc = re.sub(r"\s*Notes check: \S+$", "", t.get("description") or "")
            trundlr.update_task(url, t["id"], {"description": f"{desc} Notes check: {rel}".strip()})
            return t["id"]
    return None


def run(project_dir: Path, venue: str = "") -> int:
    from haarpi.naming import find_latest
    from haarpi.redline import read_release

    from .brain import Brain
    from .config import GlobalConfig, ProjectConfig
    from .naming import deliverable_dir

    project_dir = Path(project_dir).resolve()
    cfg = ProjectConfig.load(project_dir)
    from . import slate
    venue = slate.resolve(cfg, venue)                    # the outline's own default venue
    home = deliverable_dir(project_dir / "paper", "outline", venue)
    outline = find_latest(home, cfg.short_title, "docx", last_initials="ra",
                          chain_includes=([venue] if venue else []) + ["outline"])
    if outline is None:
        log(f"[error] no outline draft in {home.relative_to(project_dir)}/ to check the notes against")
        return 1
    url, pid = _trundlr(project_dir)
    if not url:
        log("[raconteur notes] no trundlr project for this paper: no notes to check")
        return 0
    notes = split_notes(project_notes(url, pid))
    if not notes:
        log("[raconteur notes] the project has no notes: nothing to check")
        return 0
    log(f"[raconteur notes] checking {len(notes)} notes against {outline.name}")
    gcfg = GlobalConfig.load()
    rows = check(Brain(gcfg, coordinator=cfg.brain.coordinator_model), notes, read_release(outline))
    out = outline.with_name(outline.stem + ".notes.md")
    out.write_text(render(rows, outline.name), encoding="utf-8")
    rel = out.relative_to(project_dir).as_posix()
    n = {k: sum(r["verdict"] == k for r in rows) for k in ("addressed", "partly", "not")}
    log(f"[raconteur notes] {n['addressed']} addressed, {n['partly']} partly, {n['not']} not: {rel}")
    try:
        tid = name_on_review_task(url, pid, rel, venue)
        log(f"[raconteur notes] named on review task {tid}" if tid else
            "[raconteur notes] no review task waiting on this step: path not posted")
    except Exception as e:                               # noqa: BLE001 — the check is written
        log(f"[raconteur notes] could not name the check on the review task: {e}")
    return 0

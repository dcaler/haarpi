"""The project manifest (haarpi.yaml), stage contracts, and the planner ledger.

A HAARPi project root holds exactly one committed-to-nothing `haarpi.yaml`
(identity + stage contracts) and a `.haarpi/` state dir (the planner ledger +
unified runlog). Each stage owns a subdirectory; its human-facing documents
live in `<stage>/output/` under the revision naming chain, and its gate-passed
consolidations are RELEASES (bare-chain names — see haarpi.naming).

Stage contracts implement the agreed edge rule: presence of a RELEASE unlocks,
the latest release binds, a newer release than the one a consumer recorded
means stale. Unattended consumers bind only releases; attended ones (design
sessions) may bind in-flight work, recorded as ungated provenance.

`haarpi.yaml` HAS A READER OUTSIDE THIS REPO. raDash (github.com/dcaler/radash), the
read-only portfolio observatory, parses it on every refresh: `name`, `short_title`,
`brief`, `trundlr_project_id`, `trundlr_priority`, and per stage `dir`, `tool` and
`attended`. It tolerates drift, so a renamed field will not crash it; it will quietly
stop showing what that field fed. Rename or drop one of those on purpose, and say so
in raDash.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

MANIFEST = "haarpi.yaml"
STATE_DIR = ".haarpi"

# The default pipeline. `inputs` are soft edges (presence-of-release unlocks);
# `infix` names the deliverable in release filenames; `attended` marks stages
# whose opening move is an interactive design session rather than a queued run.
DEFAULT_STAGES: dict[str, dict] = {
    "litreview": {
        "dir": "litReview", "tool": "rabbithole", "inputs": [],
        "infix": "litreview", "attended": False,
    },
    # The METHODS literature — a second review, anchored on the methodological families the
    # analysis needs rather than on the substantive domain. IT SITS AFTER `design` IN THIS
    # ORDER, and the order is load-bearing: the ramus conversation is what works out which
    # families the approach needs, so this cannot run before it. `design` opens on the
    # substantive review, writes METHODS_SCOPE.md, this gathers against that scope, and only
    # then does the prereg mint (see `methods_review_pending`). One anchor cannot serve two
    # questions: FirmPathways spent five steering rounds trying to get sequence-analysis
    # methodology out of a review anchored on innovation policy, and could not, because that
    # methodology lives in life-course sociology, outside the anchor and adjacent to an
    # excluded field.
    #
    # OPT-IN BY THE PRESENCE OF ITS CONFIG. Most projects need no methods review, so this
    # stage opens only when `litReviewMethods/methodsreview.yaml` exists — the same shape as
    # `deck`, which opens on an assembled submission rather than a bare manuscript. Nothing is
    # queued for a project that has not asked for one.
    #
    # Both literature stages run rabbitHole with the same steps, so "rabbithole gather 3"
    # could not say which chain it belonged to — and cycle numbering and duplicate detection
    # both read the stage back out of a title. The REVIEW KIND rides in the venue slot, which
    # already exists for exactly this ("whatever is left over" between step and cycle): the
    # board reads "rabbithole gather methods 1" beside "rabbithole gather literature 1".
    # The experiment DESIGN (preregistration) runs BEFORE build: you commit the
    # experiments, then build code to satisfy them — designing against finished code is
    # the preregistration anti-pattern. rayleigh authors it; the gate mints a `prereg`
    # docx (see DESIGN_experiment_split.md). Its own directory, so no stage shares a
    # workspace and the gate stays directory-scoped.
    "design": {
        # THREE RUNGS, ONE STAGE — like `paper`, which climbs onepager -> skeleton -> outline
        # -> manuscript. The methods review is INSIDE this stage, not beside it:
        #
        #   ramus init   -> `scope`          the framework + METHODS_SCOPE.md
        #   rabbitHole   -> `methodsreview`  gather/collect/build/report, against that scope
        #   ramus design -> `prereg`         binds the methods and plans the study
        #
        # It was briefly a stage of its own and that was wrong twice over: before `design` it
        # made the conversation that scopes it unreachable, and after `design` it drew a
        # methods search that nothing had asked for. One conversation, interrupted by the
        # search it calls for, is what it actually is.
        "dir": "design", "tool": "ramus", "inputs": ["litreview"],
        "infix": "prereg", "attended": True,        # opens with `ramus init`
    },
    "build": {
        "dir": "code", "tool": "raster", "inputs": ["litreview", "design"],
        "infix": "methods", "attended": True,       # opens with `raster plan`
    },
    # CONDUCT the committed design against the built code, then write it up. Opens by
    # kicking off `rayleigh queue` (per-experiment conduct -> process); `review` is the
    # deeper re-design gate after results exist.
    "experiments": {
        "dir": "results", "tool": "rayleigh", "inputs": ["build", "design"],
        "infix": "results", "attended": True,       # opens with `rayleigh queue`
    },
    "paper": {
        "dir": "paper", "tool": "raconteur",
        # `design` because raconteur's Methods section is written from the METHODS REVIEW,
        # which is a rung of that stage — a real read, so a real edge. It does not read the
        # prereg itself; the flow map says so and a test holds it to that.
        "inputs": ["litreview", "design", "build", "experiments"],
        "infix": "", "attended": False,
    },
    # The venue-specific presentation DECK (razzle), forked per presentation FORMAT. Feeds on the
    # paper (the one-pager is the talk's spine) + experiments (the figures/claims). Opens with an
    # authoring session; see packages/razzle/DESIGN_razzle.md.
    "deck": {
        "dir": "slides", "tool": "razzle", "inputs": ["paper", "experiments"],
        "infix": "deck", "attended": True,          # opens with `razzle deck`
    },
}


@dataclass
class Manifest:
    name: str = ""
    short_title: str = ""
    brief: str = ""
    initials: str = "DCR"              # the chain suffix of whoever drives the pipeline
    # Who the paper is BY. Project-level, not paper-level: a co-author who comes aboard
    # after the one-pager is circulated may trigger a re-think that regenerates the
    # litreview, the build, the experiments and every downstream document — the one fact
    # that must survive all of it. Held here rather than in prose because a name and an
    # affiliation are facts the tools must never invent, and because a venue's `anonymized`
    # flag can only strip an author block that exists as data.
    # Each entry: {name, initials?, affiliation?, email?, orcid?}.
    authors: list = field(default_factory=list)
    # Who funded THIS work — for the deck's acknowledgements and any funder logos. Project-level,
    # like authors; each entry {name, grant?}. razzle resolves each name to a logo via the neutral
    # funder registry. A fact the tools never invent.
    funders: list = field(default_factory=list)
    # Which presentation formats this project builds a deck in — razzle's venue-analogue. The deck
    # stage FORKS per format (one deck each): the author sets e.g. ["shorttalk", "longtalk"], and
    # the stage opening queues a `razzle deck --format <fmt>` session per entry. Empty → the opening
    # is a single prompt to pick one (razzle owns the vocabulary: longtalk/shorttalk/lecture/poster).
    deck_formats: list = field(default_factory=list)
    # Per-format deck configuration, keyed by format name — written by `razzle interview` (a pure-
    # python, no-LLM session). Each entry: {venue, date, authors:[names], affiliations:[names],
    # funders:[names]} — the deterministic facts a deck needs (who presents where and when, which
    # affiliation/funder logos). razzle's gather reads decks[fmt] to scope the LOGOS, and to pick the
    # one presenting author whose email is the deck's contact address; the byline itself is every
    # author, since authorship does not depend on who travels. A fact the tools never invent.
    decks: dict = field(default_factory=dict)
    trundlr_project_id: int | None = None
    trundlr_priority: int = 3          # trundlr's own default band (1 highest .. 4 lowest)
    # THE project's Zotero collection, by key. One collection per project, shared by every review,
    # pinned here so no tool ever finds it by name: gather used to look it up by name,
    # case-sensitively, and create a fresh one on a miss. DigiPros' name drifted between "digipros"
    # and "DigiPros", and each drift split the corpus into a new collection — twice. rabbitHole
    # adopts this key over any per-review copy, and refuses to create a collection when it is set.
    zotero_collection: str = ""
    # TARGET dates, by milestone id (`litreview`, `paper.css2026.submission`, `deck.longtalk`, …
    # — the ids in .haarpi/status.json). Optional: a milestone without one reports no_target.
    # Only the targets live here; whether a milestone is DONE is read from its release on disk.
    milestones: dict = field(default_factory=dict)
    stages: dict = field(default_factory=lambda: {k: dict(v) for k, v in DEFAULT_STAGES.items()})

    def stage_dir(self, root: Path, stage: str) -> Path:
        return root / self.stages[stage]["dir"]

    def output_dir(self, root: Path, stage: str) -> Path:
        return self.stage_dir(root, stage) / "output"


def find_root(start: Path | None = None) -> Path | None:
    """Walk up from `start` (default cwd) to the directory holding haarpi.yaml."""
    p = (start or Path.cwd()).resolve()
    for d in (p, *p.parents):
        if (d / MANIFEST).is_file():
            return d
    return None


def load_manifest(root: Path) -> Manifest:
    raw = yaml.safe_load((root / MANIFEST).read_text(encoding="utf-8")) or {}
    stages = {k: dict(v) for k, v in DEFAULT_STAGES.items()}
    for k, v in (raw.pop("stages", {}) or {}).items():
        stages.setdefault(k, {}).update(v or {})
    m = Manifest(**{k: v for k, v in raw.items() if k in Manifest.__dataclass_fields__})
    m.stages = stages
    return m


def save_manifest(m: Manifest, root: Path) -> Path:
    # Enumerated, not asdict() — a new field that is not listed here loads correctly and
    # then silently fails to persist, which looks like the edit never happened.
    data = {"name": m.name, "short_title": m.short_title, "brief": m.brief,
            "initials": m.initials, "authors": m.authors, "funders": m.funders,
            "deck_formats": m.deck_formats, "decks": m.decks,
            "trundlr_project_id": m.trundlr_project_id,
            "trundlr_priority": m.trundlr_priority,
            "zotero_collection": m.zotero_collection, "stages": m.stages}
    if m.milestones:
        data["milestones"] = m.milestones
    fp = root / MANIFEST
    fp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                  encoding="utf-8")
    return fp


def scaffold(root: Path, m: Manifest) -> list[Path]:
    """The minimal skeleton: stage output dirs + the state dir. Deep scaffolding
    (designdocs, work trees, git repos) stays with each stage tool's init."""
    made = []
    for stage in m.stages:
        out = m.output_dir(root, stage)
        out.mkdir(parents=True, exist_ok=True)
        made.append(out)
    for sub in ("plans", "runlog"):
        d = root / STATE_DIR / sub
        d.mkdir(parents=True, exist_ok=True)
        made.append(d)
    return made


def seed_tool_configs(root: Path, m: Manifest, questions: list[str] | None = None) -> list[str]:
    """Materialise the UNATTENDED stages' tool configs from the one interview.

    Attended stages (raster, rayleigh) init inside their own design sessions,
    but nothing ever attends litreview or paper — and their tools hard-require
    a project file before the first queued task can run. rabbithole's gather
    extracts topic/focus from the research prompt itself, and raconteur's
    onepager extracts title/topic/focus from the description, so the manifest
    brief is a sufficient seed for both. Existing files are never touched;
    re-running `haarpi init` repairs a project that predates this seeding.

    A new review is a FACT BASE (`report_format: facts`), carrying the research questions the
    interview took, if any; its opening cycle drafts the rest for the person to settle."""
    seeded = []

    from rabbithole import config as rh
    lit_dir = root / m.stages["litreview"]["dir"]
    if rh.latest_project_file(root) is None:
        cfg = rh.ProjectConfig(project_name=m.name, research_prompt=m.brief,
                               trundlr_project_id=m.trundlr_project_id, report_format="facts",
                               questions=[q.strip() for q in questions or [] if q.strip()])
        lit_dir.mkdir(parents=True, exist_ok=True)
        fp = rh.save_project_to(cfg, lit_dir / rh.PROJECT_FILE)
        seeded.append(str(fp.relative_to(root)))

    from raconteur.config import ProjectConfig as RaconteurConfig
    if not RaconteurConfig.exists(root):
        rcfg = RaconteurConfig(
            short_title=m.short_title,
            description=m.brief,
            litrev_dir=m.stages["litreview"]["dir"],
            use_methods=True,
            # Only set when the project actually has a methods review — an empty string
            # leaves the Methods section exactly as it was, with no citation floor.
            methods_litrev_dir=(rh.REVIEW_KINDS["methods"].dir
                                if _has_methods_review(root, m) else ""),
            results_dir=m.stages["experiments"]["dir"],
        )
        rcfg.save(root)
        seeded.append(str((root / "paper" / "raconteur.yaml").relative_to(root)))

    return seeded


# ── releases and in-flight work ──────────────────────────────────────────────

# Spent or reference material — never live work, never a stage's consumable. `@eaDir` is
# Synology's metadata sidecar: thousands of files, none of them ours.
_ARCHIVE_DIRS = {"old", "archive", "templates", "figures", "@eaDir", ".git",
                 "__pycache__", ".venv", "venv", "node_modules", "data"}


def live_dirs(base: Path, skip: set[str] = _ARCHIVE_DIRS) -> list[Path]:
    """`base` and every live directory beneath it, PRUNING as it walks.

    Not rglob-then-filter: rglob enumerates the whole tree first, so a paper/ holding a
    LaTeX template package (and its Synology @eaDir sidecars) took long enough to look like
    a hang. Pruning never descends into what it is going to discard.
    """
    out, stack = [], [base]
    while stack:
        d = stack.pop()
        out.append(d)
        try:
            for c in d.iterdir():
                if c.is_dir() and c.name not in skip:
                    stack.append(c)
        except OSError:
            continue
    return out


def stage_search_dirs(root: Path, m: Manifest, stage: str) -> list[Path]:
    """Every live directory under a stage, deepest layout included.

    raconteur gives each paper deliverable its own folder (paper/onepager/,
    paper/css2026/outline/, …), so looking only at the stage root and its output/ misses
    the work entirely — and a stage that reports no release when it has one stalls the
    ladder silently."""
    base = m.stage_dir(root, stage)
    if not base.is_dir():
        return []
    # The paper and the deck nest: raconteur gives each deliverable a folder, and razzle gives
    # each deck one per VENUE. `code/` and `results/` are a source repo and a data tree — walking
    # them took long enough to look like a hang, and there is nothing down there a naming chain
    # would match anyway.
    if m.stages[stage].get("tool") not in ("raconteur", "razzle"):
        return [d for d in (base, base / "output") if d.is_dir()]
    out = live_dirs(base)
    seen, uniq = set(), []
    for d in out:
        if d not in seen and d.is_dir():
            seen.add(d)
            uniq.append(d)
    return uniq


def latest_release(root: Path, m: Manifest, stage: str) -> Path | None:
    """The stage's consumable. Searches every live directory under the stage, then the
    project root (raster's methods digest historically lands at the root)."""
    from . import naming
    infix = m.stages[stage].get("infix") or None
    best: tuple[float, Path] | None = None
    # A literature review released through the claims gate is a `.claims.json` (2026-11-13).
    exts = ("docx", "md", "claims.json") if stage in ("litreview", "methodsreview") else ("docx", "md")
    for d in stage_search_dirs(root, m, stage):
        for ext in exts:
            got = naming.find_latest_release(d, m.short_title, ext=ext,
                                             chain_includes=infix)
            if got and (best is None or got.stat().st_mtime > best[0]):
                best = (got.stat().st_mtime, got)
    if best:
        return best[1]
    for d in (root,):
        if not d.is_dir():
            continue
        for ext in ("docx", "md"):
            got = naming.find_latest_release(d, m.short_title, ext=ext,
                                             chain_includes=infix)
            if got:
                return got
    return None


def in_flight(root: Path, m: Manifest, stage: str) -> Path | None:
    """Newest chain file still carrying author tokens — the work in play."""
    from . import naming
    candidates = []
    for d in stage_search_dirs(root, m, stage):
        for p in list(d.glob("*.docx")) + list(d.glob("*.md")):
            parsed = naming.parse(p, m.short_title)
            if parsed and not naming.is_release(parsed[1]):
                candidates.append(p)
    return max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None


def stage_applies(root: Path, m: Manifest, stage: str) -> bool:
    """Is this stage part of THIS project's pipeline at all?

    Most are, always. `methodsreview` is opt-in — its config's presence is the opt-in — and a
    stage a project never opted into must not block what comes after it. Without this, adding
    `methodsreview` to `design.inputs` would wedge every project that has one literature
    review: the input would have no release, and no release was ever coming.
    """
    return True


def unlocked(root: Path, m: Manifest, stage: str) -> bool:
    """Presence rule: every input stage that APPLIES has at least one release."""
    return all(latest_release(root, m, s) is not None
               for s in m.stages[stage].get("inputs", [])
               if stage_applies(root, m, s))


# ── the planner ledger ───────────────────────────────────────────────────────

def ledger_dir(root: Path) -> Path:
    return root / STATE_DIR / "plans"


def annotation_hash(unresolved: list[dict], reviewer_changes: int,
                    markup: str = "") -> str:
    """The loop guard: one markup's annotation set must never be planned twice.

    Keyed on the markup's identity as well as its asks. A clean approval carries
    NO annotations, so hashing the asks alone makes every clean gate on the
    ladder collide on the empty set — the first approval poisons every later one,
    and the next clean rung (a venue slate, an approved outline) wedges on a false
    "already planned". The file a gate was passed on is what tells two clean
    approvals apart; re-firing on the same file still reproduces its hash, so the
    genuine double-plan the guard exists for is still caught."""
    blob = json.dumps({"m": markup, "u": unresolved, "rc": reviewer_changes},
                      sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def record_plan(root: Path, entry: dict) -> Path:
    d = ledger_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    n = len(list(d.glob("*.yaml"))) + 1
    entry = {"seq": n, "at": time.strftime("%Y-%m-%dT%H:%M:%S"), **entry}
    fp = d / f"{n:04d}_{entry.get('stage', 'pipeline')}.yaml"
    fp.write_text(yaml.safe_dump(entry, sort_keys=False, allow_unicode=True),
                  encoding="utf-8")
    return fp


def list_plans(root: Path) -> list[dict]:
    d = ledger_dir(root)
    if not d.is_dir():
        return []
    return [yaml.safe_load(fp.read_text(encoding="utf-8"))
            for fp in sorted(d.glob("*.yaml"))]


def plan_file_for(root: Path, ahash: str) -> Path | None:
    """The ledger FILE recording this annotation set, or None.

    Reconstructing the name from the entry's ``seq`` would be a guess: ``record_plan``
    numbers by counting what is in the directory, so moving one file aside renumbers the
    next. The blocking file is found by reading them, which is what the caller has to act on
    — a loop guard that names a hash and not a path leaves the author grepping for it.
    """
    d = ledger_dir(root)
    if not d.is_dir():
        return None
    for fp in sorted(d.glob("*.yaml")):
        try:
            entry = yaml.safe_load(fp.read_text(encoding="utf-8")) or {}
        except Exception:                     # noqa: BLE001 — a bad file must not blind us
            continue
        if entry.get("annotation_hash") == ahash:
            return fp
    return None


def already_planned(root: Path, ahash: str) -> bool:
    return any(e.get("annotation_hash") == ahash for e in list_plans(root))


def stage_bindings(root: Path, stage: str) -> dict:
    """Latest recorded input bindings for a stage's outputs (for staleness)."""
    for e in reversed(list_plans(root)):
        if e.get("stage") == stage and e.get("bindings"):
            return e["bindings"]
    return {}


def stale_inputs(root: Path, m: Manifest, stage: str) -> list[str]:
    """Inputs whose current release is newer than what this stage last bound."""
    bound = stage_bindings(root, stage)
    out = []
    for s in m.stages[stage].get("inputs", []):
        rel = latest_release(root, m, s)
        if rel is None:
            continue
        if bound.get(s) and bound[s] != rel.name:
            out.append(s)
    return out


AUTHOR_FIELDS = ("name", "initials", "affiliations", "email", "orcid", "corresponding")

# Written as `affiliations`, read from either. A joint appointment is ordinary — and an
# author who moves institution mid-project may need both for the duration.
_AFFIL_KEYS = ("affiliations", "affiliation")


def author_affiliations(entry: dict) -> list[str]:
    """An author's affiliations, in the order they should be printed.

    Accepts a list, a single string, or the older singular ``affiliation`` key, so a
    manifest written before multiple affiliations existed still loads. Duplicates are
    dropped: the same institution twice on one author is a typo, not a joint appointment.
    """
    raw = next((entry[k] for k in _AFFIL_KEYS if entry.get(k) not in (None, "", [])), None)
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for a in items:
        s = str(a).strip()
        if s and s not in out:
            out.append(s)
    return out


def normalize_author(entry: dict | str) -> dict:
    """One author record, from a dict or a bare name. Unknown keys are dropped."""
    if isinstance(entry, str):
        return {"name": entry.strip()}
    out = {k: str(entry[k]).strip() for k in AUTHOR_FIELDS
           if k not in ("corresponding", "affiliations") and entry.get(k) not in (None, "")}
    affils = author_affiliations(entry)
    if affils:
        out["affiliations"] = affils
    if entry.get("corresponding"):
        out["corresponding"] = True
    # Key order follows AUTHOR_FIELDS so the manifest reads the same way every save.
    return {k: out[k] for k in AUTHOR_FIELDS if k in out}


def authors(m: Manifest) -> list[dict]:
    """The author list, normalized and in order. Order is authorship order — it is the
    author's to set and no tool's to sort."""
    return [normalize_author(a) for a in (m.authors or []) if a]


def corresponding_authors(m: Manifest) -> list[dict]:
    return [a for a in authors(m) if a.get("corresponding")]


def authors_block(m: Manifest, anonymized: bool = False) -> str:
    """The authors-and-affiliations block that sits under the title.

    ``anonymized`` returns the empty string: a double-blind venue's submission must not
    carry identity, and that is decided by the venue's flag rather than by whoever is
    drafting. This is the whole reason the author list is data — prose cannot be stripped
    on a venue's say-so.

    An email appears only for a corresponding author; it is a contact address, not a
    credential every co-author wants printed. One corresponding author is "Corresponding
    author"; several are "Co-corresponding authors", which is the convention and also the
    honest description — "Corresponding author: A, B" reads as one person with two names.
    """
    people = authors(m)
    if anonymized or not people:
        return ""
    lines = [", ".join(a["name"] for a in people)]
    # Distinct affiliations, numbered in the order the author list first mentions them —
    # the convention, and stable across edits that do not change the ordering.
    affils: list[str] = []
    for a in people:
        for aff in a.get("affiliations", []):
            if aff not in affils:
                affils.append(aff)
    if affils:
        # Markers only earn their keep once there is something to disambiguate: one
        # affiliation shared by everyone reads better unmarked. An author with a joint
        # appointment carries several markers ("A. One^1,2^").
        shared_single = len(affils) == 1 and all(
            a.get("affiliations") == affils for a in people)
        if shared_single:
            lines.append(affils[0])
        else:
            lines[0] = ", ".join(
                f"{a['name']}^{','.join(str(affils.index(x) + 1) for x in a['affiliations'])}^"
                if a.get("affiliations") else a["name"] for a in people)
            lines += [f"^{i + 1}^ {aff}" for i, aff in enumerate(affils)]
    corr = corresponding_authors(m)
    if corr:
        label = "Corresponding author" if len(corr) == 1 else "Co-corresponding authors"
        contacts = ", ".join(
            f"{a['name']} ({a['email']})" if a.get("email") else a["name"] for a in corr)
        lines.append(f"{label}: {contacts}")
    return "\n\n".join(lines)


def reviewer_initials(m: Manifest) -> list[str]:
    """Every human who may annotate: the authors' initials, plus the pipeline driver's.

    Not used to decide whose turn it is — ``find_finished_markup`` asks only whether the
    last token is the tool's, so an unlisted collaborator's markup is still seen. This is
    for reporting and for catching a chain token nobody recognizes.
    """
    out = [a["initials"] for a in authors(m) if a.get("initials")]
    if m.initials and m.initials not in out:
        out.append(m.initials)
    return out


def header_defaults(start: Path | None = None) -> dict:
    """The identity a stage tool's init should not re-ask: answered once at
    `haarpi init`, read from the manifest found at or above `start`.
    Returns {} outside a HAARPi project — tools stay fully standalone."""
    root = find_root(start)
    if root is None:
        return {}
    m = load_manifest(root)
    return {"name": m.name, "short_title": m.short_title, "brief": m.brief,
            "initials": m.initials, "root": root}


# ── one-off migration: the ramus split ───────────────────────────────────────
# Manifests written before the split name `rayleigh` as the design stage's tool, and the
# design config sits at design/rayleigh.yaml. `planner._stage_tool` resolves the first at read
# time so nothing breaks, but a shim is a thing to remember; this makes the files say what is
# true. Idempotent, and it never touches a project that has already moved.
_MOVED_TOOLS = {("design", "rayleigh"): "ramus"}


def migrate_tool_names(root: Path, *, dry_run: bool = False) -> list[str]:
    """Rewrite a project's stage tools and design config to the post-split names.

    Returns a list of what changed (empty when there was nothing to do), so a caller can
    report per project rather than guess.
    """
    changed: list[str] = []
    try:
        m = load_manifest(root)
    except Exception:  # noqa: BLE001 — not a haarpi project, or an unreadable manifest
        return changed

    for stage, spec in m.stages.items():
        want = _MOVED_TOOLS.get((stage, spec.get("tool")))
        if want:
            changed.append(f"stages.{stage}.tool: {spec['tool']} -> {want}")
            if not dry_run:
                spec["tool"] = want

    design_dir = root / (m.stages.get("design", {}).get("dir") or "design")
    old, new = design_dir / "rayleigh.yaml", design_dir / "ramus.yaml"
    if old.is_file() and not new.exists():
        changed.append(f"{old.name} -> {new.name}")
        if not dry_run:
            old.rename(new)

    # `litReviewMethods` read as "methods OF the literature review", which is the opposite of
    # what it holds. `litReview` / `methodsReview` is the symmetric pair, and it lines up with
    # the infixes those two stages mint.
    old_dir, new_dir = root / "litReviewMethods", root / "methodsReview"
    if old_dir.is_dir() and not new_dir.exists():
        changed.append(f"{old_dir.name}/ -> {new_dir.name}/")
        if not dry_run:
            old_dir.rename(new_dir)
    # `design` gained `methodsreview` as an input, and a saved manifest keeps its own copy of
    # every stage — so the new default does not reach an existing project. Repaired ONLY where
    # the value still matches the old default: `paper.inputs: ['litreview']` is a documented
    # customisation, and a migration that overwrote a deliberate override would be worse than
    # one that did nothing.
    # the methods review became a RUNG of design rather than a stage, so anything that named
    # it as a stage input is repaired back
    for st in ("design", "paper"):
        spec = m.stages.get(st)
        if spec and "methodsreview" in (spec.get("inputs") or []):
            changed.append(f"stages.{st}.inputs: -methodsreview")
            if not dry_run:
                spec["inputs"] = [i for i in spec["inputs"] if i != "methodsreview"]
    pa = m.stages.get("paper")
    if pa and pa.get("inputs") == ["litreview", "build", "experiments"]:
        changed.append("stages.paper.inputs: +design (it reads the methods review)")
        if not dry_run:
            pa["inputs"] = ["litreview", "design", "build", "experiments"]
    if m.stages.pop("methodsreview", None) is not None:
        changed.append("stages.methodsreview: removed (it is a rung of design)")

    spec = m.stages.get("methodsreview")
    if spec and spec.get("dir") == "litReviewMethods":
        changed.append("stages.methodsreview.dir: litReviewMethods -> methodsReview")
        if not dry_run:
            spec["dir"] = "methodsReview"

    if changed and not dry_run:
        save_manifest(m, root)
    return changed


METHODS_SCOPE = "METHODS_SCOPE.md"


def methods_scope_brief(root: Path, m: "Manifest") -> Path | None:
    """The design session's statement that this project needs methodological sources.

    Written by `ramus init` into the design stage's designdocs/, naming the methodological
    families the analytical approach requires. It is what OPENS the methods review — the
    decision belongs where the thinking happens, in the conversation, rather than depending
    on someone remembering to create a directory first.
    """
    from haarpi.designdocs import _stamp_of, current_doc
    d = root / (m.stages.get("design", {}).get("dir") or "design") / "designdocs"
    fp = current_doc(d, METHODS_SCOPE)          # datestamped since 2026-12-22; newest is current
    if fp is None or not fp.read_text(encoding="utf-8", errors="replace").strip():
        return None
    # A scope an EARLIER cycle wrote is superseded, not this cycle's statement: a new cycle
    # must say again what methods it has to defend.
    stamp, cycle = _stamp_of(fp, METHODS_SCOPE), design_cycle(root, m)
    if stamp and cycle and stamp < cycle:
        return None
    return fp


def design_cycle(root: Path, m: "Manifest") -> str:
    """The design stage's current cycle (its ramus.yaml `cycle`), or "" if none is recorded."""
    import yaml as _yaml
    p = root / (m.stages.get("design", {}).get("dir") or "design") / "ramus.yaml"
    try:
        return str((_yaml.safe_load(p.read_text()) or {}).get("cycle") or "")
    except Exception:  # noqa: BLE001
        return ""


def _has_methods_review(root: Path, m: "Manifest") -> bool:
    """Has this project asked for a methods review?

    Either the design conversation asked for one (the scope brief), or a config already
    exists — the second covers a review opened by hand before the brief was a thing.
    Most projects need one literature review, and a methods stage that opened for all of
    them would queue a gather nobody wanted, so it stays shut until asked.
    """
    if methods_scope_brief(root, m) is not None:
        return True
    from rabbithole import config as rh
    d = root / rh.REVIEW_KINDS["methods"].dir
    return d.is_dir() and rh.latest_project_file(d) is not None   # a datestamped one counts


def methods_review_pending(root: Path, m: "Manifest") -> bool:
    """Asked for, not yet delivered — the design stage must not mint its prereg yet.

    This is a MINT gate rather than an `inputs` edge, and the difference is the whole flow:
    an input would stop the design session opening at all, and the session is where the
    methods scope comes from.
    """
    from . import naming
    from rabbithole import config as rh
    if not _has_methods_review(root, m):
        return False
    d = root / rh.REVIEW_KINDS["methods"].dir / "output"
    if not d.is_dir():
        return True
    # Released through the claims gate since 2026-11-23 (`…_methodsreview.claims.json`); a
    # project whose methods review was released as a report before that still counts.
    return not any(naming.find_latest_release(d, m.short_title, ext=ext, chain_includes="methodsreview")
                   for ext in ("claims.json", "docx", "md"))


def has_methods_review(root: Path, m: "Manifest") -> bool:
    return _has_methods_review(root, m)

"""The corpus ledger — what role each Zotero item plays in this project.

ONE ZOTERO COLLECTION PER PROJECT, FOREVER. Nothing is ever moved out of it. That single
rule is what this module exists to make possible, and it fixes a whole class of failure:

  * `refs.bib` is built from the collection (`ledger.py` -> `zc.collection_bibtex`), so an
    item that LEAVES the collection leaves the bibliography. `audit` used to quarantine by
    MOVING items between collections, which meant a minted review could acquire a dangling
    citation from a command nobody thought of as touching bibliographies. Reconciliation
    could not catch it either: narrative and refs.bib shrink together.
  * A project can hold more than one review (substantive + methods), and one anchor cannot
    serve two questions. Two collections would split the bibliography; Zotero
    subcollections cannot help, because neither items endpoint recurses, `create_collection`
    cannot make one, and `find_collection` is flat, exact-match and unpaginated.

So role lives HERE, beside the project, not in collection membership:

    item_key · citekey · title · role · locked · added_by

`literature` and `methods` scope INGESTION — each review embeds only its own rows.
`quarantine` is excluded from every review's corpus while the item stays in the collection,
so the bibliography never loses it. Exclusion from the corpus, never from the record.

AUTHORITATIVE, NOT DERIVED. With no subcollection there is nothing to derive a role from,
so this file is state rather than a cache. The mitigation for state that can drift is that
it can be checked: `reconcile()` compares it against the live collection in both directions
and nothing silently disappears.

`locked` records that a human overruled the machine — `--release` sets it, and `audit` must
not re-quarantine a locked row. Without it a release does not survive the next audit, which
is how the verb behaved for as long as quarantine was a move.

THE FILE HAS A READER OUTSIDE THIS REPO. raDash (github.com/dcaler/radash), the read-only
portfolio observatory, reads `version` and each item's `key` to know which Zotero items a
project has admitted. It flags a version it has not seen rather than failing, so a format
change will not crash it — bump `version` when the shape changes, and say so in raDash.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, asdict, field
from pathlib import Path

from . import config as _config

LEDGER_NAME = "corpus_ledger.json"
STATE_DIR = ".haarpi"

# PURPOSE AND STATUS ARE DIFFERENT AXES.
#
#   PURPOSE — what a paper is FOR. A SET, not one value: a paper on sequence analysis applied
#     to funding pathways serves the methods review AND the substantive one, and saying so is
#     the point of keeping one collection. Written by gather, from the review that found it;
#     added to, never replaced, when another review's search surfaces the same paper.
#
#   STATUS  — whether it is IN the corpus at all. `corpus` or `quarantine`. Written by audit,
#     reversible, and lockable against a human's decision.
#
# These were one field for part of an afternoon and it cost the provenance: quarantining a
# METHODS paper overwrote its purpose, so the ledger forgot which review it belonged to and
# releasing it returned everything to `literature`. A paper that serves both reviews could not
# be expressed at all.
LITERATURE = "literature"
METHODS = "methods"
PURPOSES = (LITERATURE, METHODS)

#   Two ways out of the corpus, and they are not the same fact.
#
#   QUARANTINE is a MACHINE verdict: `audit` judged a shared word not to transfer. It is
#     re-judged on every run, it is contestable, and `--release` locks the human's override.
#
#   RETIRED is a HUMAN scope decision: the paper is no longer in scope for the current draft.
#     It is still the project's and still in Zotero and refs.bib. `audit` never judges it —
#     not once — because there is nothing for a word-sense test to say about it.
#
#   Collapsing the second into the first is what DigiPros' 2026-09-19 audit did: fourteen
#   papers from a cut narrative-communication thread were reported as lexical false friends,
#   at ~1m18s each to reach a verdict nobody wanted.
CORPUS = "corpus"
QUARANTINE = "quarantine"
RETIRED = "retired"
STATUSES = (CORPUS, QUARANTINE, RETIRED)
OUT_OF_CORPUS = (QUARANTINE, RETIRED)


@dataclass
class Row:
    key: str                          # Zotero item key — the stable identity
    purpose: list = field(default_factory=lambda: [LITERATURE])   # what it is FOR
    status: str = CORPUS                                          # whether it is IN
    citekey: str = ""
    title: str = ""
    locked: bool = False              # a human ruled on the status; the machine may not overrule
    added_by: str = ""                # which review filed it, or "human"

    def serves(self, purpose: str) -> bool:
        return purpose in self.purpose

    def ingestible(self, purpose: str) -> bool:
        """Does THIS review embed it — it is ours, and it is in the corpus."""
        return self.serves(purpose) and self.status == CORPUS


def _clean_purpose(values) -> list:
    """A sorted, de-duplicated, non-empty purpose set."""
    out = sorted({v for v in (values or ()) if v in PURPOSES})
    return out or [LITERATURE]


def ledger_path(path: str | Path = ".") -> Path:
    """`<project>/.haarpi/corpus_ledger.json` — PROJECT level, not review level.

    One collection is shared by every review in the project, so its ledger is shared too.
    Callers hand us a review directory as often as a project root, so normalise: a review
    root's parent is the project.
    """
    p = Path(path)
    root = _config.work_root(p)
    project = root.parent if root != p or _is_review_dir(p) else p
    return project / STATE_DIR / LEDGER_NAME


def _is_review_dir(p: Path) -> bool:
    return _config.work_root(p) == p


def load(path: str | Path = ".") -> dict[str, Row]:
    """Every row, keyed by Zotero item key. Missing or unreadable file reads as empty —
    a ledger that cannot be parsed must not stop a run; `reconcile` rebuilds it."""
    fp = ledger_path(path)
    if not fp.exists():
        return {}
    try:
        blob = json.loads(fp.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    rows = {}
    for raw in blob.get("items", []):
        key = raw.get("key")
        if not key:
            continue
        # Read every shape this file has had: `role: quarantine` (one field), then
        # `role` + `quarantined` (two, purpose singular), now `purpose` + `status`.
        purpose = raw.get("purpose")
        status = raw.get("status")
        if purpose is None:
            legacy = raw.get("role", LITERATURE)
            if legacy == QUARANTINE:
                purpose, status = [LITERATURE], QUARANTINE
            else:
                purpose = [legacy]
        if status is None:
            status = QUARANTINE if raw.get("quarantined") else CORPUS
        rows[key] = Row(key=key,
                        purpose=_clean_purpose(purpose),
                        status=status if status in STATUSES else CORPUS,
                        citekey=raw.get("citekey", ""),
                        title=raw.get("title", ""),
                        locked=bool(raw.get("locked", False)),
                        added_by=raw.get("added_by", ""))
    return rows


def save(path: str | Path, rows: dict[str, Row]) -> Path:
    fp = ledger_path(path)
    fp.parent.mkdir(parents=True, exist_ok=True)
    body = {"version": 1,
            "items": [asdict(r) for r in sorted(rows.values(), key=lambda r: r.key)]}
    fp.write_text(json.dumps(body, indent=1), encoding="utf-8")
    return fp


def serving(path: str | Path, purpose: str) -> set[str]:
    """Item keys a review should ingest: it serves that purpose, and it is in the corpus."""
    return {k for k, r in load(path).items() if r.ingestible(purpose)}


def add_purpose(path: str | Path, key: str, purpose: str, *, title: str = "",
                added_by: str = "") -> Row:
    """ADD a purpose. A paper both reviews found serves both — that is the whole reason for
    keeping one collection, and replacing here would silently take the first one away."""
    if purpose not in PURPOSES:
        raise ValueError(f"unknown purpose {purpose!r} — expected one of {PURPOSES}")
    rows = load(path)
    cur = rows.get(key)
    if cur is None:
        cur = Row(key=key, purpose=[purpose], title=title, added_by=added_by)
        rows[key] = cur
    else:
        cur.purpose = _clean_purpose(list(cur.purpose) + [purpose])
        cur.title = title or cur.title
        cur.added_by = added_by or cur.added_by
    save(path, rows)
    return cur


def set_purpose(path: str | Path, key: str, purposes, *, title: str = "",
                added_by: str = "") -> Row:
    """REPLACE the purpose set — a human saying what a paper is for, in `collect`."""
    want = _clean_purpose(purposes if isinstance(purposes, (list, tuple, set)) else [purposes])
    bad = [p for p in (purposes if isinstance(purposes, (list, tuple, set)) else [purposes])
           if p not in PURPOSES]
    if bad:
        raise ValueError(f"unknown purpose {bad[0]!r} — expected one of {PURPOSES}")
    rows = load(path)
    cur = rows.get(key)
    if cur is None:
        cur = Row(key=key, purpose=want, title=title, added_by=added_by)
        rows[key] = cur
    else:
        cur.purpose = want
        cur.title = title or cur.title
        cur.added_by = added_by or cur.added_by
    save(path, rows)
    return cur


def set_status(path: str | Path, key: str, status: str, *, locked: bool = False,
               title: str = "", added_by: str = "") -> Row:
    """Record whether a paper is IN the corpus. Leaves its purpose alone.

    Refuses to change a LOCKED row unless locking again — that refusal is the point: `audit`
    calls this to quarantine, and a paper the human released must not be quarantined again on
    the next run. Because purpose is untouched, a released methods paper returns to the
    methods corpus rather than to whichever review the release code happened to name.
    """
    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r} — expected one of {STATUSES}")
    rows = load(path)
    cur = rows.get(key)
    if cur is not None and cur.locked and not locked:
        return cur
    if cur is None:
        cur = Row(key=key, status=status, title=title, added_by=added_by)
        rows[key] = cur
    else:
        cur.status = status
        cur.title = title or cur.title
        cur.added_by = added_by or cur.added_by
    cur.locked = cur.locked or locked
    save(path, rows)
    return cur


def retire(path: str | Path, keys, *, added_by: str = "human") -> list:
    """Take papers out of the corpus because they are no longer in scope.

    Locked by construction: this is a human decision, so the machine must not overrule it,
    and `audit` skips these rows outright rather than judging and re-judging them.
    """
    return [set_status(path, k.lstrip("@"), RETIRED, locked=True, added_by=added_by)
            for k in ([keys] if isinstance(keys, str) else list(keys))]


def restore(path: str | Path, *, keys) -> list:
    """Put retired papers back. Reversal exists because retiring LOCKS the row, so without
    it a mislabel would be a one-way door."""
    rows = load(path)
    want = {k.lstrip("@") for k in ([keys] if isinstance(keys, str) else keys)}
    targets = [k for k in want if rows.get(k) and rows[k].status == RETIRED]
    # Locked stays True: the human ruled, and returning it to the corpus is another human
    # ruling, not permission for the next audit to quarantine it.
    return [set_status(path, k, CORPUS, locked=True, added_by="human") for k in sorted(targets)]


def retired(path: str | Path = ".") -> dict:
    """Retired rows by key — what `audit` must not judge."""
    return {k: r for k, r in load(path).items() if r.status == RETIRED}


@dataclass
class Reconciliation:
    """What the ledger and the live collection disagree about."""
    added: list[Row] = field(default_factory=list)      # in Zotero, had no row
    orphaned: list[Row] = field(default_factory=list)   # had a row, gone from Zotero
    total: int = 0

    @property
    def clean(self) -> bool:
        return not self.added and not self.orphaned


def reconcile(path: str | Path, items: list[dict], *, default_purpose: str = LITERATURE,
              added_by: str = "") -> tuple[dict[str, Row], Reconciliation]:
    """Bring the ledger level with the collection. Pure: returns rows, writes nothing.

    Every item in the collection gets a row — that is the invariant. An item with no row
    is a human addition (rabbitHole writes its own rows when it files a find), and takes
    `default_purpose`, which callers set to the purpose of the review being run: additions made
    while working on the methods review are methods.

    A row whose item has gone is REPORTED, not deleted. Losing the record of a human's
    decision because someone tidied Zotero is exactly the silent drift this guards against;
    the caller decides.
    """
    rows = load(path)
    rec = Reconciliation(total=len(items))
    seen = set()
    for raw in items:
        data = raw.get("data", {}) or {}
        key = data.get("key") or raw.get("key")
        if not key:
            continue
        seen.add(key)
        if key in rows:
            if not rows[key].title:
                rows[key].title = data.get("title", "")
            continue
        row = Row(key=key, purpose=[default_purpose], title=data.get("title", ""),
                  added_by=added_by or "human")
        rows[key] = row
        rec.added.append(row)
    rec.orphaned = [r for k, r in rows.items() if k not in seen]
    return rows, rec


def format_reconciliation(rec: Reconciliation, *, prefix: str = "  ") -> list[str]:
    """Human-readable lines for a run log. Silent when there is nothing to say."""
    out: list[str] = []
    if rec.added:
        out.append(f"{prefix}{len(rec.added)} item(s) in Zotero with no ledger row:")
        for r in rec.added[:20]:
            out.append(f"{prefix}  {r.key}  {(r.title or '?')[:58]:<58} -> "
                       f"{'+'.join(r.purpose)}")
        if len(rec.added) > 20:
            out.append(f"{prefix}  … and {len(rec.added) - 20} more")
    if rec.orphaned:
        out.append(f"{prefix}{len(rec.orphaned)} ledger row(s) whose item is gone from Zotero:")
        for r in rec.orphaned[:20]:
            out.append(f"{prefix}  {r.key}  {(r.title or '?')[:58]}")
    return out


def sync(paths, cfg, gc, *, quiet: bool = False, own: set[str] | None = None,
         claim_all: bool = False) -> Reconciliation:
    """Bring the ledger level with the live collection, and write it.

    Called wherever the collection may have changed under us — after `gather` files its
    finds, and at `collect` once the human has added theirs. New items take the role of
    the review being run, which is the useful default in both cases: rabbitHole's own
    finds belong to the review that searched for them, and a paper you add while working
    on the methods review is a methods paper.

    Network failures are not fatal. A ledger that is one gather behind is repaired by the
    next sync; refusing to run because Zotero was unreachable would be worse.

    Who claims what. `collect` (`claim_all`) is the human's step: what you add while working
    on a review is that review's. Anywhere else, only the items this run itself matched
    (`own`, from gather) take the review's purpose; anything else with no row is filed as
    literature and named in the log. Without that, a methods gather swept six leftover topic
    papers into DigiPros' methods corpus (2026-11-01). A topic review is unaffected: its
    purpose IS literature.
    """
    from . import config as _cfg
    project_root = _cfg.work_root(paths.root).parent
    kind = _cfg.kind_of(paths.root)
    try:
        from . import zotero
        zc = zotero.ZoteroClient(gc)
        try:
            coll = zotero.resolve_collection(zc, cfg)
        except zotero.CollectionError:
            return Reconciliation()
        items = [it for it in zc.collection_items(coll)
                 if (it.get("data", {}) or {}).get("itemType") not in ("attachment", "note")]
    except Exception as e:  # noqa: BLE001
        if not quiet:
            print(f"  [warn] could not sync the corpus ledger ({e}); it will catch up next run.")
        return Reconciliation()

    if claim_all or kind.name == LITERATURE:
        rows, rec = reconcile(project_root, items, default_purpose=kind.name,
                              added_by=kind.name)
    else:
        rows, rec = reconcile(project_root, items, default_purpose=LITERATURE,
                              added_by=kind.name)
        own = own or set()
        for row in rec.added:
            if row.key in own:
                row.purpose = [kind.name]
        for key in own:
            r = rows.get(key)
            if r is not None and r not in rec.added and kind.name not in r.purpose:
                r.purpose = _clean_purpose(list(r.purpose) + [kind.name])
        stray = [r for r in rec.added if r.key not in own]
        if stray and not quiet:
            print(f"  {len(stray)} item(s) this {kind.name} search did not find are filed as "
                  f"{LITERATURE}; if one is a {kind.name} source, claim it at `collect` "
                  f"with --purpose KEY={kind.name}.")
    save(project_root, rows)
    if not quiet:
        for line in format_reconciliation(rec):
            print(line)
    return rec


def run_collect(directory: str = ".", *, purposes: dict[str, str] | None = None,
                statuses: dict[str, str] | None = None,
                default_purpose: str | None = None, ocr: bool = True) -> int:
    """`rabbitHole collect` — code newly-added papers into the ledger and say what is ready.

    Collect has always been the human's step: rabbitHole lists what it could not find, you
    download the PDFs and add them to Zotero. It had no tool support at all — the planner
    queued it with command `None`. This is that support, and it does two things a person
    should not have to do by hand.

    FIRST, every item in the collection gets a purpose — what it is FOR. What rabbitHole
    found already has one (gather wrote it), so anything still missing a row is by
    construction something you added, and it takes the purpose of the review you are standing
    in: additions made while working on the methods review are methods. Override with
    `--purpose KEY=methods`, or `--purpose KEY=literature+methods` for a source that genuinely
    serves both. `--status KEY=quarantine` is the other axis, and locks against a later audit.

    SECOND, it reports which items cannot yet be used — an item with no PDF is in the
    bibliography but will never reach the corpus, and that is worth knowing at collect time
    rather than discovering it in a thin draft weeks later.
    """
    from . import config as _cfg, runlog
    runlog.start()
    cfg = _cfg.load_project(directory)
    gc = _cfg.load_global()
    paths = _cfg.project_paths(directory)
    project_root = _cfg.work_root(directory).parent
    kind = _cfg.kind_of(paths.root)

    print(f"rabbitHole collect — {cfg.project_name} ({kind.name} review)")
    if not (gc.have_zotero and (cfg.zotero.get("collection_key") or cfg.project_name)):
        print("  [error] collect needs a Zotero collection (run gather first).")
        return 1

    rec = sync(paths, cfg, gc, claim_all=True)
    if rec.clean and not purposes and not statuses:
        print(f"  {runlog.stamp()}Ledger is level with the collection "
              f"({rec.total} item(s)); nothing new to code in.")

    for key, spec in (purposes or {}).items():
        try:
            row = set_purpose(project_root, key, [p.strip() for p in spec.split("+")],
                              added_by="human")
        except ValueError as e:
            print(f"  [error] {e}")
            return 1
        print(f"  {key} -> purpose {'+'.join(row.purpose)}")

    for key, spec in (statuses or {}).items():
        try:
            row = set_status(project_root, key, spec, locked=True, added_by="human")
        except ValueError as e:
            print(f"  [error] {e}")
            return 1
        print(f"  {key} -> status {row.status} (locked)")

    if default_purpose and rec.added:
        for row in rec.added:
            set_purpose(project_root, row.key, [default_purpose], added_by="human")
        print(f"  {len(rec.added)} new item(s) -> purpose {default_purpose}")

    rows = load(project_root)
    mine = [r for r in rows.values() if r.ingestible(kind.name)]

    # THIRD, every PDF of this review that is a scan gets a text layer, in Zotero itself
    # (ocr.py): the person adds papers by hand and wants the text to live in the library.
    # Each file is checked once per Zotero md5, so a collect with nothing new costs one
    # children listing per item.
    if ocr and mine:
        from . import ocr as _ocr
        if not _ocr.available():
            print(f"  {runlog.stamp()}[warn] ocrmypdf is not installed: scanned PDFs are not OCR'd.")
        else:
            from .zotero import ZoteroClient
            print(f"  {runlog.stamp()}Checking {len(mine)} PDF(s) for a text layer...")
            counts = _ocr.sweep(ZoteroClient(gc), [r.key for r in mine])
            print(f"  {runlog.stamp()}OCR: " + (", ".join(f"{n} {v}" for v, n in sorted(counts.items()))
                                               or "no PDFs found"))

    have_pdf = {p.stem for p in paths.pdfs.glob("*.pdf")} if paths.pdfs.exists() else set()
    missing = [r for r in mine if r.key not in have_pdf]
    print(f"  {runlog.stamp()}{len(mine)} item(s) carry the '{kind.name}' role; "
          f"{len(mine) - len(missing)} have a PDF.")
    if missing:
        print(f"  {len(missing)} still need one — they are in the bibliography but will not "
              f"reach the corpus until a PDF lands in {paths.pdfs}:")
        for r in missing[:15]:
            print(f"    {r.key}  {(r.title or '?')[:64]}")
        if len(missing) > 15:
            print(f"    … and {len(missing) - 15} more")
    return 0

"""A methods review's decision tables, built from grounded claims (2026-11-20).

A methods review's gate does what a literature review's does: it lets the person judge
COVERAGE and VALIDATE CLAIMS (HAARPi/PLAN_methods_table_gate.html). The claims are grounded
exactly as a literature review's are (cards, the two verifiers, canaries). What differs is the
coverage instrument: not a map of topics but, per methods family, a decision table: the options
in contention, how each behaves, the critique against it, what answers that critique, what
compares them, and what implements them. An empty cell is something a reader would expect and
the corpus does not hold, and a family whose table is sparse is a finding for the design
session, not a defect to tune away.

Three steps, after `cards topics` (where the families stand in for the topics):

    roles   one call a paper: each confirmed claim, in each family it scores useful or central
            on, gets its role (proposes / property / criticises / answers / compares / software
            / none), the option it is about, and the condition it holds under
    table   one call a family: its tagged claims grouped into 2-5 options, each cell CITING CLAIM
            IDS. A cell can only hold confirmed claims; text is kept only where the cell has some
    check   roles again, into roles_check.json, and how often the two runs agree (the bench
            question: are the roles stable enough to build cells from)

No recommended path and no "fits our case" judgement: the choice is made with the person in the
`ramus design` session (2026-11-15, 2026-11-20).
"""
from __future__ import annotations

import html
import re

from . import ground as G

ROLES = ("proposes", "property", "criticises", "answers", "compares", "software", "none")
CELLS = ("proposes", "property", "criticises", "answers", "compares", "software")
FAMILY_MIN = 2                  # a claim joins every family it scores useful (2) or central (3) on
MAX_OPTIONS = 5
esc = lambda s: html.escape(str(s or ""), quote=True)        # noqa: E731


# ── which review, and its families ──────────────────────────────────────────────

def is_methods(project_dir) -> bool:
    from . import config as rhconfig
    return rhconfig.kind_of(project_dir).name == "methods"


def families(cfg) -> list:
    """The methods families, from the review's asks (`gather_topics`): the name is the text
    before the first colon, the rest says what the family covers. They stand in as the topics
    the confirmed claims are scored against."""
    from .facts import Topic
    out = []
    for raw in getattr(cfg, "gather_topics", None) or []:
        s = " ".join(str(raw).split())
        if not s:
            continue
        name, _, covers = s.partition(":")
        out.append(Topic(name=name.strip(), covers=covers.strip()))
    return out


def label(i: int) -> str:
    return f"M{i + 1}"


# ── roles ───────────────────────────────────────────────────────────────────────

ROLE_SYS = """You tag claims from one academic paper for a methods review. The review compares the
ways a procedure can be carried out, so it needs to know what each claim does for that comparison.
Respond with ONLY a JSON object."""

ROLE_PROMPT = """\
Methods families:
{families}

Confirmed claims from one paper ({label}), each with the families it may serve:
{claims}

For each claim and each family listed with it, give:
  "role": one of
     proposes   - introduces or specifies a way of doing the procedure
     property   - shows how a way behaves, or under which condition it holds
     criticises - shows that a way fails, or names a condition under which it does
     answers    - fixes, extends or rebuts a criticism of a way
     compares   - ranks two or more ways head to head
     software   - names an implementation of a way
     none       - says nothing about how this family's procedure is done
  "option": the way of doing it the claim is about, in 2 to 6 words ("" for none; for compares,
            the ways compared, joined by " vs ")
  "condition": the condition the claim holds under, in a few words, or ""

Reply: {{"C1": [{{"family": "M2", "role": "", "option": "", "condition": ""}}], "C2": [...]}}"""


def _scores(run: G.Run):
    """The families and each confirmed claim's scores against them; refuses when they are stale."""
    T, sig, _ = G.topic_listing(run.project)
    store = run.load("topics")
    if store.get("sig") != sig:
        raise SystemExit("cards roles: the confirmed claims are not scored against this review's "
                         "families (run `rabbithole cards topics methods` first)")
    return T, sig, store.get("scores") or {}


def _parse_roles(form: dict, items: list[tuple[str, str, list[int]]]) -> dict[str, list[dict]] | None:
    """The reply as {claim id: [tag, ...]}, keeping only families listed with the claim and
    roles from the list. None when the reply holds nothing usable."""
    out: dict[str, list[dict]] = {}
    for j, (cid, _, fams) in enumerate(items, 1):
        tags = form.get(f"C{j}")
        if isinstance(tags, dict):
            tags = [tags]
        if not isinstance(tags, list):
            continue
        seen, keep = set(), []
        for t in tags:
            if not isinstance(t, dict):
                continue
            m = re.fullmatch(r"\s*M?(\d+)\s*", str(t.get("family") or ""))
            fam = int(m.group(1)) - 1 if m else -1
            role = str(t.get("role") or "").strip().lower()
            if fam not in fams or fam in seen or role not in ROLES:
                continue
            seen.add(fam)
            keep.append({"family": fam, "role": role,
                         "option": "" if role == "none" else " ".join(str(t.get("option") or "").split())[:80],
                         "condition": " ".join(str(t.get("condition") or "").split())[:120]})
        out[cid] = keep
    return out if any(out.values()) else None


def roles(project_dir=".", cfg=None, name: str = "roles") -> dict:
    """Tag every confirmed claim in each family it scores useful or central on. One call a
    paper, kept in work/claims/<name>.json under the families' fingerprint and the model."""
    run = G.Run(project_dir, cfg)
    T, sig, scores = _scores(run)
    model = run.cfg.topic_model
    key = f"{sig}|{model}"
    store = run.load(name)
    if store.get("sig") != key:
        store = {"sig": key, "model": model, "families": [t.name for t in T], "claims": {}}
    listing = "\n".join(f"{label(i)}. {t.name}" + (f" — {t.covers}" if t.covers else "") for i, t in enumerate(T))
    brain = G.brain_for(run.cfg, model)
    done = failed = 0
    for cd in run.cards():
        items = []
        for cid, text in G.confirmed_claims(cd):
            fams = [i for i, s in enumerate(scores.get(cid) or []) if s >= FAMILY_MIN]
            if fams and cid not in store["claims"]:
                items.append((cid, text, fams))
        if not items:
            continue
        lines = "\n".join(f"C{j}. (families: {', '.join(label(f) for f in fams)}) {text}"
                          for j, (_, text, fams) in enumerate(items, 1))
        prompt = ROLE_PROMPT.format(families=listing, label=(cd.meta() or {}).get("label") or cd.citekey,
                                    claims=lines)
        tags = _parse_roles(G.ask(brain, model, prompt, ROLE_SYS, ctx=8192), items)
        if tags is None:
            failed += 1
            G._say(f"cards roles: {cd.citekey}: no usable tags (asked again next run)")
            continue
        store["claims"].update(tags)
        done += 1
        if done % 10 == 0:
            run.dump(name, store)
    run.dump(name, store)
    n = sum(len(v) for v in store["claims"].values())
    G._say(f"cards roles: {done} papers tagged this run, {failed} failed; {n} tags on "
           f"{len(store['claims'])} claims, in {len(T)} families")
    return store


def agreement(a: dict, b: dict) -> dict:
    """How often two role runs agree, on the (claim, family) pairs both tagged."""
    def pairs(s):
        return {(cid, t["family"]): t for cid, ts in (s.get("claims") or {}).items() for t in ts}
    pa, pb = pairs(a), pairs(b)
    both = sorted(set(pa) & set(pb))
    same_role = sum(pa[k]["role"] == pb[k]["role"] for k in both)
    norm = lambda s: " ".join(re.sub(r"[^a-z0-9 ]", " ", s.lower()).split())   # noqa: E731
    same_opt = sum(norm(pa[k]["option"]) == norm(pb[k]["option"]) for k in both
                   if pa[k]["role"] != "none" and pa[k]["role"] == pb[k]["role"])
    used = sum(pa[k]["role"] != "none" and pa[k]["role"] == pb[k]["role"] for k in both)
    return {"pairs": len(both), "only_first": len(set(pa) - set(pb)), "only_second": len(set(pb) - set(pa)),
            "same_role": same_role, "same_role_share": round(same_role / len(both), 3) if both else None,
            "same_option": same_opt, "same_option_share": round(same_opt / used, 3) if used else None}


def check(project_dir=".", cfg=None) -> dict:
    """Tag again into roles_check.json and say how often the two runs agree."""
    run = G.Run(project_dir, cfg)
    if not run.load("roles").get("claims"):
        raise SystemExit("cards roles-check: no roles yet (run `rabbithole cards roles methods` first)")
    second = roles(project_dir, cfg, name="roles_check")
    ag = agreement(run.load("roles"), second)
    second["agreement"] = ag
    run.dump("roles_check", second)
    G._say(f"cards roles-check: {ag['pairs']} claim-family pairs in both runs; same role "
           f"{ag['same_role_share']:.0%}" if ag["pairs"] else "cards roles-check: no pairs in common")
    return ag


# ── the tables ──────────────────────────────────────────────────────────────────

TABLE_SYS = """You build one row-per-option decision table for a methods review from tagged claims.
Use only the claims given; never add an option, a critique or a name they do not carry. Respond
with ONLY a JSON object."""

TABLE_PROMPT = """\
Methods family: {family}
{covers}

Tagged claims (number, role, the option it is about, the claim):
{items}

Group these into the {lo} to {hi} options in contention for this family: the distinct ways of
doing the procedure that the claims are about. Merge names for the same way. A claim that compares
options goes under every option it compares. For each option give the claim numbers that fill each
cell, by the claims' roles:
  "proposes", "property", "criticises", "answers", "compares", "software"
and one plain sentence for each of these, only from the claims in that cell ("" when it is empty):
  "critique": what the criticises claims say against it
  "answer": what the answers claims say in reply
  "software": the implementations the software claims name
Then "open": one sentence on what these claims leave unresolved for this family, or "".

Reply: {{"options": [{{"option": "", "proposes": [], "property": [], "criticises": [], "answers": [],
"compares": [], "software": [], "critique": "", "answer": "", "software_names": ""}}], "open": ""}}"""


def _family_items(T, store: dict, V: dict) -> list[list[dict]]:
    """Per family, its tagged confirmed claims (role other than none), in claim-id order."""
    out: list[list[dict]] = [[] for _ in T]
    for cid in sorted(store.get("claims") or {}):
        if cid not in V or not V[cid].get("confirmed"):
            continue
        for t in store["claims"][cid]:
            if t["role"] != "none" and 0 <= t["family"] < len(T):
                out[t["family"]].append({"id": cid, "claim": V[cid]["claim"], "paper": V[cid]["paper"], **t})
    return out


def _parse_table(form: dict, items: list[dict]) -> dict | None:
    """The reply as options whose cells hold claim ids. A number outside the list, a cell not
    named, and a sentence for an empty cell are all dropped; an option with no claims is dropped."""
    opts = form.get("options")
    if not isinstance(opts, list):
        return None
    out, placed = [], set()
    for o in opts[:MAX_OPTIONS * 2]:
        if not isinstance(o, dict) or not str(o.get("option") or "").strip():
            continue
        row = {"option": " ".join(str(o["option"]).split())[:80]}
        for c in CELLS:
            ids = []
            for x in o.get(c) or []:
                m = re.fullmatch(r"\s*C?(\d+)\s*", str(x))
                if m and 1 <= int(m.group(1)) <= len(items):
                    cid = items[int(m.group(1)) - 1]["id"]
                    if cid not in ids:
                        ids.append(cid)
            row[c] = ids
            placed.update(ids)
        if not any(row[c] for c in CELLS):
            continue
        row["critique"] = " ".join(str(o.get("critique") or "").split()) if row["criticises"] else ""
        row["answer"] = " ".join(str(o.get("answer") or "").split()) if row["answers"] else ""
        row["software_names"] = (" ".join(str(o.get("software_names") or o.get("software_text") or "").split())
                                 if row["software"] else "")
        out.append(row)
    if not out:
        return None
    return {"options": out[:MAX_OPTIONS], "open": " ".join(str(form.get("open") or "").split()),
            "unplaced": [it["id"] for it in items if it["id"] not in placed]}


def table(project_dir=".", cfg=None) -> dict:
    """One call a family: its tagged claims grouped into options, kept in work/claims/table.json.
    A family with no tagged claim gets an empty table without a call: that emptiness is the finding."""
    from . import gate as RG
    run = G.Run(project_dir, cfg)
    T, _, _ = _scores(run)
    store = run.load("roles")
    if not store.get("claims"):
        raise SystemExit("cards table: no roles yet (run `rabbithole cards roles methods` first)")
    V = RG.verdicts(run)
    per = _family_items(T, store, V)
    model = run.cfg.topic_model
    brain = G.brain_for(run.cfg, model)
    fams = []
    for i, (t, items) in enumerate(zip(T, per)):
        fam = {"family": t.name, "label": label(i), "covers": t.covers, "claims": len(items),
               "papers": len({it["paper"] for it in items}), "options": [], "open": "", "unplaced": []}
        if items:
            lines = "\n".join(f"C{j}. [{it['role']}] {it['option']}"
                              + (f" (when: {it['condition']})" if it["condition"] else "") + f": {it['claim']}"
                              for j, it in enumerate(items, 1))
            prompt = TABLE_PROMPT.format(family=t.name, covers=t.covers, items=lines,
                                         lo=2 if len(items) > 1 else 1, hi=MAX_OPTIONS)
            got = _parse_table(G.ask(brain, model, prompt, TABLE_SYS, ctx=16384), items)
            if got is None:
                G._say(f"cards table: {label(i)}: no usable table (the family is shown with its claims only)")
                fam["unplaced"] = [it["id"] for it in items]
                fam["failed"] = True
            else:
                fam.update(got)
        fams.append(fam)
    out = {"roles_sig": store.get("sig"), "model": model, "families": fams}
    run.dump("table", out)
    G._say("cards table: " + "; ".join(f"{f['label']} {len(f['options'])} options from {f['claims']} claims"
                                       for f in fams))
    return out


# ── the gate's table block ──────────────────────────────────────────────────────

_HEADS = (("Option", None), ("How it behaves", "property"), ("The critique", "criticises"),
          ("Answered by", "answers"), ("Compared in", "compares"), ("Software", "software"))


def table_ids(tables: dict) -> set[str]:
    """Every claim id a table cell cites: what the gate's sample is drawn toward."""
    return {cid for f in tables.get("families") or [] for o in f.get("options") or [] for c in CELLS
            for cid in o.get(c) or []}


def thin(f: dict) -> bool:
    """A family a design session should not lean on: under two options, or no critique at all."""
    opts = f.get("options") or []
    return len(opts) < 2 or not any(o.get("criticises") for o in opts)


def block(tables: dict, V: dict, metas: dict) -> str:
    """The tables, one per family, each cell its sentence (if any) over the claims that carry it;
    a claim opens to its passages and the PDF. An empty cell says so."""
    def claims_html(ids):
        lis = []
        for cid in ids:
            r = V.get(cid) or {}
            meta = metas.get(r.get("paper")) or {}
            ev = "".join(f"<blockquote><span class=pg>p.{esc(q.get('page'))}</span> {esc(q.get('text'))}</blockquote>"
                         for q in r.get("passages") or [])
            lis.append(f"<details class=cl><summary><span class=mut>{esc(meta.get('label') or r.get('paper'))}"
                       f"</span> {esc(r.get('claim'))}</summary>{ev}"
                       f"<a class=mut href=\"{esc(meta.get('pdf'))}\">PDF</a> <span class=mut>{esc(cid)}</span></details>")
        return "".join(lis)

    out = []
    for f in tables.get("families") or []:
        opts = f.get("options") or []
        flag = (" <b class=bad>thin: a design session should not lean on it</b>" if thin(f) else "")
        head = (f"<div class=q><h3>{esc(f['label'])}. {esc(f['family'])}{flag}</h3>"
                f"<p class='small mut'>{esc(f.get('covers'))}</p>"
                f"<p class='small mut'>{f.get('claims', 0)} tagged claims from {f.get('papers', 0)} papers, "
                f"{len(opts)} options</p>")
        if not opts:
            out.append(head + "<p class=small><b class=bad>Nothing in the corpus fills this table.</b></p></div>")
            continue
        rows = []
        for o in opts:
            cells = [f"<th>{esc(o['option'])}{claims_html(o.get('proposes') or [])}</th>"]
            for _, c in _HEADS[1:]:
                ids = o.get(c) or []
                text = {"criticises": o.get("critique"), "answers": o.get("answer"),
                        "software": o.get("software_names")}.get(c) or ""
                cells.append(f"<td>{esc(text)}{claims_html(ids)}</td>" if ids else
                             "<td class=empty>nothing in the corpus</td>")
            rows.append("<tr>" + "".join(cells) + "</tr>")
        extra = ""
        if f.get("open"):
            extra += f"<p class=small><b>Open whatever is chosen:</b> {esc(f['open'])}</p>"
        if f.get("unplaced"):
            extra += (f"<details class=small><summary>{len(f['unplaced'])} tagged claims the table did not place"
                      f"</summary>{claims_html(f['unplaced'])}</details>")
        out.append(head + "<div class=tw><table class=dt><tr>"
                   + "".join(f"<td><b>{h}</b></td>" for h, _ in _HEADS) + "</tr>"
                   + "".join(rows) + "</table></div>" + extra + "</div>")
    return "".join(out)

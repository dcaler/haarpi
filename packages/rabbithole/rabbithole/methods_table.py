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
import json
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


def family_sig(project_dir) -> str:
    """A short fingerprint of the review's families: it keys the claims extracted for them, so
    editing the families extracts afresh and another review's families never collide."""
    import hashlib
    from . import config as rhconfig
    try:
        cfg = rhconfig.load_project(project_dir)
    except Exception:  # noqa: BLE001
        return "none"
    text = "\n".join(f"{t.name}: {t.covers}" for t in families(cfg))
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:6]


# ── options: claims extracted for the families (2026-11-20) ─────────────────────
# The card prompt takes a paper's 4-5 headline contributions. That fills a coverage map over
# 191 papers, but a methods family has ~5 papers, and DigiPros' tables got ~8 claims a family
# for six columns. So each paper is read again for what it says about the WAYS of doing each
# family's procedure, one assertion an item (step 4 lost compound claims whose two halves sat in
# different passages). The items are claims like any other: reread, locate, confirm and own
# check them; only the confirmed reach the table.

FACETS = {"what": "proposes", "when": "property", "problem": "criticises", "fix": "answers",
          "compare": "compares", "software": "software"}
OPTIONS_MAX = 14

OPTIONS_SYS = """You read one academic paper for a methods review. The review must choose how to
carry out the procedures listed as families. You report what THIS paper itself shows, proposes or
finds about the specific ways of doing them. Respond with ONLY a JSON object."""

OPTIONS_PROMPT = """Families:
{families}

PAPER: {label}: {title}
{text}

For each family this paper has something of its own to say about, list items. Each item is ONE
assertion about one way of doing the procedure (an "option": a named method, estimator, index,
algorithm or variant):
  "family": "M1" ... the family it serves
  "option": the way it is about, named as the paper names it, 2 to 6 words
  "facet": one of
     what     - what the option is or how it works
     when     - how it behaves, or a condition under which it works or is accurate
     problem  - a way it fails, or a condition under which it fails
     fix      - a remedy the paper gives for a problem of an option
     compare  - a head-to-head result between named options
     software - a named implementation of the option
  "claim": one sentence a reader understands alone. Name the option; never "this method" or
           "the paper". Put in the condition or setting the paper states. Keep the paper's strength.
  "quotes": 1 or 2 passages copied exactly from the text (8 to 40 words), each with its page
           from the [p.N] markers

Rules: one assertion an item (if a sentence would join two findings with "and", make two items).
Only the paper's own results, proposals and arguments, not findings it reports from other work.
Skip families the paper does not address. At most {cap} items.

Reply: {{"items": [{{"family": "M1", "option": "", "facet": "", "claim": "", "quotes": [{{"text": "", "page": 0}}]}}]}}"""


FACET_WORDS = {"what": "what", "how": "what", "definition": "what", "when": "when", "works": "when",
               "condition": "when", "conditions": "when", "behaviour": "when", "behavior": "when",
               "property": "when", "problem": "problem", "problems": "problem", "failure": "problem",
               "fails": "problem", "limitation": "problem", "fix": "fix", "fixes": "fix", "remedy": "fix",
               "compare": "compare", "compared": "compare", "comparison": "compare",
               "software": "software", "implementation": "software", "package": "software"}


def _json_values(raw: str) -> list:
    """Every top-level JSON value in the reply, in order. llama3.3 often writes its items as
    objects one after another with no list around them; reading only the first kept one item
    a paper (bench 2b: ten papers) and, before 1c0af64, none."""
    text = G._no_trailing_commas(re.sub(r"```(?:json)?", "", raw or ""))
    dec, out, i = json.JSONDecoder(), [], 0
    while (m := re.compile(r"[\[{]").search(text, i)):
        try:
            v, end = dec.raw_decode(text, m.start())
        except json.JSONDecodeError:
            i = m.start() + 1
            continue
        out.append(v)
        i = end
    return out


def _candidates(v, family=None) -> list[dict]:
    """Every object in a reply that carries a claim, whatever the nesting: {"items": [...]}, a bare
    list, {"M2": [...]} or [{"family": "M2", "items": [...]}]. A claim with no family of its own
    takes its parent's."""
    out = []
    if isinstance(v, list):
        for x in v:
            out += _candidates(x, family)
    elif isinstance(v, dict):
        fam = v.get("family", family)
        if "claim" in v:
            out.append({**v, "family": fam})
        else:
            for k, x in v.items():
                if isinstance(x, (list, dict)):
                    out += _candidates(x, k if re.match(r"\s*M\d", str(k)) else fam)
    return out


def _family(value, names: list[str]) -> int:
    """A family index from "M2", "M2: Clustering...", "2", or the family's name; -1 if none."""
    s = str(value or "").strip()
    m = re.match(r"(?:M\s*)?(\d+)\b", s, re.I)
    if m:
        return int(m.group(1)) - 1
    low = s.lower()
    hits = [i for i, n in enumerate(names) if low and (low in n.lower() or n.lower() in low)]
    return hits[0] if len(hits) == 1 else -1


def _facet(value) -> str:
    words = re.findall(r"[a-z]+", str(value or "").lower())
    return next((FACET_WORDS[w] for w in words if w in FACET_WORDS), "")


def _parse_options(form, pages: dict, citekey: str, sig: str, names: list[str], start: int = 0) -> list[dict]:
    from .facts import find_quote
    out, seen = [], set()
    for it in form if isinstance(form, list) else _candidates(form):
        if not isinstance(it, dict):
            continue
        fam = _family(it.get("family"), names)
        facet = _facet(it.get("facet"))
        claim = " ".join(str(it.get("claim") or "").split())
        option = " ".join(str(it.get("option") or "").split())[:80]
        if not (0 <= fam < len(names)) or not facet or not claim or not option or claim.lower() in seen:
            continue
        seen.add(claim.lower())
        quotes = []
        for q in (it.get("quotes") or [])[:2]:
            q = q if isinstance(q, dict) else {"text": str(q)}
            text = str(q.get("text") or "").strip()
            if text:
                hint = G._page(q.get("page"))
                quotes.append({"text": text, "page": hint, "found": find_quote(text, pages, hint)})
        out.append({"id": f"{citekey}#{sig}.{start + len(out) + 1}", "claim": claim, "quotes": quotes,
                    "verbatim": bool(quotes) and all(q["found"] for q in quotes),
                    "family": fam, "option": option, "facet": facet})
    return out


def options_due(cd, sig: str, model: str) -> bool:
    """Has this paper still to be read for its options? Read means read by this model, and it
    either gave items or every reply parsed and listed none."""
    meta = cd.meta() or {}
    return not ((meta.get("extra_by") or {}).get(sig) == model and (
        (meta.get("extra_claims") or {}).get(sig) or (meta.get("extra_none") or {}).get(sig)))


def options(project_dir=".", cfg=None, part: int = 0, parts: int = 1) -> dict:
    """Each paper read once more for its own claims about the families' options; kept on the card
    under the families' fingerprint (`extra_claims`), so only this review's run sees them.

    A paper counts as read when it gave items, or when every reply parsed and listed none (it has
    nothing to say). Otherwise (no JSON, an error, or items all dropped) it is read again next run:
    bench 2 (1775) stored 16 papers' empty results as done, with no way to tell why. Every reply
    is kept in work/claims/options_raw/<citekey>.txt."""
    run = G.Run(project_dir, cfg)
    sig, model = run.extra, run.cfg.extractor
    pc = _project_cfg(run.project)
    T = families(pc)
    names = [t.name for t in T]
    listing = "\n".join(f"{label(i)}. {t.name}" + (f" — {t.covers}" if t.covers else "") for i, t in enumerate(T))
    rawdir = run.dir / "options_raw"
    brain, done, total, failed = None, 0, 0, []
    for i, cd in enumerate(run.cards()):
        if i % parts != part:
            continue
        if not options_due(cd, sig, model):
            continue
        meta = cd.meta() or {}
        brain = brain or G.brain_for(run.cfg, model)
        text, t0 = cd.text(), G.time.time()
        read = G.card_read(text)
        windows = read["windows"] if read["mode"] == "merge" else [read["text"]]
        pages, items, bad, replies = G.page_texts(text), [], [], []
        # a re-read numbers its items after every id this paper has used: the steps cache their
        # answers by claim id, so a reused id would inherit another claim's verdicts
        used = [int(m.group(1)) for x in (meta.get("extra_claims") or {}).get(sig) or []
                if (m := re.search(r"\.(\d+)$", str(x.get("id") or "")))]
        seq = max([(meta.get("extra_seq") or {}).get(sig) or 0, *used])
        for w, win in enumerate(windows):
            prompt = OPTIONS_PROMPT.format(families=listing, label=meta.get("label") or cd.citekey,
                                           title=meta.get("title") or "", text=win, cap=OPTIONS_MAX)
            raw: list = []
            G.ask(brain, model, prompt, OPTIONS_SYS, raw=raw)
            values = _json_values(raw[-1]) if raw else []
            cands = _candidates(values)
            got = _parse_options(cands, pages, cd.citekey, sig, names, start=seq + len(items))
            items += got
            replies.append(f"=== window {w + 1} of {len(windows)}: {len(cands)} candidates, "
                           f"{len(got)} kept ===\n" + "\n--- retry ---\n".join(map(str, raw)))
            if not values or (cands and not got):
                bad.append(f"window {w + 1}: " + ("no JSON in the reply" if not values
                                                   else f"all {len(cands)} items dropped"))
        meta = cd.meta() or {}                     # re-read: another worker may have written it
        meta.setdefault("extra_claims", {})[sig] = items[:OPTIONS_MAX * len(windows)]
        meta.setdefault("extra_seq", {})[sig] = seq + len(items)
        rawdir.mkdir(parents=True, exist_ok=True)               # every reply kept: a parser fix
        (rawdir / f"{cd.citekey}.txt").write_text("\n\n".join(replies), encoding="utf-8")  # re-reads it
        who = meta.get("label") or cd.citekey
        if items or not bad:
            meta.setdefault("extra_by", {})[sig] = model
            if not items:
                meta.setdefault("extra_none", {})[sig] = True
        else:
            (meta.get("extra_by") or {}).pop(sig, None)
            failed.append(cd.citekey)
        cd.write_meta(meta)
        done, total = done + 1, total + len(items)
        why = f" ({'; '.join(bad)}; replies in options_raw/{cd.citekey}.txt, read again next run)" if bad and not items else ""
        G._say(f"cards options: {who} — {len(items)} items in {G.time.time() - t0:.0f}s{why}")
    G._say(f"cards options: {done} papers read this run, {total} items"
           + (f"; {len(failed)} gave nothing usable: {', '.join(failed)}" if failed else ""))
    return {"papers": done, "items": total, "failed": failed}


def _project_cfg(project_dir):
    from . import config as rhconfig
    return rhconfig.load_project(project_dir)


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
    given = {c["id"]: c for cd in run.cards() for c in cd.claims() if c.get("facet") in FACETS}
    for cd in run.cards():
        items = []
        for cid, text in G.confirmed_claims(cd):
            if cid in given:                       # extracted for its family: tagged at extraction
                c = given[cid]
                store["claims"][cid] = [{"family": c["family"], "role": FACETS[c["facet"]],
                                         "option": c["option"], "condition": "", "given": True}]
                continue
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
    def pairs(s):          # tags given at extraction are the same in both runs: left out
        return {(cid, t["family"]): t for cid, ts in (s.get("claims") or {}).items() for t in ts
                if not t.get("given")}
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
# Rows are options, columns what a methods reader asks of each: what it is, when it works, its
# problems, their fixes, head-to-head results, software. A cell is one short phrase drawn only
# from the claims it cites, and under it one chip a paper (2026-11-20: the first page printed
# every claim in full and listed a paper once a claim, so a family ran to screens).

COLS = (("what", "proposes", "What it is"), ("when", "property", "Works when"),
        ("problems", "criticises", "Problems"), ("fixes", "answers", "Fixes"),
        ("compared", "compares", "Compared"), ("software", "software", "Software"))
PHRASE_WORDS = 18

TABLE_SYS = """You build one row-per-option decision table for a methods review from tagged claims.
Use only the claims given; never add an option, a property, a problem or a name they do not
carry. Respond with ONLY a JSON object."""

TABLE_PROMPT = """\
Methods family: {family}
{covers}

Tagged claims (number, role, the option it is about, the claim):
{items}

Group these into the {lo} to {hi} options in contention for this family: the distinct ways of
doing the procedure, named as a methods reader would name them (a method, estimator, index or
algorithm; never a topic like "choosing a measure"). Merge names for the same way. A compares
claim goes under every option it compares.

For each option and each column below, give the numbers of the claims whose role fills it, and a
phrase of at most {words} words saying what those claims say (nothing else):
  "what"     from proposes claims   - what the option is
  "when"     from property claims   - how it behaves, when it works
  "problems" from criticises claims - how or when it fails
  "fixes"    from answers claims    - remedies for its problems
  "compared" from compares claims   - how it fares against the others
  "software" from software claims   - its implementations
Then "open": one sentence on what these claims leave unresolved for this family, or "".

Reply: {{"options": [{{"option": "", "what": {{"text": "", "ids": []}}, "when": {{"text": "", "ids": []}},
"problems": {{"text": "", "ids": []}}, "fixes": {{"text": "", "ids": []}}, "compared": {{"text": "", "ids": []}},
"software": {{"text": "", "ids": []}}}}], "open": ""}}"""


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


def _phrase(text) -> str:
    words = " ".join(str(text or "").split()).split()
    return " ".join(words[:PHRASE_WORDS]) + (" …" if len(words) > PHRASE_WORDS else "")


def _parse_table(form: dict, items: list[dict]) -> dict | None:
    """The reply as options whose cells hold a phrase and claim ids. An id outside the list, or
    whose claim's role is not the column's, is dropped; a phrase with no ids left is dropped; an
    option with no claims is dropped."""
    opts = form.get("options")
    if not isinstance(opts, list):
        return None
    out, placed = [], set()
    for o in opts[:MAX_OPTIONS * 2]:
        if not isinstance(o, dict) or not str(o.get("option") or "").strip():
            continue
        row = {"option": " ".join(str(o["option"]).split())[:80]}
        for col, role, _ in COLS:
            cell = o.get(col) if isinstance(o.get(col), dict) else {}
            ids = []
            for x in cell.get("ids") or []:
                m = re.fullmatch(r"\s*C?(\d+)\s*", str(x))
                if m and 1 <= int(m.group(1)) <= len(items):
                    it = items[int(m.group(1)) - 1]
                    if it["role"] == role and it["id"] not in ids:
                        ids.append(it["id"])
            row[col] = {"text": _phrase(cell.get("text")) if ids else "", "ids": ids}
            placed.update(ids)
        if not any(row[c]["ids"] for c, _, _ in COLS):
            continue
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
            prompt = TABLE_PROMPT.format(family=t.name, covers=t.covers, items=lines, words=PHRASE_WORDS,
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

def _ids(o: dict, col: str) -> list[str]:
    cell = o.get(col)
    return (cell.get("ids") if isinstance(cell, dict) else cell) or []


def table_ids(tables: dict) -> set[str]:
    """Every claim id a table cell cites: what the gate's sample is drawn toward."""
    return {cid for f in tables.get("families") or [] for o in f.get("options") or [] for c, _, _ in COLS
            for cid in _ids(o, c)}


def filled(f: dict) -> dict[str, int]:
    """How many of the family's options have each column filled."""
    return {c: sum(bool(_ids(o, c)) for o in f.get("options") or []) for c, _, _ in COLS}


def thin(f: dict) -> bool:
    """A family a design session should not lean on: under two options, or no problem named."""
    return len(f.get("options") or []) < 2 or not filled(f)["problems"]


def summary(tables: dict) -> str:
    """The coverage check: one row a family, counts only, each linking to its table."""
    head = ("<tr><th>Family</th><th>Claims</th><th>Papers</th><th>Options</th>"
            + "".join(f"<th>{h}</th>" for _, _, h in COLS) + "<th></th></tr>")
    rows = []
    for f in tables.get("families") or []:
        n, k = filled(f), len(f.get("options") or [])
        cells = "".join(f"<td class='{'empty' if not n[c] else ''}'>{n[c]}</td>" for c, _, _ in COLS)
        rows.append(f"<tr><td><a href='#fam-{esc(f['label'])}'>{esc(f['label'])} {esc(f['family'])}</a></td>"
                    f"<td>{f.get('claims', 0)}</td><td>{f.get('papers', 0)}</td><td>{k}</td>{cells}"
                    f"<td>{'<b class=bad>thin</b>' if thin(f) else ''}</td></tr>")
    return ("<div class=tw><table class='dt sum'>" + head + "".join(rows) + "</table></div>"
            "<p class='small mut'>Each column counts the options with that cell filled.</p>")


def paper_link(meta: dict, fallback: str = "") -> str:
    """A paper's author label, linked to its PDF in Zotero when it has one. Inside a <summary> the
    link opens the PDF and the arrow beside it opens the claims (a link there does not toggle)."""
    label = esc(meta.get("label") or fallback)
    return f"<a class=pl href=\"{esc(meta['pdf'])}\">{label}</a>" if meta.get("pdf") else label


def block(tables: dict, V: dict, metas: dict, with_summary: bool = True) -> str:
    """The summary (unless the page shows it elsewhere), then one table a family. A cell is its phrase over one chip a paper; a chip
    opens to that paper's claims, each with its passages and the PDF."""
    def chips(ids):
        by: dict[str, list[str]] = {}
        for cid in ids:
            by.setdefault((V.get(cid) or {}).get("paper") or cid.split("#")[0], []).append(cid)
        out = []
        for paper, cids in by.items():
            meta = metas.get(paper) or {}
            body = ""
            for cid in cids:
                r = V.get(cid) or {}
                ev = "".join(f"<blockquote><span class=pg>p.{esc(q.get('page'))}</span> {esc(q.get('text'))}"
                             f"</blockquote>" for q in r.get("passages") or [])
                body += f"<p>{esc(r.get('claim'))} <span class=mut>{esc(cid)}</span></p>{ev}"
            n = f" ·{len(cids)}" if len(cids) > 1 else ""
            out.append(f"<details class=chip><summary>{paper_link(meta, paper)}{n}</summary>{body}"
                       f"<a class=mut href=\"{esc(meta.get('pdf'))}\">PDF</a></details>")
        return "".join(out)

    out = [summary(tables)] if with_summary else []
    for f in tables.get("families") or []:
        opts = f.get("options") or []
        flag = " <b class=bad>thin</b>" if thin(f) else ""
        head = (f"<div class=q id='fam-{esc(f['label'])}'><h3>{esc(f['label'])}. {esc(f['family'])}{flag}</h3>"
                f"<p class='small mut'>{esc(f.get('covers'))}</p>")
        if not opts:
            out.append(head + "<p class=small><b class=bad>Nothing in the corpus fills this table.</b></p></div>")
            continue
        rows = []
        for o in opts:
            cells = [f"<th>{esc(o['option'])}</th>"]
            for c, _, _ in COLS:
                cell = o.get(c) if isinstance(o.get(c), dict) else {"text": "", "ids": o.get(c) or []}
                cells.append(f"<td>{esc(cell.get('text'))}{chips(cell['ids'])}</td>" if cell["ids"] else
                             "<td class=empty title='nothing in the corpus'>—</td>")
            rows.append("<tr>" + "".join(cells) + "</tr>")
        extra = ""
        if f.get("open"):
            extra += f"<p class=small><b>Open whatever is chosen:</b> {esc(f['open'])}</p>"
        if f.get("unplaced"):
            extra += (f"<details class=small><summary>{len(f['unplaced'])} tagged claims the table did not place"
                      f"</summary>{chips(f['unplaced'])}</details>")
        out.append(head + "<div class=tw><table class=dt><tr><th>Option</th>"
                   + "".join(f"<th>{h}</th>" for _, _, h in COLS) + "</tr>"
                   + "".join(rows) + "</table></div>" + extra + "</div>")
    return "".join(out)

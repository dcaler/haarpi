"""The claims gate: the one page a person reads before a project's claims reach raconteur.

Ported from bench FP's gate (devtools/bench/fp_gate.py, task 1601) on 2026-11-13, when that run
became the rabbitHole procedure. No model. It reads the project's cards and its closed run
(`work/claims/close.json`) and writes, into the litreview's output/:

    {YYMMDD}_{project}_litreview_gate_ra.html      the gate page

The contribution map it opens with is carried inside the page (an iframe's srcdoc), so the page is
one file (user, 2026-11-23; it used to be a second, _gatemap_ra.html).

The page saves the person's answers as `{YYMMDD}_{project}_litreview_gate_ra_DCR.json`: the
chain ends in their initials, so `haarpi next` reads it as finished markup, and only `next`
releases (`release`, below). Accepting is the person's: nothing is released without a saved
"pass".

What the page holds, in order: the map (topics, the papers under each, how much of each was
confirmed); what the planted canaries say slipped past both verifiers; a sample of confirmed
claims to judge, which measures how often a confirmed claim is still wrong; and, per topic,
what a reader of the field would expect and not find (each line goes to gather as a search).

Papers are placed by their confirmed claims' topic scores (`cards topics`): a paper goes under
every topic it has a central claim, or two useful ones, for, else its best topic; a paper with
no confirmed claim, or none of any use, is unplaced. Each claim in the release carries its own
scores.
"""
from __future__ import annotations

import html
import json
import random
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

from . import ground as G
from . import mindmap as MM

SAMPLE, PER_PAPER = 25, 2
WRONG_FOR_NO_CONFIDENCE = 2         # the page suggests "no confidence" from this many wrong
CENTRAL, USEFUL = 1, 2              # a paper serves a topic with 1 central or 2 useful facts
OUTCOMES = ("pass", "no_confidence", "hold")
RELEASE_FORMAT = "claims-release/1"
DIRECTION = re.compile(r"\b(increas|decreas|higher|lower|more|less|fewer|greater|reduc|improv|rais|boost|"
                       r"hinder|positive|negative|accelerat|slow|outperform|associated with)", re.I)
esc = lambda s: html.escape(str(s or ""), quote=True)        # noqa: E731


# ── names ───────────────────────────────────────────────────────────────────────

def page_name(short: str, date: str, infix: str = "litreview") -> str:
    return f"{date}_{short}_{infix}_gate_ra.html"


def answers_name(short: str, date: str, initials: str, infix: str = "litreview") -> str:
    return f"{date}_{short}_{infix}_gate_ra_{initials}.json"


def release_name(short: str, date: str, infix: str = "litreview") -> str:
    """No author token: a release (haarpi.naming)."""
    return f"{date}_{short}_{infix}.claims.json"


def _infix(run: G.Run) -> str:
    from . import config as rhconfig
    return rhconfig.kind_of(run.project).infix


# ── what the page is built from ─────────────────────────────────────────────────

def _project(run: G.Run):
    from . import config as rhconfig
    return rhconfig.load_project(run.project)


def verdicts(run: G.Run) -> dict[str, dict]:
    """Every claim's verdict on this project's cards (close writes them), with its paper."""
    out = {}
    for cd in run.cards():
        for cid, r in (cd.step("verdict").get("claims") or {}).items():
            out[cid] = dict(r, paper=cd.citekey)
    return out


def claim_scores(run: G.Run) -> tuple[list, dict[str, list[int]]]:
    """The project's topics and each confirmed claim's scores against them. Refuses when the
    claims are not scored against the topics as they now stand."""
    T, sig, _ = G.topic_listing(run.project)
    store = run.load("topics")
    if store.get("sig") != sig:
        raise SystemExit("cards: the confirmed claims are not scored against this project's topics "
                         "(run `rabbithole cards topics` first)")
    return T, store.get("scores") or {}


def _per_paper(V: dict[str, dict], scores: dict[str, list[int]]) -> dict[str, list[list[int]]]:
    per: dict[str, list[list[int]]] = defaultdict(list)
    for cid, r in V.items():
        if r.get("confirmed") and cid in scores:
            per[r["paper"]].append(scores[cid])
    return per


def placement(per_paper: dict[str, list[list[int]]], n_topics: int) -> dict[str, list[int]]:
    out = {}
    for ck, rows in per_paper.items():
        c = [sum(r[t] >= 3 for r in rows if t < len(r)) for t in range(n_topics)]
        u = [sum(r[t] == 2 for r in rows if t < len(r)) for t in range(n_topics)]
        tot = [sum(r[t] for r in rows if t < len(r)) for t in range(n_topics)]
        ts = [t for t in range(n_topics) if c[t] >= CENTRAL or u[t] >= USEFUL]
        if not ts and n_topics and max(tot) > 0:
            ts = [max(range(n_topics), key=lambda t: tot[t])]
        out[ck] = ts
    return out


def pick_sample(confirmed: list[dict], seed: int, n: int = SAMPLE, per_paper: int = PER_PAPER,
                prefer: set[str] | None = None) -> list[dict]:
    """`n` confirmed claims at random, twice as likely to have a direction (the kind the
    canaries show slips most), at most `per_paper` from one paper. A methods gate passes the
    claims its tables cite as `prefer`: those are what reach the design session, so they are
    four times as likely to be drawn."""
    rng = random.Random(seed)
    pool = [(r, (2.0 if DIRECTION.search(r["claim"]) else 1.0) * (4.0 if prefer and r["id"] in prefer else 1.0))
            for r in sorted(confirmed, key=lambda r: r["id"])]
    pick, used = [], Counter()
    while len(pick) < n and pool:
        r = rng.choices([p for p, _ in pool], weights=[w for _, w in pool])[0]
        pool = [(p, w) for p, w in pool if p is not r]
        if used[r["paper"]] < per_paper:
            used[r["paper"]] += 1
            pick.append(r)
    return pick


# ── the page ────────────────────────────────────────────────────────────────────

def _map(run: G.Run, metas: dict, by_paper: dict, n_claims: dict, placed: dict, names: list[str],
         short: str) -> str:
    themes = names + [MM.UNPLACED]
    papers, details = [], {}
    for ck, meta in metas.items():
        ts = placed.get(ck) or []
        conf = by_paper.get(ck) or []
        papers.append(MM.Paper(key=ck, label=meta.get("label") or ck,
                               theme=names[ts[0]] if ts else MM.UNPLACED,
                               phrase=conf[0]["claim"] if conf else (meta.get("title") or ""),
                               importance=len(conf)))
        details[ck] = {"facts": [{"text": r["claim"], "where": f"p.{(r.get('passages') or [{}])[0].get('page', '?')}",
                                  "link": meta.get("pdf") or ""} for r in conf],
                       "counts": f"{len(conf)} of {n_claims.get(ck, 0)} claims confirmed",
                       **({"zotero": meta["zotero"]} if meta.get("zotero") else {})}
    m = MM.Mindmap(themes=[t for t in themes if any(p.theme == t for p in papers)], papers=papers, edges=[])
    return MM.to_html(m, title=f"Claims map — {short}", corpus_size=len(papers), details=details)


# What each check asks, and what each planted kind is, in the words the gate page uses.
CHECKS = {
    "step 2": "Each verifier rereads the paper's pages: does the paper say this?",
    "step 4": "Each verifier reads only the passage the other one quoted: does it say this?",
    "step 2b": "Is this the paper's own result, not one it cites?",
}
PLANTED = {
    "direction": "a direction word flipped (increases \u2192 decreases)",
    "number": "a number changed (3 \u2192 6)",
    "foreign": "another paper's claim, shown as this paper's",
    "setting": "the claim moved into another paper's setting (\u201c\u2026, in hospital wards\u201d)",
    "neighbour": "another claim from the same paper, shown over this claim's passage",
    "cited": "\u201cX (2006) found Y\u201d rewritten as the paper's own \u201cY\u201d",
}


def _interval(s: dict) -> str:
    return f"{s['low']:.0%} \u2013 {s['high']:.0%}"


def _slips_block(close: dict) -> str:
    """One table per check, each on its own planted claims, then the end-to-end table: the
    step-2 plants that got through, carried on through steps 3 and 4 as a real claim would go
    (user, 2026-12-18: the per-check rows read as duplicates, and as if the later check caught
    the earlier one's slips, which they cannot show)."""
    holds = close.get("holds") or []
    head = (f"<p class=small><b class=bad>Held:</b> {esc('; '.join(holds))}. Nothing can be released until "
            f"this kind is caught again.</p>" if holds else
            "<p class=small>No kind gets past both verifiers often enough to hold the release. The line is more "
            "than 1 in 10, even at the low end of the 95% interval. Counts in red are planted claims that got "
            "through; with so few planted, the interval says how far the true rate could be from the count.</p>")
    un = close.get("unanswered") or {}
    if un:
        head = (f"<p class=small><b class=bad>Not measured:</b> {esc(', '.join(f'{c}: {n}' for c, n in un.items()))} "
                "verifier answers to planted claims are missing or answer an earlier planting. Re-run the "
                "verifier steps before reading these tables.</p>") + head
    out = [head, "<p class=small>Each check below is tested on <b>its own</b> planted claims, so each table says "
           "how leaky that one check is alone. A real claim has to pass every check in turn; the last table "
           "follows the step-2 plants that got through on into the next checks, as a real claim would go.</p>"]
    for chk, per in (close.get("canaries") or {}).items():
        rows = []
        for kind, s in per.items():
            got = f"{s['slipped']} of {s['planted']}"
            flag = " <b class=bad>holds the release</b>" if s["holds"] else ""
            rows.append(f"<tr><td>{esc(PLANTED.get(kind, kind))}</td>"
                        f"<td>{f'<b class=bad>{got}</b>' if s['slipped'] else got}</td>"
                        f"<td>{_interval(s)}{flag}</td></tr>")
        out.append(f"<p class=small><b>{esc(CHECKS.get(chk, chk))}</b></p>"
                   "<table class=small><tr><td><b>What was planted</b></td><td><b>Got past both verifiers</b></td>"
                   "<td><b>95% interval</b></td></tr>" + "".join(rows) + "</table>")
    out.append(_end_to_end_block(close))
    return "".join(out)


def _end_to_end_block(close: dict) -> str:
    e2e = close.get("end_to_end")
    title = "<p class=small><b>End to end: the step-2 plants, followed through every check a real claim meets</b></p>"
    if e2e is None:
        return title + "<p class=small>Not measured in this run.</p>"
    step2 = (close.get("canaries") or {}).get("step 2") or {}
    rows = []
    for kind, s in e2e.items():
        past2 = (step2.get(kind) or {}).get("slipped", 0)
        got = f"{s['slipped']} of {s['planted']}"
        rows.append(f"<tr><td>{esc(PLANTED.get(kind, kind))}</td><td>{s['planted']}</td><td>{past2}</td>"
                    f"<td>{f'<b class=bad>{got}</b>' if s['slipped'] else got}</td><td>{_interval(s)}</td></tr>")
    return (title + "<p class=small>A plant that gets past step 2 goes on as a real claim would: each verifier's "
            "quoted passage must be found in the paper, then each verifier reads only the passage the other one "
            "quoted. The hold line stays per check, above; this table is the rate at which a planted error "
            "reaches the confirmed claims. (Step 2b looks for a different error and is not in this chain.)</p>"
            "<table class=small><tr><td><b>What was planted</b></td><td><b>Planted at step 2</b></td>"
            "<td><b>Got past step 2</b></td><td><b>Got past every check</b></td><td><b>95% interval</b></td></tr>"
            + "".join(rows) + "</table>")


# The verifiers judged each passage alone; a person judging the claim sometimes needs the set-up
# just before it (Cale, DigiPros methods gate, 2026-12-10). The card text keeps no reliable
# paragraph breaks (its blank lines are mostly page breaks), so the context is counted in
# sentences: CONTEXT_BEFORE before the passage and CONTEXT_AFTER after it, shown greyed out so
# what the verifiers saw stays plain.
CONTEXT_BEFORE, CONTEXT_AFTER = 3, 1


def passage_context(full: str, start: int, end: int, before: int = CONTEXT_BEFORE,
                    after: int = CONTEXT_AFTER) -> tuple[str, str]:
    """The text just before [start, end) and just after it, in whole sentences."""
    from .canaries import sentences
    from .facts import _passage_text
    if not full or end <= start:
        return "", ""
    spans = list(sentences(full))
    i = next((n for n, (a, b) in enumerate(spans) if b > start), 0)
    j = next((n for n, (a, b) in enumerate(spans) if b >= end), len(spans) - 1)
    a = spans[max(0, i - before)][0] if before else start
    b = spans[min(len(spans) - 1, j + after)][1] if after else end
    pre = _passage_text(full[a:start]) if a < start else ""
    post = _passage_text(full[end:b]).lstrip("…") if b > end else ""
    return pre, post


def _evidence(q: dict, full: str) -> str:
    """One passage as the gate shows it: greyed context, the page, the passage itself."""
    pre, post = ("", "")
    if full and isinstance(q.get("start"), int) and isinstance(q.get("end"), int):
        pre, post = passage_context(full, q["start"], q["end"])
    return (f"<blockquote>{f'<span class=ctx>{esc(pre)}</span> ' if pre else ''}"
            f"<span class=pg>p.{esc(q['page'])}</span> <span class=ev>{esc(q['text'])}</span>"
            f"{f' <span class=ctx>{esc(post)}</span>' if post else ''}</blockquote>")


def build(project_dir=".", cfg=None, seed: int | None = None, initials: str = "DCR",
          short: str | None = None) -> Path:
    """Write the gate page and its map into the litreview's output/; return the page."""
    run = G.Run(project_dir, cfg)
    close = run.load("close")
    if not close:
        raise SystemExit("cards gate: no closed run (run `cards close` first)")
    pc = _project(run)
    short = short or pc.project_name or run.project.name
    T, scores = claim_scores(run)
    names = [t.name for t in T]
    question = (pc.questions or [""])[0]
    date = time.strftime("%y%m%d")
    infix = _infix(run)
    from . import methods_table as MT
    methods = MT.is_methods(run.project)
    tables = run.load("table") if methods else {}
    if methods and not tables.get("families"):
        raise SystemExit("cards gate: a methods review's gate opens with its tables "
                         "(run `rabbithole cards roles methods` and `cards table methods` first)")
    prev = run.load("gate")
    # a fresh gate draws a fresh sample: the seed after the last one, or today's date
    seed = int(seed if seed is not None else (prev["seed"] + 1 if prev.get("seed") else date))
    V = verdicts(run)
    metas = {cd.citekey: cd.meta() or {} for cd in run.cards()}
    kinds = run.kinds()
    conf = [dict(r, id=cid) for cid, r in V.items() if r["confirmed"]]
    by_paper = defaultdict(list)
    for r in sorted(conf, key=lambda r: r["id"]):
        by_paper[r["paper"]].append(r)
    n_claims = Counter(r["paper"] for r in V.values())
    placed = placement(_per_paper(V, scores), len(names))
    cited = sum(1 for r in V.values() if (r.get("failed_at") or "").startswith("step 2b"))

    out = Path(run.paths.output)
    out.mkdir(parents=True, exist_ok=True)
    map_html = _map(run, metas, by_paper, n_claims, placed, names, short)

    # only claims never judged at an earlier gate (PLAN §5): a judged claim is pinned
    seen = judged_ids(run, V)
    fresh = [r for r in conf if r["id"] not in seen]
    pick = pick_sample(fresh, seed, prefer=MT.table_ids(tables)) if methods else pick_sample(fresh, seed)
    cards, texts = [], {}
    for i, r in enumerate(pick, 1):
        meta = metas[r["paper"]]
        full = texts.setdefault(r["paper"], run.card(r["paper"]).text())
        ev = "".join(_evidence(q, full) for q in r.get("passages") or [])
        rid = esc(r["id"])
        cards.append(
            f"<div class=card><div class=head><span class=mut>{i} / {len(pick)} · {esc(meta.get('label'))}"
            f"{' · review' if kinds.get(r['paper']) == 'review' else ''}</span>"
            f"<a class=mut href=\"{esc(meta.get('pdf'))}\">PDF</a></div>"
            f"<div class=lab>Claim</div><p class=claim>{esc(r['claim'])}</p>"
            f"<div class=lab>Evidence <span class=mut>(the paper's own words; grey is context)</span></div>{ev}"
            f"<div class=qq><span>Does the highlighted evidence, read in its context, say the claim?</span><div class=ctl data-kind=\"says\" data-id=\"{rid}\">"
            f"<button type=button data-v=\"yes\">Yes</button><button type=button data-v=\"over\">Says less</button>"
            f"<button type=button data-v=\"no\">No / reversed</button></div></div>"
            f"<div class=qq><span>Is it this paper's own?</span><div class=ctl data-kind=\"own\" data-id=\"{rid}\">"
            f"<button type=button data-v=\"yes\">Yes</button><button type=button data-v=\"no\">No, it is cited</button>"
            f"<button type=button data-v=\"unsure\">Not sure</button></div></div></div>")
    ndir = sum(bool(DIRECTION.search(r["claim"])) for r in pick)

    groups = defaultdict(list)
    for ck in metas:
        for t in placed.get(ck) or [None]:
            groups[t].append(ck)
    blocks = []
    for t in list(range(len(names))) + [None]:
        ks = groups.get(t, [])
        if not ks:
            continue
        with_c = sorted((k for k in ks if by_paper[k]), key=lambda k: (-len(by_paper[k]), metas[k].get("label") or k))
        none = sorted((k for k in ks if not by_paper[k]), key=lambda k: metas[k].get("label") or k)
        lis = "".join(
            f"<li><details><summary>{esc(metas[k].get('title') or k)} <span class=n>{len(by_paper[k])}</span>"
            f"<span class=mut> · {MT.paper_link(metas[k], k)}</span></summary><ul class=claims>"
            + "".join(f"<li>{esc(r['claim'])}</li>" for r in by_paper[k]) + "</ul></details></li>"
            for k in with_c)
        nn = (f"<p class='small mut'>Also here, nothing confirmed ({len(none)}): "
              + "; ".join(esc(metas[k].get("label") or k) for k in none) + "</p>") if none else ""
        tag = "M" if methods else "T"
        title = f"{tag}{t + 1}. {esc(names[t])}" if t is not None else "Not placed under any topic"
        sub = (f"{len(ks)} papers, {sum(len(by_paper[k]) for k in ks)} confirmed claims" if t is not None
               else f"{len(ks)} papers with nothing to place them by")
        tid = f"{tag}{t + 1}" if t is not None else "none"
        blocks.append(f"<div class=q><h3>{title}</h3><p class='small mut'>{sub}</p><ul class=ideas>{lis}</ul>{nn}"
                      f"<label>What well-trod idea is missing here? <span class=mut>(each line goes to gather as a "
                      f"search)</span><textarea data-missing=\"{tid}\" rows=2></textarea></label></div>")

    gate = {"date": date, "seed": seed, "sample": [r["id"] for r in pick], "page": page_name(short, date, infix),
            "answers": answers_name(short, date, initials, infix), "short": short, "infix": infix,
            "topics": len(names), "confirmed": len(conf), "claims": len(V)}
    run.dump("gate", gate)
    meta_js = json.dumps({"project": short, "built_from": f"rabbithole cards gate ({date})", "seed": seed,
                          "sample": gate["sample"], "file": gate["answers"]})
    page = _PAGE.format(
        short=esc(short), date=time.strftime("%Y-%m-%d"), papers=len(metas), confirmed=len(conf),
        claims=len(V), with_c=sum(1 for k in metas if by_paper[k]), mapdoc=html.escape(map_html, quote=True),
        slips=_slips_block(close), cited=cited, n=len(pick), seed=seed, ndir=ndir, per_paper=PER_PAPER,
        wrong=WRONG_FOR_NO_CONFIDENCE, question=esc(question), ntopics=len(names),
        cards="".join(cards), blocks="".join(blocks), answers=esc(gate["answers"]),
        reaches="the ramus design session" if methods else "raconteur",
        coverage=(_COVERAGE_HEAD + MT.summary(tables)) if methods else "",
        tables=(_TABLES_HEAD + MT.block(tables, V, metas, with_summary=False)) if methods else "",
        style=_STYLE, script=_SCRIPT.replace("__META__", meta_js).replace("__KEY__", f"gate-{short}-{date}-{seed}"))
    fp = out / gate["page"]
    fp.write_text(page, encoding="utf-8")
    if methods:
        G._say(f"cards gate: tables for {len(tables['families'])} families, "
               f"{sum(MT.thin(f) for f in tables['families'])} thin")
    G._say(f"cards gate: {fp.name} — {len(pick)} in the sample ({ndir} with a direction, seed {seed}), "
           f"{len(blocks)} topic blocks; map inside the page")
    return fp


# ── reading the answers, and the release ────────────────────────────────────────

def read_answers(fp: Path, gate: dict) -> dict:
    """What the person decided: their outcome, the sample claims they judged wrong, the
    missing ideas per topic, and anything left unanswered."""
    blob = json.loads(Path(fp).read_text(encoding="utf-8"))
    a = blob.get("answers") or {}
    sample = blob.get("sample") or gate.get("sample") or []
    unjudged = [i for i in sample if not a.get(f"says|{i}") or not a.get(f"own|{i}")]
    wrong = [i for i in sample if i not in unjudged
             and (a.get(f"says|{i}") != "yes" or a.get(f"own|{i}") == "no")]
    missing = {}
    for k, v in a.items():
        if k.startswith("missing|") and str(v or "").strip():
            lines = [x.strip(" -•\t") for x in str(v).splitlines() if x.strip(" -•\t")]
            if lines:
                missing[k.split("|", 1)[1]] = lines
    outcome = blob.get("gate") or a.get("gate")
    return {"outcome": outcome if outcome in OUTCOMES else None, "sample": sample, "wrong": wrong,
            "unjudged": unjudged, "missing": missing, "seed": blob.get("seed") or gate.get("seed")}


def record_judged(project_dir, answers_fp: Path, cfg=None) -> int:
    """Pin what the person judged: each sample claim's answers, with its text, into
    work/claims/judged.json. `haarpi next` calls this when it reads the answers. A later gate
    never shows a judged claim again, and a claim judged wrong stays out of every release. A
    judgment holds only while the claim's text is the same (a re-extraction can reuse an id)."""
    run = G.Run(project_dir, cfg)
    blob = json.loads(Path(answers_fp).read_text(encoding="utf-8"))
    ans = read_answers(answers_fp, run.load("gate"))
    a = blob.get("answers") or {}
    V = verdicts(run)
    store = run.load("judged")
    n = 0
    for cid in ans["sample"]:
        if cid in ans["unjudged"] or cid not in V:
            continue
        store[cid] = {"claim": V[cid]["claim"], "says": a.get(f"says|{cid}"), "own": a.get(f"own|{cid}"),
                      "wrong": cid in ans["wrong"], "answers": Path(answers_fp).name,
                      "date": time.strftime("%Y-%m-%d")}
        n += 1
    run.dump("judged", store)
    return n


def judged_ids(run: G.Run, V: dict, wrong_only: bool = False) -> set[str]:
    """Claims judged at an earlier gate whose text is unchanged."""
    return {cid for cid, j in run.load("judged").items()
            if cid in V and V[cid]["claim"] == j.get("claim") and (j.get("wrong") or not wrong_only)}


def release(project_dir, answers_fp: Path, dst: Path, cfg=None) -> dict:
    """Write the claims release (packages/haarpi/DESIGN_claims_release.md) from a passed gate:
    every confirmed claim but those the person judged wrong. Refuses while a kind holds."""
    run = G.Run(project_dir, cfg)
    close, gate = run.load("close"), run.load("gate")
    if close.get("holds"):
        raise SystemExit(f"cards release: held by {'; '.join(close['holds'])}")
    ans = read_answers(answers_fp, gate)
    if ans["outcome"] != "pass":
        raise SystemExit(f"cards release: the gate says {ans['outcome'] or 'nothing'}, not pass")
    pc = _project(run)
    T, scores = claim_scores(run)
    topics = [{"name": t.name, "serves": list(t.serves or []), **({"covers": t.covers} if t.covers else {})}
              for t in T]
    metas = {cd.citekey: cd.meta() or {} for cd in run.cards()}
    origin = {c["id"]: c.get("origin") or c["id"] for cd in run.cards() for c in cd.claims()}
    wrong = set(ans["wrong"]) | judged_ids(run, verdicts(run), wrong_only=True)
    claims = []
    for cid, r in sorted(verdicts(run).items()):
        if not r["confirmed"] or cid in wrong:
            continue
        ck = r["paper"]
        claims.append({"id": cid, "citekey": ck, "claim": r["claim"], "role": r.get("role"),
                       "passages": [{"page": p["page"], "pages": p.get("pages") or [p["page"], p["page"]],
                                     "text": p["text"]} for p in r.get("passages") or []],
                       "scores": scores.get(cid) or [0] * len(topics), "origin": origin.get(cid, cid)})
    sources = {ck: {"label": metas[ck].get("label"), "title": metas[ck].get("title"), "pdf": metas[ck].get("pdf")}
               for ck in sorted({c["citekey"] for c in claims})}
    blob = {"format": RELEASE_FORMAT, "project": gate.get("short") or pc.project_name,
            "released": time.strftime("%Y-%m-%d"),
            "gate": {"file": Path(answers_fp).name, "outcome": "pass", "sample": len(ans["sample"]),
                     "wrong": len(wrong), "canaries": close.get("canaries"),
                     "end_to_end": close.get("end_to_end")},
            "questions": list(pc.questions or []), "topics": topics, "sources": sources,
            "claims": claims, "credited": []}
    from . import methods_table as MT
    families = 0
    if MT.is_methods(run.project):
        families = _methods_release(run, blob, metas)
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    Path(dst).write_text(json.dumps(blob, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"claims": len(claims), "sources": len(sources), "left_out": len(wrong), "path": str(dst),
            "families": families}


_YEAR = re.compile(r"\b(1[89]\d\d|20\d\d)\b")


def _methods_release(run: G.Run, blob: dict, metas: dict) -> int:
    """What a methods review's release adds, for `ramus design` (the user, 2026-11-23: the
    session needs all the information the person verifies at the gate, plus the rest of the
    claims). Every confirmed claim is already in `claims`; this adds what the gate page shows:

      on each claim   its family, option and facet (roles), the table cells that cite it, and
                      the person's answers when it was in a gate's sample
      tables          each family's table as the page shows it, with its coverage counts, its
                      thin flag, what stays open whatever is chosen, and the claims it did not place
      canaries        each kind and check in the page's own words, with its count and interval
      sources         authors, year, whether the paper is a review
    """
    from . import methods_table as MT
    tables = run.load("table").get("families") or []
    roles = (run.load("roles").get("claims") or {})
    facet = {role: head for _, role, head in MT.COLS}
    judged = run.load("judged")
    cells: dict[str, list[dict]] = {}
    for f in tables:
        for o in f.get("options") or []:
            for col, _, head in MT.COLS:
                for cid in MT._ids(o, col):
                    cells.setdefault(cid, []).append({"family": f["label"], "option": o["option"], "column": head})
    for c in blob["claims"]:
        cid = c["id"]
        c["roles"] = [{"family": MT.label(r["family"]) if isinstance(r.get("family"), int) else r.get("family"),
                       "option": r.get("option") or "", "facet": facet.get(r.get("role"), r.get("role")),
                       **({"condition": r["condition"]} if r.get("condition") else {})}
                      for r in roles.get(cid) or []]
        c["in_table"] = cells.get(cid, [])
        j = judged.get(cid)
        if j and j.get("claim") == c["claim"]:
            c["judged"] = {"says": j.get("says"), "own": j.get("own"), "date": j.get("date")}
    blob["tables"] = [dict(f, coverage={head: MT.filled(f)[col] for col, _, head in MT.COLS},
                           thin=MT.thin(f)) for f in tables]
    blob["canaries"] = [{**s, "what": PLANTED.get(kind, kind), "check": CHECKS.get(chk, chk),
                         "kind": kind, "step": chk}
                        for chk, per in (blob["gate"].get("canaries") or {}).items() for kind, s in per.items()]
    kinds = run.kinds()
    for ck, src in blob["sources"].items():
        meta = metas.get(ck) or {}
        y = _YEAR.search(meta.get("label") or "")
        src.update({"authors": meta.get("authors") or [], "year": int(y.group(1)) if y else None,
                    "review": kinds.get(ck) == "review", "zotero": meta.get("zotero") or ""})
    return len(tables)


_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{short} gate</title>
{style}</head><body>
<h1>Gate: {short}</h1>
<p class=mut>Built {date}: {papers} papers, {confirmed} of {claims} claims confirmed, on {with_c} papers ·
about 45 minutes · what you decide here is pinned: later runs never undo it</p>
<div class=box>Nothing from this project reaches {reaches} until it passes this gate. The machine checks catch
invented claims and wrong settings well. This gate does two things they can't: it finds <b>what is missing</b>, and it
<b>measures</b> how often a confirmed claim is still wrong.</div>
<div class=budget><div><b>The map</b><br>~5 min</div><div><b>1 · Sample of {n}</b><br>~25 min</div>
<div><b>2 · Missing ideas</b><br>~15 min</div></div>

<h2>The map</h2>
<p class=small>Each slice is a topic, each dot a paper; papers with more confirmed claims sit nearer the centre.
Hover for a paper's first confirmed claim, click for all of them.</p>
<iframe srcdoc="{mapdoc}" title="Claims map"></iframe>

{coverage}
<h2>What slipped past the machine checks</h2>
<p class=small>Each run plants bad claims among the real ones, made from this project's own claims, and counts how
many get past both verifiers. The rows below are each kind of bad claim and the check meant to stop it.</p>
{slips}
<p class="small mut">Not here, because it needs no decision: {cited} claims passed every check but were the paper
reporting someone else's work. They are left out of the release. If an original matters, say so under what is missing.</p>

<h2>1 · A sample of {n} confirmed claims <span class=mut>(~25 min)</span></h2>
<p class=small>Drawn at random (seed {seed}), weighted twice toward claims with a direction (increase, lower, …), which the
planted tests show the models catch least well ({ndir} of these {n} have one), and at most {per_paper} per paper. Two
questions each. With 0 or 1 wrong the page suggests a pass (a wrong claim is left out); with {wrong} or more it suggests
<b>no confidence</b>: nothing is released, the run goes back to Cale and Claude to find what let them through, and the next
gate draws a fresh sample. Each passage is the one both verifiers judged; the grey text around it is context
they did not see, shown so a claim that leans on set-up just before it can be judged against the paper.</p>
{cards}

<h2>2 · What is missing? <span class=mut>(~15 min)</span></h2>
<p class=small>The project's question, <i>{question}</i>, is served by its {ntopics} topics. Under each topic are the
papers that serve it, with how many confirmed claims each has. Open one to see its claims. You don't need to judge
these: only say what a reader of this field would expect and not find. Anything written here is searched for and read
before the release: a pass with missing ideas releases after they are in.</p>
{blocks}

{tables}
<footer><div class=in>
<span id=read></span>
<label style="display:inline"><input type=radio name=gate value=pass> Pass</label>
<label style="display:inline"><input type=radio name=gate value=no_confidence> No confidence</label>
<label style="display:inline"><input type=radio name=gate value=hold> Hold</label>
<button type=button id=save>Save</button>
</div><div class="in small mut">Save writes <code>{answers}</code>. Put it in this folder, then mark the gate task done.</div></footer>
{script}
</body></html>
"""

_STYLE = """<style>
:root{--bg:#fbfaf7;--fg:#1e1e1e;--mut:#6a6a6a;--rule:#ddd;--acc:#3b5bdb;--card:#fff;--warn:#b35c00;--ok:#2b8a3e;--bad:#c92a2a}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#161616;--fg:#e8e8e8;--mut:#9a9a9a;--rule:#333;--acc:#8ea2ff;--card:#1f1f1f;--warn:#f0a050;--ok:#69db7c;--bad:#ff8787}}
:root[data-theme="dark"]{--bg:#161616;--fg:#e8e8e8;--mut:#9a9a9a;--rule:#333;--acc:#8ea2ff;--card:#1f1f1f;--warn:#f0a050;--ok:#69db7c;--bad:#ff8787}
*{box-sizing:border-box}body{background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif;max-width:900px;margin:0 auto;padding:20px 16px 130px}
h1{font-size:1.5em;margin:.2em 0}h2{font-size:1.15em;margin:1.8em 0 .3em;border-bottom:1px solid var(--rule);padding-bottom:.2em}
h3{font-size:1em;margin:.2em 0 .4em}.mut{color:var(--mut)}.small{font-size:.9em}b.bad{color:var(--bad)}
.box{background:var(--card);border:1px solid var(--rule);border-radius:6px;padding:10px 14px;margin:.8em 0}
.budget{display:flex;gap:6px;margin:.6em 0}.budget div{flex:1;background:var(--card);border:1px solid var(--rule);border-radius:4px;padding:6px 8px;font-size:.88em}
iframe{width:100%;height:720px;border:1px solid var(--rule);border-radius:6px;background:#fff}
.q{background:var(--card);border:1px solid var(--rule);border-radius:6px;padding:10px 14px;margin:.8em 0}
ul.ideas{list-style:none;padding:0;margin:0 0 .6em}ul.ideas>li{padding:3px 0;border-bottom:1px solid var(--rule)}
summary{cursor:pointer}.n{display:inline-block;min-width:1.6em;text-align:center;font-size:.8em;border:1px solid var(--rule);border-radius:9px;margin-left:4px}
ul.claims{font-size:.88em;margin:.3em 0 .3em 1em}
label{display:block;font-size:.9em}textarea{width:100%;background:var(--bg);color:var(--fg);border:1px solid var(--rule);border-radius:4px;padding:6px;font:inherit;font-size:.92em;margin-top:3px}
table{border-collapse:collapse;width:100%}td{border-bottom:1px solid var(--rule);padding:5px 6px;vertical-align:top}
.ctl{display:inline-flex;flex-wrap:wrap;gap:4px}
button{background:var(--card);color:var(--fg);border:1px solid var(--rule);border-radius:4px;padding:3px 9px;font:inherit;font-size:.85em;cursor:pointer}
button.on{border-color:var(--acc);background:var(--acc);color:var(--bg)}
.card{background:var(--card);border:1px solid var(--rule);border-radius:6px;padding:10px 14px;margin:.8em 0}
.lab{font-size:.75em;text-transform:uppercase;letter-spacing:.05em;color:var(--mut);margin-top:.5em}
.head{display:flex;justify-content:space-between;font-size:.85em}.claim{margin:.3em 0 .4em;font-weight:500}
blockquote{margin:.3em 0;padding:3px 10px;border-left:3px solid var(--acc);font-size:.92em}.pg{color:var(--mut);font-size:.85em;margin-right:4px}.ctx{color:var(--mut)}.ev{font-weight:500}
.qq{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:6px;font-size:.92em}.qq>span{min-width:12em}
footer{position:fixed;left:0;right:0;bottom:0;background:var(--card);border-top:1px solid var(--rule);padding:10px 16px}
footer .in{max-width:900px;margin:0 auto;display:flex;flex-wrap:wrap;gap:12px;align-items:center}
.tw{overflow-x:auto}table.dt td,table.dt th{border:1px solid var(--rule);padding:5px 7px;font-size:.88em;text-align:left;vertical-align:top;font-weight:normal}
table.dt th{font-weight:600}table.dt tr>th:first-child{width:14%}td.empty{color:var(--mut);text-align:center}
table.sum td{text-align:center}table.sum td:first-child{text-align:left}
details.chip{display:inline;font-size:.85em}details.chip>summary{display:inline-block;cursor:pointer;margin:2px 3px 0 0;padding:0 6px;border:1px solid var(--rule);border-radius:9px;color:var(--mut);list-style:none}
details.chip>summary::before{content:"\\25B8\\00A0"}details.chip[open]>summary::before{content:"\\25BE\\00A0"}
a.pl{color:inherit;text-decoration:underline dotted}a.pl:hover{color:var(--acc)}
details.chip>summary::-webkit-details-marker{display:none}details.chip[open]{display:block;margin:4px 0;padding:4px 6px;border-left:2px solid var(--rule)}
#read{flex:1 1 280px;font-size:.9em}#read b.ok{color:var(--ok)}#read b.bad{color:var(--bad)}#read b.warn{color:var(--warn)}
</style>"""

_SCRIPT = """<script>
const META = __META__;
const KEY = "__KEY__";
let st = {};
try { st = JSON.parse(localStorage.getItem(KEY) || "{}"); } catch (e) { st = {}; }
const keep = () => { try { localStorage.setItem(KEY, JSON.stringify(st)); } catch (e) {} read(); };
document.querySelectorAll(".ctl").forEach(ctl => {
  const key = ctl.dataset.kind + "|" + ctl.dataset.id;
  ctl.querySelectorAll("button").forEach(b => {
    b.classList.toggle("on", st[key] === b.dataset.v);
    b.onclick = () => {
      st[key] = st[key] === b.dataset.v ? undefined : b.dataset.v;
      ctl.querySelectorAll("button").forEach(x => x.classList.toggle("on", st[key] === x.dataset.v));
      keep();
    };
  });
});
document.querySelectorAll("textarea[data-missing]").forEach(t => {
  const key = "missing|" + t.dataset.missing;
  t.value = st[key] || "";
  t.oninput = () => { st[key] = t.value; keep(); };
});
document.querySelectorAll("input[name=gate]").forEach(r => {
  r.checked = st.gate === r.value; r.onchange = () => { st.gate = r.value; keep(); };
});
function read() {
  const ids = META.sample, n = ids.length;
  const done = ids.filter(i => st["says|" + i] && st["own|" + i]);
  const bad = done.filter(i => st["says|" + i] !== "yes" || st["own|" + i] === "no");
  const el = document.getElementById("read");
  if (!done.length) { el.textContent = `Sample: 0 of ${n} judged`; return; }
  el.innerHTML = bad.length >= 2
    ? `Sample: ${done.length} of ${n} judged · <b class=bad>${bad.length} wrong: no confidence suggested</b>`
    : bad.length === 1
    ? `Sample: ${done.length} of ${n} judged · <b class=warn>1 wrong: pass suggested, without it</b>`
    : `Sample: ${done.length} of ${n} judged · <b class=ok>none wrong</b> · error rate below about 1 in ${Math.max(1, Math.floor(done.length / 3))}`;
}
read();
document.getElementById("save").onclick = () => {
  const out = {project: META.project, saved: new Date().toISOString(), built_from: META.built_from,
               seed: META.seed, sample: META.sample, gate: st.gate || null, answers: st};
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(out, null, 1)], {type: "application/json"}));
  a.download = META.file; a.click();
};
</script>"""


_COVERAGE_HEAD = """<h2>Coverage: what the corpus offers for each family</h2>
<p class=small>Counts only; each family links to its table at the bottom of the page.</p>
"""

_TABLES_HEAD = """<h2>The tables: what the corpus offers for each family</h2>
<p class=small>One table per methods family, built only from confirmed claims: each cell is a short sentence over the
claims that carry it (open one for its passages and the PDF). <b>An empty cell is coverage the corpus does not
have</b>; say so under the family in 2 above if a reader of the field would expect it. No path is recommended here:
the choice is made in the ramus design session. A family marked thin is one that session should not lean on.</p>
"""

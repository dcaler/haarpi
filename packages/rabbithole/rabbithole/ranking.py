"""Relevance ranking for candidate sources.

Methods:
  * embedding  — cosine similarity of (title+abstract) against the topic/focus,
                 using the local mxbai embedder. Default.
  * citations  — fall back to citation count (useful when abstracts are sparse).
  * llm        — embedding pre-sort, then LLM re-rank of the top N.
"""

from __future__ import annotations

import datetime
import math
import re

from . import runlog
from .brain import Brain
from .filters import is_arxiv, is_review, is_systematic_review
from .models import Candidate


# Field-agnostic anchors for top-tier outlets. Prestige is a thumb on the scale,
# not an override — it nudges well-placed work up, it does not rescue off-topic work.
_TOP_VENUES_EXACT = {
    "nature", "science", "cell", "pnas", "lancet", "the lancet",
    "science advances", "nature communications", "scientific reports",
    "psychological review", "cognition", "neuroimage", "neuron",
    "american economic review", "econometrica",
}
_TOP_VENUE_SUBSTR = (
    "physical review",                      # PRE / PRL / PRX
    "proceedings of the national academy",  # PNAS, long form
    "american economic review",
    "quarterly journal of economics",
    "journal of political economy",
    "research policy",
    "new england journal of medicine",
    "nature ",                              # Nature Human Behaviour, Nature Physics, ...
    "trends in cognitive",
)


def _norm_venue(v: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (v or "").lower()).strip()


def _venue_prestige(c: Candidate) -> float:
    """1.0 for a recognised top-tier outlet, else 0.0."""
    v = _norm_venue(c.venue)
    if not v:
        return 0.0
    if v in _TOP_VENUES_EXACT:
        return 1.0
    return 1.0 if any(s in v for s in _TOP_VENUE_SUBSTR) else 0.0


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _doc_text(c: Candidate) -> str:
    kw = "; ".join(c.keywords) if c.keywords else ""
    return ". ".join(p for p in (c.title, c.abstract, kw) if p).strip()


def _quality_weight(c: Candidate) -> float:
    """Source-type quality multiplier: peer-reviewed journals rank highest."""
    if is_arxiv(c):
        return 0.65
    # Review articles are journal-published; OpenAlex types them "review", which must
    # not drop them below an ordinary article (they used to fall through to 0.85).
    if c.item_type in ("journal-article", "review", "review-article") and c.venue:
        return 1.0
    if c.doi:   # conference paper, book chapter, etc. — has DOI but not a journal
        return 0.85
    return 0.80


def _review_bonus(c: Candidate) -> float:
    """Float review articles toward the top of the cut — a synthesis of the field is
    a high-value entry point, and a systematic review / meta-analysis most of all
    (it is also the best snowball seed). Strongest early, harmless later: relevance
    still dominates, this only breaks ties among comparably-relevant papers."""
    if is_systematic_review(c):
        return 1.0
    if is_review(c):
        return 0.6
    return 0.0


def _cites_per_year(c: Candidate) -> float:
    """Citation velocity: citations per year since publication. Levels the field
    between a recent high-impact paper and an old one that simply had more years to
    accrue cites (48 cites in 2 yrs ≈ 24/yr beats 155 cites over 11 yrs ≈ 14/yr)."""
    if not c.cited_by_count:
        return 0.0
    this_year = datetime.date.today().year
    age = max(1, this_year - (c.year or this_year) + 1)
    return c.cited_by_count / age


def _cite_score(c: Candidate, max_cpy: float) -> float:
    """Log-normalised citation *velocity*, 0-1. Rewards recent high-impact work that
    a raw citation total would bury under older papers."""
    if max_cpy <= 0:
        return 0.0
    return math.log1p(_cites_per_year(c)) / math.log1p(max_cpy)


def rank(candidates: list[Candidate], topic: str, focus: str,
         brain: Brain, method: str = "embedding", rerank_top_n: int = 0,
         target: int = 15, domain_anchor: str = "", exclude_topics: str = "",
         gather_topics: list[str] | None = None, methods: bool = False) -> list[Candidate]:
    """Order candidates by relevance to the review — and to each reviewer ask separately.

    ``gather_topics`` are this cycle's asks. They are scored as their OWN queries rather than
    folded into the standing focus, because a paper squarely about one of them is usually
    unrelated to the rest of the review and would otherwise be buried by it. That is not
    hypothetical: elephantRoom's cycle-7 gather found 243 papers for a consumption-smoothing
    ask and 274 for a reshoring ask, scored every one of them against a focus about carbon
    taxes and border adjustments, ranked them below the LLM re-rank head, and curated 1 and 0.
    The searches worked; the ranking could not see what they were for.
    """
    if not candidates:
        return candidates

    if method == "citations":
        for c in candidates:
            c.relevance = float(c.cited_by_count)
        return sorted(candidates, key=lambda c: c.relevance, reverse=True)

    # 1) embedding pre-sort: title + abstract + keywords vs the topic/focus AND each ask.
    # Best-of, not an average: a paper answers the review's standing question or a reviewer's
    # specific one, and being irrelevant to the other is not evidence against it.
    query = f"{topic}. {focus}".strip()
    asks = [t for t in (gather_topics or []) if t and t.strip()]
    print(f"  {runlog.stamp()}Embedding {len(candidates)} candidates "
          f"for relevance pre-sort" + (f" ({len(asks)} reviewer ask(s) scored separately)"
                                       if asks else "") + "...", flush=True)
    try:
        q_embs = brain.embed_batch([query] + asks)
        doc_embs = brain.embed_batch([_doc_text(c) for c in candidates])
        per_query = [[_cosine(q, e) for e in doc_embs] for q in q_embs]
        cosines = [max(col) for col in zip(*per_query)]
        for c, *scores in zip(candidates, *per_query):
            # Which query this paper answers best — used to guarantee each ask a share of the
            # LLM re-rank head, and reported in the yield line.
            c.best_query = ([query] + asks)[scores.index(max(scores))]
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] embedding rank failed ({e}); falling back to citations")
        for c in candidates:
            c.relevance = float(c.cited_by_count)
        return sorted(candidates, key=lambda c: c.relevance, reverse=True)

    max_cpy = max((_cites_per_year(c) for c in candidates), default=0.0)
    for c, cos in zip(candidates, cosines):
        # semantic relevance × source quality, plus signals that surface high-value
        # work: a citation-velocity term (cites/year, so recent impact isn't buried
        # under older totals), a top-tier-venue bonus, and a review bonus. Quality
        # weight keeps arXiv from crowding out peer-reviewed work; these float the
        # high-impact, elite-venue, and synthesis papers toward the top of the pre-sort.
        c.relevance = (cos * _quality_weight(c)
                       + 0.15 * _cite_score(c, max_cpy)
                       + 0.10 * _venue_prestige(c)
                       + 0.12 * _review_bonus(c))
        c.presort = c.relevance

    ranked = sorted(candidates, key=lambda c: c.relevance, reverse=True)

    # 2) expert LLM re-rank of the top N — the relevance/domain gate (default).
    if method == "llm":
        n = min(rerank_top_n or _default_head(target, asks, methods), len(ranked))
        if n > 0:
            ranked = _head_with_ask_share(ranked, asks, n, even=methods)
            print(f"  {runlog.stamp()}Expert LLM re-rank of top {n}...")
            ranked = _llm_rerank(ranked, topic, focus, brain, n,
                                 domain_anchor, exclude_topics, max_cpy, methods=methods)
    return ranked


# A methods review's families ARE the review, and each needs its own handful of precedents.
# The default head of 2 x target (180 for DigiPros) left about 30 judged papers per family
# out of 700-1,300 found, so a classic the embedding placed 40th in its family never reached
# the judge (2026-11-16: M4 2/19, M5 1/26, M6 0/15 against the bench key). Judging is cheap
# (180 took under 90 s), so a methods head gives every family this many.
METHODS_JUDGED_PER_FAMILY = 80


def _default_head(target: int, asks: list[str], methods: bool) -> int:
    n = max(target * 2, 25)
    if methods and asks:
        n = max(n, METHODS_JUDGED_PER_FAMILY * len(asks))
    return n


def _head_with_ask_share(ranked: list[Candidate], asks: list[str], n: int,
                         even: bool = False) -> list[Candidate]:
    """Reorder so every reviewer ask reaches the LLM re-rank head, not only the loudest.

    Scoring each ask separately gets its papers a fair SCORE; it does not get them a fair
    SLOT. Asks are not equally well served by the literature, and one with hundreds of strong
    matches would otherwise fill a 90-slot head on its own while a thinner ask — the kind most
    likely to be a real gap, and the reason the cycle exists — never reaches the judge that
    decides what is curated. Each ask is guaranteed a floor; overall rank fills the rest.

    ``even`` (a methods review) splits the head evenly between the families: there is no
    standing focus competing for it, and a family is not less needed for being thinly matched.
    """
    if not asks or n >= len(ranked):
        return ranked
    floor = max(1, n // len(asks)) if even else max(1, n // (len(asks) + 1) // 2)
    head: list[Candidate] = []
    seen: set[int] = set()
    for ask in asks:
        for c in ranked:
            if len(head) >= n:
                break
            if id(c) not in seen and getattr(c, "best_query", None) == ask:
                head.append(c)
                seen.add(id(c))
                if sum(1 for h in head if getattr(h, "best_query", None) == ask) >= floor:
                    break
    for c in ranked:                      # the rest of the head by overall rank
        if len(head) >= n:
            break
        if id(c) not in seen:
            head.append(c)
            seen.add(id(c))
    return head + [c for c in ranked if id(c) not in seen]


def _methods_judge(procedures: str) -> str:
    """The re-rank question for a methods search: does this source show HOW a procedure was
    done? Not what it is about. A paper on the project's own subject that never says how it
    computed anything scores nothing; a paper on anything at all that specifies the procedure
    is exactly what is wanted."""
    return ("You are curating a METHODS reading list. The interest is in a PROCEDURE, and "
            "very nearly nothing else: the list exists so that a choice can cite precedent of "
            "the form 'X did this procedure in this way', and so that the choice can say why the "
            "alternatives were NOT preferred. Criticism weighs as much as the procedure itself. "
            "Score 0-10 for how much this source shows how one of the procedures below, or an "
            "alternative to it, is carried out or where it fails: 10 = it defines, derives, "
            "compares or criticises the procedure or its alternatives (a head-to-head "
            "comparison, a simulation study, a demonstration of bias or failure, a correction "
            "or extension); 8-9 = it carries the procedure out and states the specification and "
            "why (costs, block length, number of clusters, interval type, replicate count), so "
            "it can be cited as precedent; 6-7 = it uses the procedure with enough detail to "
            "show how; 3-5 = it uses the procedure but never says how; 0-2 = it does not "
            "involve the procedure. What the source's own study is ABOUT is irrelevant: judge "
            "only the procedure. A source that discusses a subject, however close to the "
            "research project, without showing how a procedure was done scores 0-2. Beware "
            "homographs: the same word used for a different procedure is not a match."
            f"\nProcedures: {procedures or '(see the topic)'}"
            "\nRespond with ONLY the number.")


def _llm_rerank(ranked: list[Candidate], topic: str, focus: str,
                brain: Brain, top_n: int, domain_anchor: str = "",
                exclude_topics: str = "", max_cpy: float = 0.0,
                methods: bool = False) -> list[Candidate]:
    head = ranked[:top_n]
    anchor = (f"\nComponent fields and key concepts whose ideas may TRANSFER to this work "
              f"(a paper counts only if its use of them genuinely carries over, not merely "
              f"shares the words): {domain_anchor}") if domain_anchor else ""
    excl = (f"\nScore LOW papers that are really about: {exclude_topics}") if exclude_topics else ""
    sys = ("You are an expert academic reviewer curating a literature review reading list. "
           "Score 0-10 for how much this paper's CONTRIBUTION — a finding, method, or "
           "concept — TRANSFERS to the research question, i.e. could actually inform this "
           "work: 10 = essential, directly addresses the research question; 8-9 = a core "
           "method or concept that transfers directly; 6-7 = a genuine idea or technique that "
           "carries over, even from another discipline; 4-5 = only a loose thematic link; "
           "0-3 = no transfer. Cross-disciplinary work is VALUABLE when its ideas carry over — "
           "judge the transfer, not the field. But beware the homograph trap: a paper can "
           "share a TERM with the research question while using it in a completely different "
           "SENSE (molecular 'docking' of ligands vs 'docking' of software agents; wet-lab "
           "'reproducibility' vs simulation 'reproducibility'). A shared word used in a "
           "different sense is NOT relevance — score such a paper 0-3, however much vocabulary "
           "it appears to share. A systematic review or meta-analysis OF the research question "
           "is an especially valuable entry point. Judge by intellectual transfer, not "
           "prestige or citation count."
           + anchor + excl +
           "\nRespond with ONLY the number.")
    if methods:
        sys = _methods_judge(domain_anchor)
    jobs = []
    for c in head:
        prompt = (f"Topic: {topic}\nFocus: {focus}\n\n"
                  f"Paper title: {c.title}\n"
                  f"Venue: {c.venue}\n"
                  f"Keywords: {'; '.join(c.keywords)}\n"
                  f"Abstract: {c.abstract[:1500]}\n\n"
                  f"Relevance score (0-10):")
        jobs.append((sys, prompt))
    # 2048 ctx is ample for a title + 1500-char abstract; keeps the KV cache small
    # enough that the worker model fits on a single 8 GB card (no cross-card split).
    scores = brain.worker_map(jobs, num_ctx=2048, desc="relevance scored")
    for c, s in zip(head, scores):
        try:
            topical = float(next(tok for tok in s.split() if tok.replace(".", "").isdigit()))
        except (StopIteration, ValueError):
            topical = 0.0  # unscored -> below the floor, so it drops out
        # .relevance holds the pure topical-fit score; the downstream floor is
        # applied to THIS, so prestige can never rescue off-topic work.
        c.relevance = topical
    if methods:
        # A methods list breaks the judge's ties on how closely the paper matches its family,
        # not on prestige. The judge gives most of its head the same score, so a prestige
        # tie-break hands the list to the most-cited papers that merely USE a procedure:
        # Higgins' heterogeneity index, Hozo's median-and-range formula and Wooldridge's
        # cluster-sample methods filled DigiPros' 2026-11-16 list over the bootstrap
        # comparisons it needed.
        head.sort(key=lambda c: (c.relevance, c.presort), reverse=True)
        return head + ranked[top_n:]
    # But order the survivors by a quality-augmented key, so that AMONG on-topic
    # papers the high-velocity, top-tier-venue, and review/synthesis ones surface to
    # the top of the list.
    head.sort(key=lambda c: c.relevance + 1.0 * _cite_score(c, max_cpy)
              + 1.5 * _venue_prestige(c) + 1.0 * _review_bonus(c), reverse=True)
    return head + ranked[top_n:]

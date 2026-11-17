"""gather — discover sources and emit a curated candidate list.

Machine half of the pipeline. gather searches the free APIs, ranks by topical
relevance (embeddings + an expert LLM re-rank), reconciles against your Zotero
library (auto-filing what you already have), and writes a short, high-quality
list of the literature still missing from the project's collection. After this
you (the human) download those PDFs and add them to the collection; then
`rabbitHole report` reads the collection and writes the review.

gather never downloads PDFs — it only produces the list (with DOIs and links).
Both gather and report are repeatable.
"""

from __future__ import annotations

import json
import re
import sys
import time

from . import config, corpus_ledger, filters, ranking, render, runlog, sources
from .brain import Brain
from .models import Candidate, _norm_title, norm_doi


_EXTRACT_SYS = """\
You turn a researcher's free-form description into structured fields for
FINDING EXISTING ACADEMIC LITERATURE. These fields drive database searches —
they must describe papers that already exist, not the researcher's novel contribution.

Respond with ONLY a JSON object, no other text:

{"topic": "...", "focus": "...", "domain_anchor": "...", "exclude_topics": "..."}

- topic: a search-friendly phrase covering the existing literature this work builds
  on (one line). If the researcher proposes a novel framing or contribution, describe
  the underlying research areas to survey — not the novel claim itself.
- focus: key subtopics, disciplines, methods, or component fields to emphasise
  (one line; "" if none). For novel interdisciplinary work, list the component
  literatures (e.g. "cognitive load theory, syllabus analysis, LLM benchmarking").
- domain_anchor: one line naming what an existing paper MUST be about to serve as
  useful background. Anchor on established fields and phenomena, not on the
  researcher's novel framing — if the framing is new, ask: what literatures does
  it draw from?
- exclude_topics: one line naming adjacent disciplines or approaches to keep OUT
  ("" if none come to mind).
Base it strictly on what the user wrote; do not invent scope."""

_TOPIC_CRITIQUE_SYS = """\
You audit a topic extraction for quality. Respond with ONLY a numbered list of
specific problems found, one per line. If no problems, respond with the single word "OK"."""

_TOPIC_CRITIQUE_PROMPT = """\
Research prompt:
{prompt}

Extracted fields:
{extracted}

Check:
1. topic — does it describe EXISTING academic literature (papers that already exist
   and can be found in databases)? Flag if it states the researcher's own novel
   claim, method, or contribution rather than the established field they are surveying.
2. topic — is it short and search-friendly (ideally ≤8 words, concrete terminology)?
   Flag if it is too long, too abstract, or contains vague phrases like "the role of"
   or "in the context of".
3. domain_anchor — is it specific enough to serve as a domain filter? Flag if it is
   empty, overly generic ("interdisciplinary research", "the academic literature"), or
   merely repeats the topic.
4. exclude_topics — are there obvious adjacent disciplines that would pollute search
   results but are not listed? Flag if left empty when the topic has clear neighbours
   (e.g. a policy topic that would attract health-behaviour papers, an economics topic
   that would attract management consulting pieces).

Output: numbered list of problems with quoted text. Skip checks with no issues.
If all fields are correct, respond "OK"."""

_TOPIC_REVISE_SYS = """\
You correct a topic extraction. Respond with ONLY the corrected JSON object, no other text:
{"topic": "...", "focus": "...", "domain_anchor": "...", "exclude_topics": "..."}"""

_TOPIC_REVISE_PROMPT = """\
Research prompt:
{prompt}

Current extraction:
{extracted}

Problems to fix:
{critique}

Fix every listed problem. Leave fields that are already correct unchanged.
Return the corrected JSON."""


def _critique_revise_topic(brain: Brain, prompt: str, data: dict) -> dict:
    """One critique→revise cycle on the extracted topic fields."""
    extracted_str = json.dumps(data, indent=2)
    print(f"  {runlog.stamp()}Critiquing topic extraction...", flush=True)
    try:
        critique = brain.coordinator(
            _TOPIC_CRITIQUE_PROMPT.format(prompt=prompt, extracted=extracted_str),
            _TOPIC_CRITIQUE_SYS, num_ctx=4096)
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] topic critique failed ({e}); keeping original.", file=sys.stderr)
        return data
    if critique.strip().upper().startswith("OK"):
        return data
    print(f"  {runlog.stamp()}Revising topic extraction...", flush=True)
    try:
        raw = brain.coordinator(
            _TOPIC_REVISE_PROMPT.format(
                prompt=prompt, extracted=extracted_str, critique=critique),
            _TOPIC_REVISE_SYS, num_ctx=4096)
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        revised = json.loads(m.group(0)) if m else {}
        if revised.get("topic"):
            return revised
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] topic revision failed ({e}); keeping original.", file=sys.stderr)
    return data


def _extract_topic(brain: Brain, prompt: str) -> tuple[str, str, str, str]:
    """Derive topic/focus/domain_anchor/exclude_topics from the raw research prompt."""
    try:
        raw = brain.coordinator(prompt, _EXTRACT_SYS, num_ctx=4096)
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        data = json.loads(m.group(0)) if m else {}
        topic = (data.get("topic") or "").strip()
        focus = (data.get("focus") or "").strip()
        anchor = (data.get("domain_anchor") or "").strip()
        exclude = (data.get("exclude_topics") or "").strip()
        if topic:
            data = _critique_revise_topic(brain, prompt, data)
            return ((data.get("topic") or topic).strip(),
                    (data.get("focus") or focus).strip(),
                    (data.get("domain_anchor") or anchor).strip(),
                    (data.get("exclude_topics") or exclude).strip())
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] topic extraction failed ({e}); using raw prompt as topic.",
              file=sys.stderr)
    return prompt.strip(), "", "", ""


def _make_gather_brain(cfg, gc) -> Brain:
    """Build the gather Brain, degrading to local Ollama if the requested backend
    is unavailable (e.g. 'claude' with no API key) rather than crashing the run."""
    try:
        return Brain(cfg.brain, gc)
    except RuntimeError as e:  # claude requested but not configured
        print(f"  [warn] {e}\n  Falling back to local Ollama for gather.", file=sys.stderr)
        return Brain(cfg.brain, gc, backend_override="ollama")


_QUERYGEN_SYS = """\
You generate search queries for academic databases (OpenAlex, Crossref, Semantic
Scholar). Given a research topic and focus, produce 8-10 SHORT keyword queries
(3-8 words each) that together cover the topic from several angles:
- the core concepts, stated plainly;
- key methods or study designs central to the topic;
- important synonyms / alternate terminology a different field might use;
- named seminal works, foundational authors, or specific programs/policies/datasets
  an expert would search for by name to reach high-value papers whose titles do not
  contain the obvious keywords;
- and ALWAYS 1-2 queries that specifically target underrepresented scholarly voices:
  name a relevant journal, venue, or publication context where Global South researchers,
  feminist/gender scholars, indigenous or decolonial thinkers, or other structurally
  marginalized voices in THIS specific field tend to publish. Use your knowledge of the
  discipline — pick venues that are genuinely associated with underrepresented scholarship
  in this domain, not generic diversity terms.
Stay strictly within the stated domain; do not drift into adjacent fields.
Respond with ONLY a JSON array of query strings, no other text."""

_QUERY_CRITIQUE_SYS = """\
You audit a list of academic database search queries for quality. Respond with ONLY
a numbered list of specific problems, one per line. If no problems, respond "OK"."""

_QUERY_CRITIQUE_PROMPT = """\
Topic: {topic}
Focus: {focus}
Must cover: {domain_anchor}
Keep out: {exclude_topics}

Search queries to audit:
{queries}

Check:
1. Distinctness — are any two queries near-paraphrases of each other (same idea,
   different words)? Flag the duplicates.
2. Seminal coverage — is there at least one query targeting a specific named author,
   named work, program, or dataset that experts in this field would recognise as
   foundational? Flag if absent.
3. Domain drift — does any query use language that would attract results from the
   excluded domains above? Flag the offending queries.
4. Underrepresented venue query — is there at least one query that names a specific
   journal, venue, or publication context where underrepresented scholars in THIS
   field publish? Flag if the query uses only generic diversity terms ("Global South",
   "feminist scholarship") instead of naming an actual outlet or community.
5. Query format — are any queries too long (>8 words) or phrased as full sentences
   rather than short keyword phrases? Flag them.

Output: numbered list of problems. Quote the offending query where helpful. Skip
checks with no issues. If all queries are correct, respond "OK"."""

_QUERY_REVISE_SYS = """\
You improve a list of academic database search queries. Return ONLY a JSON array of
query strings, no other text."""

_QUERY_REVISE_PROMPT = """\
Topic: {topic}
Focus: {focus}
Must cover: {domain_anchor}
Keep out: {exclude_topics}

Current queries:
{queries}

Problems to fix:
{critique}

Fix every listed problem:
- Replace near-duplicate queries with genuinely different angles
- Add a seminal-author or named-work query if missing
- Rewrite any query that drifts into excluded domains
- Replace generic diversity terms with the name of a specific journal or venue
- Shorten queries that are too long; convert sentences to keyword phrases
- Preserve queries that are already correct
- Return 8-10 queries total as a JSON array"""


def _critique_revise_queries(brain: Brain, cfg, queries: list[str],
                             methods: bool = False) -> list[str]:
    """One critique→revise cycle on the generated query list."""
    crit_prompt = _METHODS_QUERY_CRITIQUE_PROMPT if methods else _QUERY_CRITIQUE_PROMPT
    rev_prompt = _METHODS_QUERY_REVISE_PROMPT if methods else _QUERY_REVISE_PROMPT
    q_str = "\n".join(f"  {i + 1}. {q}" for i, q in enumerate(queries))
    print(f"  {runlog.stamp()}Critiquing search queries...", flush=True)
    try:
        critique = brain.coordinator(
            crit_prompt.format(
                topic=cfg.topic,
                focus=cfg.focus or "(none)",
                domain_anchor=cfg.domain_anchor or "(the topic above)",
                exclude_topics=cfg.exclude_topics or "(nothing specific)",
                queries=q_str),
            _QUERY_CRITIQUE_SYS, num_ctx=4096)
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] query critique failed ({e}); keeping original queries.",
              file=sys.stderr)
        return queries
    if critique.strip().upper().startswith("OK"):
        return queries
    print(f"  {runlog.stamp()}Revising search queries...", flush=True)
    try:
        raw = brain.coordinator(
            rev_prompt.format(
                topic=cfg.topic,
                focus=cfg.focus or "(none)",
                domain_anchor=cfg.domain_anchor or "(the topic above)",
                exclude_topics=cfg.exclude_topics or "(nothing specific)",
                queries=q_str,
                critique=critique),
            _QUERY_REVISE_SYS, num_ctx=4096)
        m = re.search(r"\[.*\]", raw, re.DOTALL)
        revised = json.loads(m.group(0)) if m else []
        revised = [str(q).strip() for q in revised if str(q).strip()]
        if revised:
            seen, out = set(), []
            for q in [cfg.topic.strip(), *revised]:
                k = q.lower()
                if q and k not in seen:
                    seen.add(k)
                    out.append(q)
            return out[:10]
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] query revision failed ({e}); keeping original queries.",
              file=sys.stderr)
    return queries


_TOPIC_QUERY_SYS = """\
You generate search queries for academic databases. You are given a research topic for
context and ONE specific sub-topic a reviewer has asked to be covered. Produce 3-4 SHORT
keyword queries (3-8 words each) aimed squarely at the SUB-TOPIC, using the terminology
the literature on that sub-topic actually uses — which is often not the wording of the
request. Do not broaden to the parent topic; these queries exist to reach papers the
general search misses. Respond with ONLY a JSON array of query strings, no other text."""


def _topic_queries(brain: Brain, cfg, topic: str, methods: bool = False) -> list[str]:
    """Dedicated queries for ONE reviewer ask, outside the general query budget.

    An ask parked in `focus` competes with the whole standing scope for the 8-10 slots
    `_generate_queries` returns, and loses — the request is a clause in a long line, and the
    coordinator spends its queries on the topic as a whole. These are guaranteed slots, phrased
    in the sub-topic's own vocabulary rather than the reviewer's, because a reviewer writes
    "households withdraw from their savings during high unemployment" where the literature
    says "consumption smoothing" and "precautionary saving".
    """
    if methods:
        prompt = (f"Procedure to cover: {topic}\n"
                  f"Keep out: {cfg.exclude_topics or '(nothing specific)'}\n\n"
                  f"Search queries (JSON array):")
    else:
        prompt = (f"Research topic (context only): {cfg.topic}\n"
                  f"Sub-topic to cover: {topic}\n"
                  f"Keep out: {cfg.exclude_topics or '(nothing specific)'}\n\n"
                  f"Search queries (JSON array):")
    sys_prompt = _METHODS_TOPIC_QUERY_SYS if methods else _TOPIC_QUERY_SYS
    out: list[str] = []
    # Two tries. DigiPros' 2026-11-17 methods gather got a reply with no JSON list for its M1
    # ask, fell back to searching the 200-character ask verbatim, found 6 papers where the run
    # before found 1,213, and said nothing about it.
    for attempt in (1, 2):
        try:
            raw = brain.coordinator(prompt, sys_prompt, num_ctx=4096)
            m = re.search(r"\[.*\]", raw, re.DOTALL)
            out = [str(q).strip() for q in (json.loads(m.group(0)) if m else [])
                   if str(q).strip()]
        except Exception as e:  # noqa: BLE001 — a failed expansion must not lose the general queries
            print(f"  [warn] query expansion for the ask {topic[:60]!r} failed "
                  f"(try {attempt}): {e}", file=sys.stderr)
            out = []
        if out:
            break
    # A methods ask lists the procedures in contention, and each needs its own query: four
    # slots left most of DigiPros' M4 list (block length, m-out-of-n, short sequences) unsearched.
    if out:
        return out[:10 if methods else 4]
    # Fail toward searching SOMETHING for this ask: an empty expansion silently drops the
    # reviewer's request, which is the failure this whole channel exists to close.
    fallback = _procedure_names(topic) if methods else []
    fallback = fallback or [topic.strip()][:1]
    print(f"  [warn] no queries came back for the ask {topic[:60]!r}; searching "
          + (f"its {len(fallback)} named procedure(s) instead." if len(fallback) > 1
             else "it verbatim."), file=sys.stderr)
    return fallback[:10]


def _procedure_names(ask: str) -> list[str]:
    """The procedures a methods ask names, as short search phrases: its heading, then each
    clause, a bracketed list counting as clauses of its own (that is where an ask names its
    alternatives: "dynamic time warping"), 'e.g.' dropped and each cut to eight words. A whole
    ask searched verbatim is 200 characters and finds nothing."""
    head, _, rest = ask.partition(":")
    rest = re.sub(r"[()]", ";", rest)
    out, seen = [], set()
    for part in [head] + re.split(r"[;,]", rest):
        part = re.sub(r"\be\.g\.?|\bi\.e\.?|\betc\.?", " ", part)
        part = re.sub(r"[^\w/' -]", " ", part)
        words = part.split()
        while words and words[0].lower() in ("and", "or", "vs"):
            words = words[1:]
        words = words[:8]
        q = " ".join(words)
        if len(words) >= 2 and q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)
    return out


def _per_topic_yield(cfg, query_origin: dict[str, str], candidates: list[Candidate],
                     shortlist: list[Candidate], log=None) -> dict[str, dict[str, int]]:
    """How many papers each reviewer ask actually brought in, and say so out loud.

    A gather reports one corpus-wide total, which is exactly the number that cannot reveal a
    failure: elephantRoom's fourth gather returned 45 curated sources and ZERO on either of the
    two topics that cycle existed to cover, and the total looked healthy. An ask that yields
    nothing is a finding — the literature may not exist, the vocabulary may be wrong, or the
    ask may need rephrasing — and it must reach the human rather than being discovered later by
    reading a section drafted from whatever was nearest.
    """
    log = log or (lambda m: print(f"  {m}", flush=True))
    topics = [str(t).strip() for t in (getattr(cfg, "gather_topics", None) or []) if str(t).strip()]
    if not topics:
        return {}
    short_keys = {c.dedup_key for c in shortlist if c.dedup_key}
    out: dict[str, dict[str, int]] = {}
    for t in topics:
        qs = {q for q, owner in query_origin.items() if owner == t}
        canon = f"canon: {t[:60]}"     # what a methods family's canon pass added for it
        found = [c for c in candidates
                 if qs & set(c.found_by or ()) or canon in (c.found_by or ())]
        out[t] = {"found": len(found),
                  "curated": sum(1 for c in found if c.dedup_key in short_keys)}
    log("Yield per reviewer ask:")
    for t, n in out.items():
        flag = "   ← NOTHING FOUND" if n["curated"] == 0 else ""
        log(f"    {t[:60]:<60} {n['found']:>4} found, {n['curated']:>3} curated{flag}")
    empty = [t for t, n in out.items() if n["curated"] == 0]
    if empty:
        log("")
        log(f"  [!] {len(empty)} ask(s) returned nothing that survived curation. The corpus "
            f"cannot support a section on these; rephrase the ask, or accept that the "
            f"literature is not there:")
        for t in empty:
            log(f"      - {t}")
    return out


# ── methods mode ─────────────────────────────────────────────────────────────
# A methods search is not a topic search. It looks for sources where someone DID a procedure
# in a particular way (or defined, compared, or criticised how it is done), so that a choice in
# the analysis can cite a precedent: "Studer & Ritschard set substitution costs from transition
# rates". The procedure is very nearly the whole of the interest. What the source's own study
# was about does not matter, and a source that discusses the project's subject without
# showing how a procedure was carried out is of no use at all. DigiPros' first methods gather
# searched the subject and curated papers on segregation and diffusion (2026-11-01).
METHODS_STANCE = (
    "This is a METHODS search. It wants sources where someone carried out, specified, "
    "derived, compared or criticised a PROCEDURE, so that a choice can cite precedent: "
    "'X did this procedure in this way'. The procedure is the whole of the interest. What the "
    "source's own study was about is irrelevant, and the research project's subject matter "
    "must not appear in any query. Criticism carries as much weight as the procedure itself: "
    "there are usually several ways to do X, and the review must say why one was chosen AND "
    "why the others were not, so the alternatives, the head-to-head comparisons, and the "
    "papers showing where each one fails are wanted as much as the chosen procedure.")

_METHODS_QUERYGEN_SYS = METHODS_STANCE + """
You generate search queries for academic databases (OpenAlex, Crossref, Semantic Scholar).
Given the procedures to cover, produce 8-10 SHORT keyword queries (3-8 words each) built
ONLY from the names methodologists use for the procedures, their variants, their parameters
and their known problems (for example "optimal matching substitution costs", "moving block
bootstrap block length", "cluster validity index comparison"). For each procedure, cover
its ALTERNATIVES and the CRITICISM of it: comparisons, simulation studies, bias, and failure
conditions ("optimal matching critique", "dissimilarity measures comparison"). Include named methods,
estimators, software or methodologists where an expert would search by name. Never include
a substantive subject, population, or application field.
Respond with ONLY a JSON array of query strings, no other text."""

_METHODS_QUERY_CRITIQUE_PROMPT = """\
Procedures to cover: {domain_anchor}
Keep out: {exclude_topics}

Search queries to audit:
{queries}

Check:
1. Procedure only. Does any query name a subject, population, or application field rather
   than a procedure? Flag it: a methods search must find how a procedure is done, wherever
   it was done.
2. Coverage. Is any procedure listed above left without a query? Is any procedure covered
   only by its own name, with no query for its alternatives, comparisons or criticism?
   Flag it.
3. Distinctness. Are any two queries near-paraphrases? Flag the duplicates.
4. Query format. Are any queries longer than 8 words, or full sentences? Flag them.

Output: numbered list of problems. Quote the offending query where helpful. If all
queries are correct, respond "OK"."""

_METHODS_QUERY_REVISE_PROMPT = """\
Procedures to cover: {domain_anchor}
Keep out: {exclude_topics}

Current queries:
{queries}

Problems to fix:
{critique}

Fix every listed problem. Every query names a procedure, its variants, parameters or known
problems, in the methodologists' own vocabulary, and nothing about any subject matter.
Return 8-10 queries total as a JSON array"""

_METHODS_TOPIC_QUERY_SYS = METHODS_STANCE + """
You are given ONE methodological family and what must be defended about it: a list of the
procedures, settings and conditions in contention (e.g. "iid vs block / stationary bootstrap,
subsampling; block length; validity for short sequences").
Produce SHORT keyword queries (3-8 words each), in the vocabulary methodologists use:
- one for EACH procedure, setting or condition the list names, so none goes unsearched;
- at least two aimed at criticism and comparison: when a named procedure fails, simulation
  studies comparing them, bias under the named condition.
Between 4 and 10 queries in all. No subject matter, no application field.
Respond with ONLY a JSON array of query strings, no other text."""


def _generate_queries(brain: Brain, cfg, methods: bool = False) -> tuple[list[str], dict[str, str]]:
    """Decompose topic+focus into several targeted search queries (plus the raw topic).

    Returns ``(queries, origin)``; ``origin`` maps each query to the ``cfg.gather_topics``
    entry it was generated for, or ``""`` for the general topic/focus queries. The general
    set stays capped; per-topic queries are added ON TOP of that cap, never inside it, so a
    reviewer's ask cannot be crowded out by the standing scope.
    """
    if methods:
        return _generate_methods_queries(brain, cfg)
    base = cfg.topic.strip()
    prompt = (f"Topic: {cfg.topic}\nFocus: {cfg.focus or '(none)'}\n"
              f"Must be about: {cfg.domain_anchor or '(the topic above)'}\n"
              f"Keep out: {cfg.exclude_topics or '(nothing specific)'}\n\n"
              f"Search queries (JSON array):")
    try:
        raw = brain.coordinator(prompt, _QUERYGEN_SYS, num_ctx=4096)
        m = re.search(r"\[.*\]", raw, re.DOTALL)
        queries = json.loads(m.group(0)) if m else []
        queries = [str(q).strip() for q in queries if str(q).strip()]
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] query generation failed ({e}); using the topic as the only query.",
              file=sys.stderr)
        queries = []
    # Always include the raw topic; dedupe case-insensitively, keep order.
    seen, out = set(), []
    for q in [base, *queries]:
        k = q.lower()
        if q and k not in seen:
            seen.add(k)
            out.append(q)
    queries = out[:10]
    if queries:
        queries = _critique_revise_queries(brain, cfg, queries)
    origin = {q: "" for q in queries}
    # Per-ask queries are appended AFTER the cap and after the critique pass: the critique
    # judges distinctness against the general set, and a topic query is meant to be distinct
    # from it — that is its job.
    for topic in (getattr(cfg, "gather_topics", None) or []):
        topic = str(topic).strip()
        if not topic:
            continue
        for q in _topic_queries(brain, cfg, topic):
            if q.lower() in seen:
                # Already covered by the general set; still credit the ask, so its yield
                # report counts the papers that query brings in.
                origin.setdefault(q, topic)
                continue
            seen.add(q.lower())
            queries.append(q)
            origin[q] = topic
    return queries, origin


def _critique_hop(found: list[Candidate], gc, log) -> list[Candidate]:
    """A methods search's second hop: forward again from the most-cited critiques.

    A method's literature is a chain of argument: the canonical procedure, the paper showing
    when it fails, the alternatives that answer that, and the comparisons among them (DiD:
    two-way fixed effects, then Goodman-Bacon's decomposition, then Callaway & Sant'Anna and
    the rest, then the reviews that compare them). One hop from the canonical paper reaches
    the critique; the answers to the critique cite the critique, so they are a hop further.
    """
    crit = sorted((c for c in found if "chain:critique" in (c.found_by or []) and c.doi_key),
                  key=lambda c: c.cited_by_count, reverse=True)
    seeds = list(dict.fromkeys(c.doi_key for c in crit))[:6]
    if not seeds:
        return []
    log(f"Critique chain: following {len(seeds)} critique(s) forward to their answers...")
    return sources.openalex_snowball(seeds, gc.contact_email, max_seeds=6, per_seed=15,
                                     critique=True, refs=False)


def _generate_methods_queries(brain: Brain, cfg) -> tuple[list[str], dict[str, str]]:
    """The methods-mode query set: procedure names only, one guaranteed set per family.

    No raw-topic query (a methods topic is a list of procedures, not a search phrase), and no
    underrepresented-venue query: that rule is about whose findings a topic review hears, and a
    methods search is after a procedure wherever it was published.
    """
    prompt = (f"Procedures to cover: {cfg.domain_anchor or cfg.topic}\n"
              f"Keep out: {cfg.exclude_topics or '(nothing specific)'}\n\n"
              f"Search queries (JSON array):")
    try:
        raw = brain.coordinator(prompt, _METHODS_QUERYGEN_SYS, num_ctx=4096)
        m = re.search(r"\[.*\]", raw, re.DOTALL)
        queries = [str(q).strip() for q in (json.loads(m.group(0)) if m else []) if str(q).strip()]
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] query generation failed ({e}); searching each family by name.",
              file=sys.stderr)
        queries = []
    seen, out = set(), []
    for q in queries:
        if q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)
    queries = out[:10]
    if queries:
        queries = _critique_revise_queries(brain, cfg, queries, methods=True)
    origin = {q: "" for q in queries}
    for family in (getattr(cfg, "gather_topics", None) or []):
        family = str(family).strip()
        if not family:
            continue
        for q in _topic_queries(brain, cfg, family, methods=True):
            if q.lower() in seen:
                origin.setdefault(q, family)
                continue
            seen.add(q.lower())
            queries.append(q)
            origin[q] = family
    return queries, origin


_VOCAB_SYS = """\
You expand an academic literature search to terminology it missed. You are given the
research topic, the search queries already run, and the titles of papers known to be
central to this literature — reached through citation trails and the researcher's own
curated library. Some of those papers name the same concepts, populations, methods, or
outcomes with DIFFERENT words than the queries used (for example "source separation" or
"waste segregation" where the queries said "recycling" or "sorting"). Produce 4-6 SHORT
keyword queries (3-6 words each) built from terminology that appears in these titles but
is ABSENT from the queries already run, so the search reaches papers the original
vocabulary could not. Stay strictly within the stated domain; do not drift into excluded
fields. Respond with ONLY a JSON array of query strings, no other text."""


def _vocabulary_queries(brain: Brain, cfg, neighborhood_titles: list[str],
                        existing_queries: list[str]) -> list[str]:
    """Learn the field's own vocabulary from the citation-trail / library
    neighbourhood and emit expansion queries built from terms the original queries
    missed. Returns [] on failure or if nothing genuinely new is found."""
    seen_t, uniq = set(), []
    for t in neighborhood_titles:
        k = (t or "").strip().lower()
        if k and k not in seen_t:
            seen_t.add(k)
            uniq.append(t.strip())
    if not uniq:
        return []
    prompt = (f"Topic: {cfg.topic}\nFocus: {cfg.focus or '(none)'}\n"
              f"Must be about: {cfg.domain_anchor or '(the topic above)'}\n"
              f"Keep out: {cfg.exclude_topics or '(nothing specific)'}\n\n"
              "Queries already run:\n"
              + "\n".join(f"  - {q}" for q in existing_queries) + "\n\n"
              "Titles of papers central to this literature "
              "(citation trails + your library):\n"
              + "\n".join(f"  - {t}" for t in uniq[:40]) + "\n\n"
              "Expansion queries (JSON array):")
    try:
        raw = brain.coordinator(prompt, _VOCAB_SYS, num_ctx=4096)
        m = re.search(r"\[.*\]", raw, re.DOTALL)
        qs = json.loads(m.group(0)) if m else []
        qs = [str(q).strip() for q in qs if str(q).strip()]
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] vocabulary expansion failed ({e}); skipping.", file=sys.stderr)
        return []
    existing_l = {q.lower() for q in existing_queries}
    out, seen = [], set()
    for q in qs:
        k = q.lower()
        if k in existing_l or k in seen:
            continue
        seen.add(k)
        out.append(q)
    return out[:6]


def _zotero_collection_papers(cfg, gc) -> list[dict]:
    """Best-effort {doi, title} for items already in the project's Zotero
    collection — the highest-precision, on-target seeds for snowballing and for
    vocabulary learning. Empty on any failure or before a collection exists."""
    key = (cfg.zotero or {}).get("collection_key", "")
    if not (gc.have_zotero and key):
        return []
    try:
        from . import zotero
        zc = zotero.ZoteroClient(gc)
        out = []
        for it in zc.collection_items(key):
            d = it.get("data", {})
            out.append({"doi": norm_doi(d.get("DOI", "")), "title": d.get("title", "")})
        return out
    except Exception as e:  # noqa: BLE001
        print(f"  [note] could not read Zotero collection for seeding ({e}).",
              file=sys.stderr)
        return []


def run(directory: str = ".", use_zotero: bool = True) -> int:
    cfg = config.load_project(directory)
    gc = config.load_global()
    paths = config.project_paths(directory).ensure()
    brain = _make_gather_brain(cfg, gc)

    t0 = runlog.start()

    def log(msg: str) -> None:
        """Progress line stamped with elapsed mm:ss, so a long run is legible."""
        print(f"  {runlog.stamp()}{msg}", flush=True)

    methods = config.kind_of(paths.root).name == "methods"
    if methods and not (cfg.domain_anchor or cfg.gather_topics):
        # Deriving a topic from the prompt is how a methods search ends up searching the
        # subject. A methods review is seeded from the design session's scope brief; without
        # the families it names there is nothing to search for.
        print("rabbitHole gather: this methods review names no procedures to search "
              "(domain_anchor and gather_topics are empty). Re-seed its config from "
              "METHODS_SCOPE.md before gathering.", file=sys.stderr)
        return 1
    if methods and not cfg.include_preprints:
        # A methods review always takes preprints, whatever its config says. A working paper
        # can carry the newest procedure or the newest answer to a critique, which the review
        # must acknowledge even where it is not adopted. The literature review keeps its own
        # setting. (Cale, 2026-11-16.)
        cfg.include_preprints = True
        log("Methods search: preprints included (always, for a methods review).")
    if not cfg.topic and cfg.research_prompt and not methods:
        log("Extracting topic and focus from your research prompt...")
        cfg.topic, cfg.focus, cfg.domain_anchor, cfg.exclude_topics = (
            _extract_topic(brain, cfg.research_prompt))
        log(f"Topic: {cfg.topic}")
        if cfg.focus:
            log(f"Focus: {cfg.focus}")
        config.save_project(cfg, directory)

    print(f"rabbitHole gather — {cfg.project_name}" + (" (methods search)" if methods else ""))
    print(f"  topic: {cfg.topic}")
    if cfg.focus:
        print(f"  focus: {cfg.focus}")
    backend = "Claude" if brain.backend == "claude" else f"Ollama ({cfg.brain.coordinator_model})"
    print(f"  brain: {backend}")
    if not gc.contact_email:
        print("  [note] no contact_email set — APIs may rate-limit. "
              "Set RABBITHOLE_CONTACT_EMAIL or run `rabbitHole init`.")
    print()

    per_source = max(cfg.target_max, 30)
    raw: list[Candidate] = []
    source_counts: dict[str, int] = {}

    log("Generating search queries with the coordinator model...")
    queries, query_origin = _generate_queries(brain, cfg, methods=methods)
    log(f"{len(queries)} query angles:")
    for q in queries:
        owner = query_origin.get(q, "")
        print(f"        • {q}" + (f"   ← ask: {owner[:48]}" if owner else ""))
    # Spread the budget across query angles so total volume stays comparable to
    # the old single-query run; dedupe collapses the heavy overlap afterwards.
    per_query = max(12, per_source // 2)
    for qi, q in enumerate(queries, 1):
        per_q: list[str] = []
        found_here: list[Candidate] = []
        if cfg.sources.get("openalex"):
            r = sources.search_openalex(q, per_query, gc.contact_email,
                                        cfg.date_from, cfg.date_to)
            source_counts["OpenAlex"] = source_counts.get("OpenAlex", 0) + len(r)
            per_q.append(f"OpenAlex {len(r)}")
            found_here += r
        if cfg.sources.get("crossref"):
            r = sources.search_crossref(q, per_query, gc.contact_email,
                                        cfg.date_from, cfg.date_to)
            source_counts["Crossref"] = source_counts.get("Crossref", 0) + len(r)
            per_q.append(f"Crossref {len(r)}")
            found_here += r
        if cfg.sources.get("semantic_scholar"):
            r = sources.search_semantic_scholar(q, per_query, gc.contact_email,
                                                gc.s2_api_key)
            source_counts["Semantic Scholar"] = source_counts.get("Semantic Scholar", 0) + len(r)
            per_q.append(f"S2 {len(r)}")
            found_here += r
        if cfg.sources.get("arxiv") and cfg.include_preprints:
            r = sources.search_arxiv(q, per_query, gc.contact_email)
            source_counts["arXiv"] = source_counts.get("arXiv", 0) + len(r)
            per_q.append(f"arXiv {len(r)}")
            found_here += r
        for c in found_here:
            c.found_by = [q]
        raw += found_here
        log(f"[{qi}/{len(queries)}] {q[:55]!r} → {', '.join(per_q) or '(no sources enabled)'}")

    # High-value recall: a dedicated "most-cited in this area" pass pulls the
    # canonical, well-cited backbone of the field even when keyword search misses it.
    if cfg.sources.get("openalex"):
        log("Most-cited pass (OpenAlex, sorted by citation count)...")
        mc = sources.search_openalex(cfg.topic, per_source, gc.contact_email,
                                     cfg.date_from, cfg.date_to,
                                     sort="cited_by_count:desc")
        source_counts["OpenAlex (most-cited)"] = len(mc)
        log(f"  +{len(mc)} most-cited")
        raw += mc

        # Reviews pass: pull the field's review articles directly (OpenAlex type:review).
        # A review — especially a systematic review — is the highest-value entry point and
        # the best snowball seed, and keyword search often buries it; this surfaces it as a
        # candidate so the ranker and the snowball can use it. Relevance-sorted (not
        # citations): a citation sort on a broad topic drifts to mega-cited off-domain
        # reviews; the velocity-aware ranker handles impact ordering downstream.
        log("Reviews pass (OpenAlex type:review)...")
        rv = sources.search_openalex(cfg.topic, per_source, gc.contact_email,
                                     cfg.date_from, cfg.date_to, extra_filter="type:review")
        source_counts["OpenAlex (reviews)"] = len(rv)
        log(f"  +{len(rv)} reviews")
        raw += rv

    log(f"Raw results: {len(raw)}")
    deduped = filters.dedupe(raw)
    log(f"After de-dup: {len(deduped)}")

    kept, dropped_excluded, dropped_date, dropped_type, dropped_meta = [], 0, 0, 0, 0
    dropped_bookrev = 0
    for c in deduped:
        if filters.is_excluded(c, cfg.exclude_publishers):
            dropped_excluded += 1
            continue
        if not filters.within_dates(c, cfg.date_from, cfg.date_to):
            dropped_date += 1
            continue
        # Counted separately from type: a book review is typed `journal-article` like
        # everything else, so folding it into "disallowed type" would hide the one drop
        # a reader might want to argue with.
        if filters.is_book_review(c):
            dropped_bookrev += 1
            log(f"  [book review] {c.title[:90]}")
            continue
        if not filters.item_type_allowed(c, cfg.include_preprints, cfg.include_news,
                                         include_books=methods):
            dropped_type += 1
            continue
        if not filters.is_english(c):
            dropped_type += 1
            continue
        if not filters.has_min_metadata(c):
            dropped_meta += 1
            continue
        kept.append(c)
    log(f"Dropped: {dropped_excluded} MDPI/predatory/excluded, "
        f"{dropped_date} out-of-date-range, {dropped_type} disallowed type/language, "
        f"{dropped_bookrev} book reviews, {dropped_meta} thin metadata")
    log(f"Candidates: {len(kept)}")

    # Snowball: widen via OpenAlex citation trails. Seed from BOTH the researcher's
    # curated Zotero collection (highest-precision, on-target anchors) and the
    # most-cited candidates (the field's established anchors). Library seeds reach
    # citation neighbourhoods the keyword search never touched — the lever that pulls
    # in a field-defining paper whose title uses different vocabulary.
    snowballed = 0
    snowball_extra: list[Candidate] = []
    # The collection is the project's one collection, shared with the topic review: seeding a
    # methods search from it walks the citation trails of the SUBJECT.
    coll_papers = [] if methods else _zotero_collection_papers(cfg, gc)
    coll_seed_dois = [p["doi"] for p in coll_papers if p["doi"]]
    by_cites = sorted(kept, key=lambda c: c.cited_by_count, reverse=True)
    cite_seed_dois = [c.doi_key for c in by_cites if c.doi_key][:8]

    # Review seeds first. A systematic review's reference list is a screened,
    # curated bibliography of the field, so snowballing FROM reviews is the highest-
    # yield trail — most of all early on, when the collection is still thin. Pull
    # deeper from them (more references per seed) than from ordinary anchors.
    reviews = sorted(
        (c for c in kept if filters.is_review(c) and c.doi_key),
        key=lambda c: (filters.is_systematic_review(c), c.cited_by_count), reverse=True)
    review_seed_dois = list(dict.fromkeys(c.doi_key for c in reviews))[:6]
    other_seed_dois = [d for d in dict.fromkeys(coll_seed_dois + cite_seed_dois)
                       if d not in set(review_seed_dois)][:10]

    if review_seed_dois or other_seed_dois:
        log(f"Snowball: expanding from {len(review_seed_dois)} review seed(s) (deep) + "
            f"{len(other_seed_dois)} library/most-cited seed(s) via citation trails...")
        raw_snow: list[Candidate] = []
        if review_seed_dois:
            raw_snow += sources.openalex_snowball(
                review_seed_dois, gc.contact_email, max_seeds=6, per_seed=25, critique=methods)
        if other_seed_dois:
            raw_snow += sources.openalex_snowball(
                other_seed_dois, gc.contact_email, max_seeds=10, per_seed=15, critique=methods)
        if methods:
            raw_snow += _critique_hop(raw_snow, gc, log)
        snowball_extra = _merge_new(raw_snow, kept, cfg, books=methods)
        if snowball_extra:
            snowballed = len(snowball_extra)
            log(f"Snowball: +{snowballed} via OpenAlex citation trails")
            kept += snowball_extra

    # Vocabulary feedback: learn the field's own terminology from the citation-trail
    # neighbourhood + your library, then run ONE more OpenAlex round on the terms the
    # original queries missed. OpenAlex-only by design — no key needed, and it avoids
    # the Semantic Scholar rate-limit backoff, so the extra recall costs ~seconds. The
    # relevance gate downstream is target-bounded, so the wider pool is effectively free.
    vocab_added = 0
    if cfg.sources.get("openalex"):
        neighborhood = ([c.title for c in snowball_extra]
                        + [p["title"] for p in coll_papers]
                        + [c.title for c in by_cites[:20]])
        vqueries = _vocabulary_queries(brain, cfg, neighborhood, queries)
        if vqueries:
            log(f"Vocabulary expansion: {len(vqueries)} new term angle(s) "
                f"learned from the neighbourhood:")
            for q in vqueries:
                print(f"        • {q}")
            vraw: list[Candidate] = []
            for q in vqueries:
                vraw += sources.search_openalex(q, per_query, gc.contact_email,
                                                cfg.date_from, cfg.date_to)
                # Harvest the reviews written IN the newly-learned vocabulary — this is
                # how a field-defining review whose title uses different words (e.g. a
                # "segregation" systematic review under a "recycling" topic) finally
                # becomes reachable. Relevance sort (not citations) so a recent, on-target
                # review isn't buried under older, more-cited but looser-matching ones.
                vraw += sources.search_openalex(
                    q, max(6, per_query // 2), gc.contact_email,
                    cfg.date_from, cfg.date_to, extra_filter="type:review")
            vextra = _merge_new(vraw, kept, cfg, books=methods)
            if vextra:
                vocab_added = len(vextra)
                kept += vextra
                log(f"Vocabulary expansion: +{vocab_added} candidate(s) the "
                    f"original vocabulary missed")

    bare = sum(1 for c in kept if c.doi and not (c.abstract or "").strip())
    if bare:
        log(f"Looking up abstracts for {bare} candidate(s) that arrived without one...")
        filled = sources.fill_abstracts(kept, gc.contact_email, gc.s2_api_key)
        log(f"  filled {filled} of {bare}")

    log("Ranking by relevance...")
    ranked = ranking.rank(kept, cfg.topic, cfg.focus, brain,
                          method=cfg.ranking.get("method", "embedding"),
                          rerank_top_n=cfg.ranking.get("rerank_top_n", 0),
                          target=cfg.target_max,
                          gather_topics=list(getattr(cfg, "gather_topics", None) or []),
                          domain_anchor=cfg.domain_anchor,
                          exclude_topics=cfg.exclude_topics, methods=methods)
    if methods and cfg.ranking.get("method", "embedding") == "llm":
        ranked = _canon_pass(cfg, gc, brain, ranked, log)
        _family_pick(cfg, brain, ranked, log)
    _write_ranked_pool(paths, ranked)

    # Cut the shortlist FIRST, then reconcile only it against Zotero. Reconciling the whole
    # ranked pool (thousands of papers) filed any library item that matched ANY pool paper,
    # however low it ranked: DigiPros' methods gather filed seven marketing and
    # propensity-score papers into the project collection (2026-11-16). Only papers that
    # earned a place on the list may be filed, counted as held, or listed.
    shortlist, collection_key, already, auto_added, own = _curate(
        cfg, gc, ranked, log, use_zotero=use_zotero and gc.have_zotero, methods=methods)
    if collection_key:
        cfg.zotero["collection_key"] = collection_key
        config.save_project(cfg, directory)
        # Every item in the collection gets a ledger row, and rabbitHole's own finds
        # take THIS review's role — so the common case needs no decision from anyone
        # at `collect`. Only what the human adds on top is left to code in.
        corpus_ledger.sync(config.project_paths(directory), cfg, gc, own=own)
    elif use_zotero and not gc.have_zotero:
        print("\n[note] No Zotero credentials — listing all candidates "
              "(can't tell which you already have). "
              "Add a Zotero key to ~/.config/rabbithole/config.toml to enable.")

    topic_yield = _per_topic_yield(cfg, query_origin, ranked, shortlist, log)

    # Resolve a direct OA PDF link for the final list only — a convenience, NOT a
    # selection criterion. Paywalled papers stay on the list; the DOI is the fetch
    # path (the user has institutional access).
    if gc.contact_email:
        log("Resolving open-access PDF links (Unpaywall)...")
        for c in shortlist:
            if not c.oa_pdf_url and c.doi:
                c.oa_pdf_url = sources.unpaywall_pdf(c.doi_key, gc.contact_email)

    _write_candidates(cfg, paths, shortlist, missing_mode=bool(collection_key))

    stats = {
        "sources": source_counts,
        "raw": len(raw),
        "deduped": len(deduped),
        "dropped_excluded": dropped_excluded,
        "dropped_date": dropped_date,
        "dropped_type": dropped_type,
        "dropped_meta": dropped_meta,
        "candidates": len(kept),
        "snowballed": snowballed,
        "vocab_added": vocab_added,
        "already": already,
        "auto_added": auto_added,
        "oa_links": sum(1 for c in shortlist if c.oa_pdf_url),
        "topic_yield": topic_yield,
    }
    _print_next_steps(cfg, paths, shortlist, collection_key)
    _write_gather_log(cfg, gc, paths, shortlist, collection_key, stats,
                      elapsed=time.time() - t0)
    return 0


def _item_keys(data: dict) -> list[str]:
    """Identity keys (normalised DOI + normalised title) for a Zotero item."""
    keys = []
    d = norm_doi(data.get("DOI", ""))
    if d:
        keys.append(d)
    t = Candidate(title=data.get("title", "")).title_key
    if t:
        keys.append(t)
    return keys


def _title_stem(title: str) -> str:
    """Normalised pre-colon stem of a title; '' when too short to be distinctive."""
    stem = _norm_title((title or "").split(":", 1)[0])
    return stem if len(stem.split()) >= 3 else ""


def _corroborated(title_key: str, family: str, year) -> str:
    """A title key that only counts alongside first-author family + year agreement."""
    if not (title_key and family and year):
        return ""
    return f"{title_key}|{family}|{year}"


def _zotero_author_year(data: dict) -> tuple[str, str]:
    fam = ""
    for cr in data.get("creators") or []:
        fam = (cr.get("lastName") or cr.get("name") or "").strip()
        if fam:
            break
    m = re.search(r"\b(?:1[89]|20)\d{2}\b", data.get("date") or "")
    return _norm_title(fam), (m.group(0) if m else "")


class _ZoteroIndex:
    """Identity index over Zotero items: DOI, exact normalised title, and a
    subtitle-tolerant channel for records where one side lost the ": Subtitle"
    half (a bare-DOI Zotero record vs a source that splits subtitles off, in
    either direction).

    The subtitle channel only ever compares one side's pre-colon STEM against
    the other side's WHOLE title — never stem against stem — so two different
    papers that share a main title ("…: Part I" / "…: Part II") cannot collide.
    A stem hit additionally requires first-author family and year to agree: a
    title stem alone is too generic to spend a candidate on, and a false
    "already collected" here silently costs the human a paper."""

    def __init__(self) -> None:
        self.exact: dict[str, dict] = {}   # doi key / title key   -> item
        self.whole: dict[str, dict] = {}   # corroborated full title -> item
        self.stem: dict[str, dict] = {}    # corroborated pre-colon stem -> item

    def add(self, item: dict) -> None:
        data = item.get("data", {})
        for k in _item_keys(data):
            self.exact.setdefault(k, item)
        fam, year = _zotero_author_year(data)
        title = data.get("title", "")
        whole_key = _corroborated(_norm_title(title), fam, year)
        if whole_key:
            self.whole.setdefault(whole_key, item)
        stem_key = _corroborated(_title_stem(title), fam, year)
        if stem_key and stem_key != whole_key:
            self.stem.setdefault(stem_key, item)

    def find(self, c: Candidate) -> dict | None:
        if c.doi_key and c.doi_key in self.exact:
            return self.exact[c.doi_key]
        if c.title_key and c.title_key in self.exact:
            return self.exact[c.title_key]
        fam = _norm_title(c.authors[0].family or c.authors[0].display) if c.authors else ""
        whole_key = _corroborated(c.title_key, fam, c.year or "")
        # the candidate's whole title IS a Zotero item's pre-colon stem
        # (the Zotero record carries the subtitle; the source dropped it)
        if whole_key and whole_key in self.stem:
            return self.stem[whole_key]
        # the candidate's pre-colon stem IS a Zotero item's whole title
        # (the source carries the subtitle; the Zotero record dropped it)
        stem_key = _corroborated(_title_stem(c.title), fam, c.year or "")
        if stem_key and stem_key != whole_key and stem_key in self.whole:
            return self.whole[stem_key]
        return None


def _item_key(item: dict) -> str:
    return item.get("key") or (item.get("data") or {}).get("key", "")


def _zotero_filter(cfg, gc, ranked: list[Candidate], own: set[str] | None = None):
    """Find-or-create the collection, then split `ranked`:
      - already in the collection         -> dropped (counted)
      - in the library but not collection -> added to the collection, dropped
      - absent from the library           -> kept (the human search list)
    Returns (collection_key, kept, already_in_collection, auto_added). `own`, if given,
    collects the keys of every item THIS search matched, in the collection or filed into it:
    those, and only those, are this review's finds in the ledger."""
    from . import zotero
    try:
        zc = zotero.ZoteroClient(gc)
        # The configured collection, never one found or made by name while a key exists. A
        # name lookup here split DigiPros' corpus twice ("digipros" vs "DigiPros").
        coll = zotero.resolve_collection(zc, cfg, create=True)
    except zotero.CollectionError as e:
        print(f"\n[error] {e}\n        Listing all candidates; no collection was touched.",
              file=sys.stderr)
        return "", ranked, 0, 0
    except Exception as e:  # noqa: BLE001
        print(f"\n[warn] Zotero unavailable ({e}); listing all candidates.")
        return "", ranked, 0, 0
    zotero.warn_similar(zc, cfg, coll)
    _pin_collection(coll)

    print(f"  {runlog.stamp()}Reading the project's Zotero collection, then your whole library "
          f"(page by page, 100 items a request) to spot candidates you already hold...",
          flush=True)
    collection = _ZoteroIndex()
    for it in zc.collection_items(coll):
        collection.add(it)

    library = _ZoteroIndex()
    for it in zc.library_items():
        library.add(it)

    kept, already, added = [], 0, 0
    for c in ranked:
        hit = collection.find(c)
        if hit is not None:
            already += 1
            if own is not None:
                own.add(_item_key(hit))
            continue
        item = library.find(c)
        if item is not None and zc.add_item_to_collection(item, coll):
            added += 1
            if own is not None:
                own.add(_item_key(item))
            continue
        kept.append(c)
    return coll, kept, already, added


def _curate(cfg, gc, ranked: list[Candidate], log, *, use_zotero: bool,
            methods: bool = False):
    """The curated list, then the Zotero reconcile ON THAT LIST ONLY.

    Returns (shortlist, collection_key, already, auto_added, own): shortlist is what the
    human still has to fetch; already / auto_added count shortlisted papers the collection
    held or that were filed from the library; own is the item keys this search matched."""
    # Floor scale depends on the ranking method: LLM scores are 0-10 (default
    # floor 6), embedding cosine is 0-1 (no floor by default -> just take top N).
    rank_method = cfg.ranking.get("method", "embedding")
    default_floor = 6.0 if rank_method == "llm" else 0.0
    floor = float(cfg.ranking.get("min_score", default_floor))
    qualified = [c for c in ranked if c.relevance >= floor]
    max_arxiv_frac = float(cfg.ranking.get("max_arxiv_fraction", 0.25))
    # A methods list is sized to the paper, not the pool. A methods section cites 5-10 sources
    # (15-20 is huge), and the user fetches no more than 50 in a sitting, so the list is
    # METHODS_LIST_PER_FAMILY a family: enough for the cards and the FP gate to choose from.
    # Each family gets its own places, because a global cut ordered by embedding fit gave the
    # list to the families whose words match their queries closely (DigiPros 1696: M3 got 1 of
    # 90), and listing every paper the judge passed sent 280 to fetch (1698).
    asks = list(getattr(cfg, "gather_topics", None) or [])
    if methods and asks:
        shortlist = _methods_list(qualified, asks, METHODS_LIST_PER_FAMILY, max_arxiv_frac)
        how = f"— {METHODS_LIST_PER_FAMILY} a family, {len(asks)} families"
    else:
        shortlist = _cap_arxiv(qualified, cfg.target_max, max_arxiv_frac)
        how = f"— target {cfg.target_max}"
    arxiv_n = sum(1 for c in shortlist if filters.is_arxiv(c))
    log(f"Curated: {len(shortlist)} of {len(ranked)} "
        f"(method={rank_method}, floor={floor:g}, arxiv={arxiv_n}/{len(shortlist)}) "
        + how)

    own: set[str] = set()
    collection_key, already, auto_added = "", 0, 0
    if use_zotero:
        log("Reconciling the curated list against your Zotero collection...")
        collection_key, shortlist, already, auto_added = _zotero_filter(cfg, gc, shortlist, own)
        if collection_key:
            log(f"Of the curated list: {already} already in the collection | "
                f"{auto_added} filed from your library | {len(shortlist)} still missing")
    return shortlist, collection_key, already, auto_added, own


def _pin_collection(key: str) -> None:
    """Record the project's collection in haarpi.yaml the first time one is known, so every
    review and every later run uses it by key. Never overwrites a pinned key."""
    try:
        from pathlib import Path

        from haarpi import project as _hproject
        root = _hproject.find_root(Path.cwd())
        if root is None:
            return
        m = _hproject.load_manifest(root)
        if m.zotero_collection:
            return
        m.zotero_collection = key
        _hproject.save_manifest(m, root)
        print(f"  pinned Zotero collection {key} in {root.name}/haarpi.yaml", flush=True)
    except Exception as e:  # noqa: BLE001 — pinning is a safeguard, not a precondition
        print(f"  [warn] could not pin the Zotero collection in haarpi.yaml ({e})",
              file=sys.stderr)


METHODS_LIST_PER_FAMILY = 5
PICK_POOL = 40        # a family's passing papers that enter its pick round, in rank order
PICK_GROUP = 8        # papers compared side by side in one heat
PICK_PER_HEAT = 3     # each heat sends its best 3 to the final

_PICK_SYS = (
    "You are choosing the sources a METHODS section would cite for one procedure. A methods "
    "section cites few sources, so only the most useful survive: the source that defines or "
    "specifies the procedure, a head-to-head comparison or simulation study of it against its "
    "alternatives, a demonstration of where it fails and the answer to that, or a careful "
    "application that states its specification and why. A source that only uses the "
    "procedure, surveys a neighbouring topic, or uses the same word for a different procedure "
    "is not wanted. Compare the sources with one another and choose. Respond with ONLY a JSON "
    "list of the chosen numbers, best first, e.g. [3, 1, 7].")


def _pick_prompt(ask: str, papers: list[Candidate], k: int) -> str:
    lines = [f"Procedure: {ask}", "", f"Choose the {k} most useful to cite, best first.", ""]
    for i, c in enumerate(papers, 1):
        lines.append(f"[{i}] {c.title} ({c.year or 'n.d.'}; {c.venue or c.item_type or ''})")
        if c.abstract:
            lines.append("    " + c.abstract[:500].replace("\n", " "))
    return "\n".join(lines)


def _parse_pick(reply: str, n: int) -> list[int]:
    """The chosen numbers as 0-based indices, in order, de-duplicated, in range."""
    m = re.search(r"\[[^\]]*\]", reply or "")
    nums = re.findall(r"\d+", m.group(0) if m else (reply or ""))
    out: list[int] = []
    for t in nums:
        i = int(t) - 1
        if 0 <= i < n and i not in out:
            out.append(i)
    return out


def _family_pick(cfg, brain, ranked: list[Candidate], log) -> None:
    """Rank each methods family's passing papers against one another, not one at a time.

    The judge scores each paper alone, and it gives nearly every passing paper the same 8
    (DigiPros 1698: 274 of 287), so a family's order among them fell to embedding fit: M1's
    top five held the hippocampus, time-series database indexing and FASTA, while Studer &
    Ritschard's comparative review of dissimilarity measures ranked lower. Here the worker sees
    a family's papers side by side, in heats of PICK_GROUP, and each heat's best go to a final
    that orders the family's top places. Sets .pick (1 = first); the list follows it."""
    asks = list(getattr(cfg, "gather_topics", None) or [])
    floor = float(cfg.ranking.get("min_score", 6.0))
    k = METHODS_LIST_PER_FAMILY
    pools = {a: [c for c in ranked if c.best_query == a and c.relevance >= floor][:PICK_POOL]
             for a in asks}
    pools = {a: p for a, p in pools.items() if len(p) > k}
    if not pools:
        return
    heats = [(a, p[i:i + PICK_GROUP]) for a, p in pools.items()
             for i in range(0, len(p), PICK_GROUP)]
    log(f"Family pick: {len(pools)} famil(ies), {len(heats)} heat(s) of up to {PICK_GROUP}...")
    replies = brain.worker_map(
        [(_PICK_SYS, _pick_prompt(a, h, min(PICK_PER_HEAT, len(h)))) for a, h in heats],
        num_ctx=6144, desc="heats")
    finalists: dict[str, list[Candidate]] = {a: [] for a in pools}
    for (a, h), r in zip(heats, replies):
        chosen = _parse_pick(r, len(h))[:PICK_PER_HEAT] or list(range(min(PICK_PER_HEAT, len(h))))
        finalists[a] += [h[i] for i in chosen]
    finals = [(a, f) for a, f in finalists.items()]
    replies = brain.worker_map(
        [(_PICK_SYS, _pick_prompt(a, f, min(k, len(f)))) for a, f in finals],
        num_ctx=8192, desc="finals")
    for (a, f), r in zip(finals, replies):
        chosen = _parse_pick(r, len(f))[:k]
        if not chosen:
            log(f"  [warn] the final for '{a[:50]}' came back unreadable; rank order kept.")
            continue
        for n, i in enumerate(chosen, 1):
            f[i].pick = n
        log(f"  {a[:50]}: " + " | ".join(f"{f[i].first_author_last} {f[i].year or ''}"
                                          for i in chosen))




def _methods_list(qualified: list[Candidate], asks: list[str], per_family: int,
                  max_arxiv_frac: float) -> list[Candidate]:
    """per_family places for each ask, in rank order (score, then canon, then fit); a family
    short of passing papers gives its places to the best of the rest. Preprints are capped at
    max_arxiv_frac of the list, as on the literature path."""
    total = per_family * len(asks)
    max_arxiv = total if max_arxiv_frac >= 1.0 else max(1, round(total * max_arxiv_frac))
    taken: dict[str, int] = {a: 0 for a in asks}
    picked, arxiv_n, rest = [], 0, []
    # A family's pick round orders its places: the papers it chose, in its order, then the rest
    # in rank order. Without a pick (another brain, or a family the round could not read) the
    # rank order stands.
    pos = {id(c): i for i, c in enumerate(qualified)}
    for c in sorted(qualified, key=lambda c: (c.pick == 0, c.pick, pos[id(c)])):
        if filters.is_arxiv(c) and arxiv_n >= max_arxiv:
            continue
        a = c.best_query
        if a in taken and taken[a] < per_family:
            taken[a] += 1
            arxiv_n += filters.is_arxiv(c)
            picked.append(c)
        else:
            rest.append(c)
    for c in rest:
        if len(picked) >= total:
            break
        if filters.is_arxiv(c):
            if arxiv_n >= max_arxiv:
                continue
            arxiv_n += 1
        picked.append(c)
    return sorted(picked, key=lambda c: (c.pick == 0, c.pick, pos[id(c)]))


def _cap_arxiv(ranked: list[Candidate], target: int, max_fraction: float) -> list[Candidate]:
    """Select top `target` candidates, capping arXiv/preprints at max_fraction."""
    if max_fraction >= 1.0:
        return ranked[:target]
    max_arxiv = max(1, round(target * max_fraction))
    result, arxiv_seen, backlog = [], 0, []
    for c in ranked:
        if len(result) >= target:
            break
        if filters.is_arxiv(c):
            if arxiv_seen < max_arxiv:
                result.append(c)
                arxiv_seen += 1
            else:
                backlog.append(c)
        else:
            result.append(c)
    # If too few non-arXiv candidates exist, backfill from deferred arXiv entries.
    if len(result) < target:
        result += backlog[:target - len(result)]
    return result


def _merge_new(extra: list[Candidate], existing: list[Candidate], cfg,
               books: bool = False) -> list[Candidate]:
    """Dedup snowball results against the existing set + each other, drop MDPI/out-of-date."""
    seen = {c.dedup_key for c in existing if c.dedup_key}
    works = {w for w in map(filters.work_key, existing) if w}
    out: list[Candidate] = []
    for c in extra:
        k = c.dedup_key
        if not k or k in seen:
            continue
        w = filters.work_key(c)
        if w and w in works:
            continue
        if filters.is_excluded(c, cfg.exclude_publishers):
            continue
        if not filters.within_dates(c, cfg.date_from, cfg.date_to):
            continue
        if not filters.item_type_allowed(c, cfg.include_preprints, cfg.include_news,
                                         include_books=books):
            continue
        if not filters.is_english(c):
            continue
        if not filters.has_min_metadata(c):
            continue
        seen.add(k)
        if w:
            works.add(w)
        out.append(c)
    return out


def _authors_str(c: Candidate) -> str:
    names = [a.family or a.display for a in c.authors]
    if not names:
        return "(unknown authors)"
    if len(names) > 6:
        names = names[:6] + ["et al."]
    return ", ".join(names)


# A procedure's canon is what the papers that carry it out all cite. Künsch 1989, Carlstein
# 1986, Efron 1987 and Harville 1977 are old, heavily cited, and titled in words no procedure
# query uses, so the 2026-11-16 DigiPros methods gathers never found 28 of the bench key's
# articles. The papers that passed the judge cite them, though. A work cited by this share
# of a family's passing papers (and by at least CANON_MIN_CITERS of them) is fetched,
# judged, and added; at most CANON_PER_FAMILY a family.
CANON_SHARE = 0.2
CANON_MIN_CITERS = 3
CANON_PER_FAMILY = 12


def _canon_pass(cfg, gc, brain, ranked: list[Candidate], log) -> list[Candidate]:
    """Add each methods family's canon: the works its judged-relevant papers cite in common.

    Runs after the judge, so a family's canon is read from the papers that passed it, not from
    whatever a query happened to return. The added works are judged like everything else; a
    canon work that passes wins a tie with a merely similar one, since being cited by a fifth of
    a family's relevant papers is better evidence than an embedding cosine.
    """
    import collections
    import math

    asks = [t for t in (getattr(cfg, "gather_topics", None) or []) if str(t).strip()]
    if not asks:
        return ranked
    n_head = min(cfg.ranking.get("rerank_top_n", 0)
                 or ranking._default_head(cfg.target_max, asks, True), len(ranked))
    floor = float(cfg.ranking.get("min_score", 6.0))
    head = ranked[:n_head]
    passed = {a: [c for c in head if c.best_query == a and c.relevance >= floor and c.doi]
              for a in asks}
    refs = sources.openalex_references([c.doi for a in asks for c in passed[a]],
                                       gc.contact_email)
    want: dict[str, str] = {}
    for a in asks:
        tally = collections.Counter(w for c in passed[a] for w in set(refs.get(norm_doi(c.doi), [])))
        need = max(CANON_MIN_CITERS, math.ceil(CANON_SHARE * len(passed[a])))
        for w, k in tally.most_common():
            if k < need or sum(1 for f in want.values() if f == a) >= CANON_PER_FAMILY:
                break
            want.setdefault(w, a)
    if not want:
        log("Canon pass: no work is cited by enough of any family's relevant papers.")
        return ranked
    works = sources.openalex_works(list(want), gc.contact_email)
    fam = {}
    for w, c in works.items():
        c.found_by = [f"canon: {want[w][:60]}"]
        fam[id(c)] = want[w]
    new = _merge_new(list(works.values()), ranked, cfg, books=True)
    log(f"Canon pass: {len(want)} work(s) cited by a family's relevant papers, "
        f"{len(new)} not yet in the pool")
    if not new:
        return ranked
    sources.fill_abstracts(new, gc.contact_email, getattr(gc, "s2_api_key", ""))
    new = ranking.rank(new, cfg.topic, cfg.focus, brain, method="llm",
                       rerank_top_n=len(new), target=cfg.target_max, gather_topics=asks,
                       domain_anchor=cfg.domain_anchor, exclude_topics=cfg.exclude_topics,
                       methods=True)
    for c in new:
        c.best_query = fam.get(id(c), c.best_query)
        log(f"  canon {c.relevance:g}  {c.year or '?'}  {c.title[:80]}")
    canon = {id(c) for c in new}
    merged = head + new
    merged.sort(key=lambda c: (c.relevance, id(c) in canon, c.presort), reverse=True)
    return merged + ranked[n_head:]


def _write_ranked_pool(paths, ranked: list[Candidate]) -> None:
    """Save the whole ranked pool, one compact row a paper, in rank order.

    Without it a missing paper cannot be traced: the 2026-11-16 DigiPros methods gather
    missed most of the bench key, and nothing on disk said whether the search never found
    those papers or the ranking buried them."""
    rows = [{"rank": i + 1, "title": c.title, "doi": c.doi, "year": c.year,
             "source": c.source, "best_query": c.best_query,
             "presort": round(c.presort, 4), "relevance": round(c.relevance, 4),
             "has_abstract": bool((c.abstract or "").strip())}
            for i, c in enumerate(ranked)]
    try:
        (paths.work / "ranked_pool.json").write_text(
            json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        print(f"  [warn] could not save the ranked pool: {e}", file=sys.stderr)


def _write_candidates(cfg, paths, shortlist: list[Candidate],
                      missing_mode: bool = False) -> None:
    # machine-readable
    paths.candidates_json.write_text(
        json.dumps([c.to_dict() for c in shortlist], indent=2, ensure_ascii=False),
        encoding="utf-8")

    headline = (f"{len(shortlist)} articles missing from your Zotero collection "
                "(curated by relevance)" if missing_mode else
                f"{len(shortlist)} candidates (curated by relevance)")
    lines = [
        f"# Candidate sources — {cfg.project_name}",
        "",
        f"**Topic:** {cfg.topic}  ",
    ]
    if cfg.focus:
        lines.append(f"**Focus:** {cfg.focus}  ")
    lines += [headline, ""]

    for i, c in enumerate(shortlist, 1):
        doi = f"[{c.doi_key}](https://doi.org/{c.doi_key})" if c.doi_key else "—"
        if c.oa_pdf_url:
            link = f"[Open-access PDF]({c.oa_pdf_url})"
        elif c.url:
            link = f"[Source]({c.url})"
        else:
            link = "—"
        yr = f" ({c.year})" if c.year else ""
        lines += [
            f"## {i}. {c.title}",
            f"{_authors_str(c)}{yr}  ",
            f"DOI: {doi}  ",
            f"Link: {link}",
            "",
        ]

    lines += [
        "---",
        "",
        f"Download these PDFs and add them to your Zotero collection "
        f"(`{cfg.project_name}`), then run `rabbitHole report`.",
        "",
    ]
    paths.candidates_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out_docx = paths.candidates_md.with_suffix(".docx")
    if render.pandoc_convert(paths.candidates_md, out_docx):
        paths.candidates_md.unlink()


def _print_next_steps(cfg, paths, shortlist, collection_key: str) -> None:
    print("\n" + "=" * 60)
    print(" gather complete")
    print("=" * 60)
    cand_path = paths.candidates_md.with_suffix(".docx") if \
        paths.candidates_md.with_suffix(".docx").exists() else paths.candidates_md
    print(f"  Candidate list: {cand_path}")
    label = "Articles missing from Zotero" if collection_key else "Candidates listed"
    print(f"  {label}: {len(shortlist)}")
    if collection_key:
        print(f"  Zotero collection: {cfg.project_name} (key {collection_key})")
    print("\n Next (your manual step):")
    print("  • Download the listed PDFs and add them to the Zotero collection")
    print("  • Then: rabbitHole report")


def _write_gather_log(cfg, gc, paths, shortlist, collection_key: str, stats: dict,
                      elapsed: float = 0.0) -> None:
    """Append the run summary to litReview/work/gather.log.

    It used to email this summary as well. It no longer does: trundlr already mails when the
    task finishes — with the exit code and the log tail — so a "gather complete" from the
    tool arrived seconds later saying nothing trundlr had not just said. See
    ``haarpi.notify`` for who reports what.
    """
    label = "missing from Zotero" if collection_key else "candidates"
    src = ", ".join(f"{k} {v}" for k, v in stats["sources"].items()) or "(none)"
    h, r = divmod(int(elapsed), 3600)
    m, s = divmod(r, 60)
    rt = f"{h}h {m}m {s}s" if h else (f"{m}m {s}s" if m else f"{s}s")
    lines = [
        f"Runtime: {rt}",
        "",
        f"gather complete for '{cfg.project_name}'.",
        "",
        f"Topic: {cfg.topic}",
        f"Focus: {cfg.focus or '(none)'}",
        "",
        "Activity",
        f"  Searched: {src}",
        f"  Raw results: {stats['raw']}  ->  after de-dup: {stats['deduped']}",
        f"  Dropped: {stats['dropped_excluded']} MDPI/predatory/excluded, "
        f"{stats['dropped_date']} out-of-date-range, "
        f"{stats['dropped_type']} disallowed type, "
        f"{stats['dropped_meta']} thin metadata",
        f"  Candidates after filtering: {stats['candidates']}",
    ]
    if stats.get("snowballed"):
        lines.append(f"  Snowballed (citation trails): +{stats['snowballed']}")
    if stats.get("vocab_added"):
        lines.append(f"  Vocabulary expansion (learned terms): +{stats['vocab_added']}")
    if collection_key:
        lines.append(f"  Already in Zotero collection (of the curated list): {stats['already']}")
        lines.append(f"  Filed from your library (of the curated list): {stats['auto_added']}")
    lines += [
        f"  Listed ({label}): {len(shortlist)}  "
        f"({stats['oa_links']} with an OA PDF link)",
        "",
        f"Candidate list: {paths.candidates_md.with_suffix('.docx') if paths.candidates_md.with_suffix('.docx').exists() else paths.candidates_md}",
    ]
    if collection_key:
        lines.append(f"Zotero collection: {cfg.project_name}")
    lines += [
        "",
        "Next: download the listed PDFs, add them to the Zotero collection, "
        "then run `rabbitHole report`.",
    ]
    body = "\n".join(lines)

    from datetime import datetime
    log_path = paths.work / "gather.log"
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(f"\n{'=' * 60}\n{datetime.now().strftime('%Y-%m-%d %H:%M')}\n{'=' * 60}\n")
        fh.write(body)
        fh.write("\n")

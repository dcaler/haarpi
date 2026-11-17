"""A methods list is judged on abstracts, family by family, and its ties go to fit, not fame.

Pins the 2026-11-16 DigiPros methods gather (trundlr 1691). 6,805 candidates, 180 judged, all
84 listed scored 8; 56 of them reached the judge with no abstract, and the tie-break by
citations filled the list with Higgins, Hozo and Wooldridge while the bench key's bootstrap
comparisons were missed (M4 2/19, M5 1/26, M6 0/15). Nothing on disk said whether the search
or the ranking lost them.
"""

import json
from types import SimpleNamespace

import httpx

from rabbithole import discover, ranking, sources
from rabbithole.models import Candidate


class _Flat:
    """Embeds everything alike and judges everything 8: the saturated judge of 1691."""

    def embed_batch(self, texts):
        return [[1.0, 0.0] for _ in texts]

    def worker_map(self, jobs, **kw):
        return ["8"] * len(jobs)


def test_a_methods_head_judges_eighty_a_family():
    asks = [f"ask {i}" for i in range(6)]
    assert ranking._default_head(90, asks, methods=True) == 480
    assert ranking._default_head(90, asks, methods=False) == 180


def test_a_methods_head_is_split_evenly_between_families():
    ranked = [Candidate(title=f"a{i}", best_query="A") for i in range(20)] + \
             [Candidate(title=f"b{i}", best_query="B") for i in range(20)]
    head = ranking._head_with_ask_share(ranked, ["A", "B"], 10, even=True)[:10]
    assert sum(c.best_query == "B" for c in head) == 5


def test_a_methods_tie_goes_to_fit_not_citations():
    famous = Candidate(title="Quantifying heterogeneity", cited_by_count=40000,
                       venue="Statistics in Medicine", year=2002)
    close = Candidate(title="Theoretical comparison of bootstrap intervals",
                      cited_by_count=900, year=1988)
    famous.presort, close.presort = 0.40, 0.70
    out = ranking._llm_rerank([famous, close], "t", "f", _Flat(), 2, methods=True)
    assert out[0] is close


def test_a_literature_tie_still_weighs_citations():
    famous = Candidate(title="Famous", cited_by_count=40000, year=2002)
    close = Candidate(title="Close", cited_by_count=1, year=2002)
    famous.presort, close.presort = 0.40, 0.70
    out = ranking._llm_rerank([close, famous], "t", "f", _Flat(), 2, max_cpy=2000.0)
    assert out[0] is famous


def test_missing_abstracts_are_filled_from_openalex_then_s2(monkeypatch):
    def handle(req: httpx.Request):
        if req.url.host == "api.openalex.org":
            return httpx.Response(200, json={"results": [
                {"doi": "https://doi.org/10.1/a",
                 "abstract_inverted_index": {"block": [0], "bootstrap": [1]}}]})
        assert req.url.path.endswith("/paper/batch")
        ids = json.loads(req.content)["ids"]
        assert ids == ["DOI:10.1/b"]
        return httpx.Response(200, json=[{"abstract": "Percentile versus BCa."}])
    monkeypatch.setattr(sources, "_TRANSPORT", httpx.MockTransport(handle))
    monkeypatch.setattr(sources, "_s2_throttle", lambda: None)
    a = Candidate(title="A", doi="https://doi.org/10.1/A")
    b = Candidate(title="B", doi="10.1/b")
    held = Candidate(title="C", doi="10.1/c", abstract="already here")
    assert sources.fill_abstracts([a, b, held], "") == 2
    assert a.abstract == "block bootstrap"
    assert b.abstract == "Percentile versus BCa."
    assert held.abstract == "already here"


def test_the_ranked_pool_is_saved_in_rank_order(tmp_path):
    ranked = [Candidate(title="first", doi="10.1/x"), Candidate(title="second")]
    ranked[0].presort, ranked[0].relevance = 0.7, 8.0
    discover._write_ranked_pool(SimpleNamespace(work=tmp_path), ranked)
    rows = json.loads((tmp_path / "ranked_pool.json").read_text())
    assert [r["title"] for r in rows] == ["first", "second"]
    assert rows[0]["rank"] == 1 and rows[0]["relevance"] == 8.0 and not rows[0]["has_abstract"]


# ── books and the canon pass (2026-11-17) ────────────────────────────────────

from rabbithole import filters


def test_a_methods_gather_admits_whole_books():
    book = Candidate(title="Bootstrap Methods and their Application", item_type="book")
    assert not filters.item_type_allowed(book, False, False)
    assert filters.item_type_allowed(book, False, False, include_books=True)


def test_a_book_review_stays_out_even_with_books_on():
    rev = Candidate(title="Book review: Bootstrap Methods and their Application",
                    item_type="journal-article")
    assert not filters.item_type_allowed(rev, False, False, include_books=True)


class _Judge(_Flat):
    def worker_map(self, jobs, **kw):
        return ["9" if "Stationary Observations" in p else "1" for _, p in jobs]


def _cfg():
    return SimpleNamespace(
        gather_topics=["block bootstrap"], ranking={"method": "llm"}, target_max=10,
        topic="t", focus="f", domain_anchor="", exclude_topics="", exclude_publishers=[],
        date_from=None, date_to=None, include_preprints=False, include_news=False)


def _passing(i):
    c = Candidate(title=f"Block paper {i}", doi=f"10.1/p{i}", best_query="block bootstrap",
                  authors=[sources.Author(family="X")], venue="V")
    c.relevance, c.presort = 8.0, 0.9
    return c


def test_the_canon_pass_adds_what_a_familys_relevant_papers_cite(monkeypatch):
    head = [_passing(i) for i in range(5)]
    refs = {f"10.1/p{i}": ["W1", "W2"] if i < 4 else ["W2"] for i in range(5)}
    refs["10.1/p0"].append("W3")          # cited once: not canon
    monkeypatch.setattr(sources, "openalex_references", lambda dois, email: refs)
    kunsch = Candidate(title="The Jackknife and the Bootstrap for General Stationary Observations",
                       doi="10.1/k", year=1989, authors=[sources.Author(family="Künsch")],
                       venue="Annals", item_type="article")
    noise = Candidate(title="Unrelated", doi="10.1/n", authors=[sources.Author(family="Y")],
                      venue="V", item_type="article")
    asked = []
    monkeypatch.setattr(sources, "openalex_works",
                        lambda ids, email: asked.extend(ids) or {"W1": kunsch, "W2": noise})
    gc = SimpleNamespace(contact_email="")
    monkeypatch.setattr(sources, "fill_abstracts", lambda *a, **k: 0)
    out = discover._canon_pass(_cfg(), gc, _Judge(), head, lambda m: None)
    assert sorted(asked) == ["W1", "W2"]
    assert out[0] is kunsch and kunsch.found_by[0].startswith("canon:")
    assert kunsch.best_query == "block bootstrap"
    assert noise in out and noise.relevance < 6


def test_a_canon_paper_wins_a_tie_with_a_merely_similar_one(monkeypatch):
    head = [_passing(i) for i in range(3)]
    monkeypatch.setattr(sources, "openalex_references",
                        lambda dois, email: {c.doi: ["W1"] for c in head})
    canon = Candidate(title="Old classic", doi="10.1/c", authors=[sources.Author(family="Z")],
                      venue="V", item_type="article")
    monkeypatch.setattr(sources, "openalex_works", lambda ids, email: {"W1": canon})
    monkeypatch.setattr(sources, "fill_abstracts", lambda *a, **k: 0)
    out = discover._canon_pass(_cfg(), SimpleNamespace(contact_email=""), _Flat(), head,
                               lambda m: None)
    assert out[0] is canon


# ── the methods cut and one work under two DOIs (2026-11-17) ─────────────────

def _scored(n, fam, rel=8.0):
    out = []
    for i in range(n):
        c = Candidate(title=f"{fam} paper {i}", doi=f"10.1/{fam}{i}", best_query=fam)
        c.relevance = rel
        out.append(c)
    return out


def _mcfg():
    return SimpleNamespace(ranking={"method": "llm"}, target_max=90,
                           gather_topics=["M1", "M2", "M3"])


def test_a_methods_list_is_five_a_family_whatever_the_target():
    # 1696: the top 90 by fit kept one M3 paper; 1698: listing all that passed sent 280 to fetch.
    ranked = _scored(80, "M2") + _scored(24, "M3") + _scored(10, "M1")
    short, *_ = discover._curate(_mcfg(), None, ranked, lambda m: None, use_zotero=False,
                                 methods=True)
    assert len(short) == 15
    assert [sum(c.best_query == f for c in short) for f in ("M1", "M2", "M3")] == [5, 5, 5]


def test_a_family_short_of_papers_gives_its_places_to_the_rest():
    ranked = _scored(20, "M2") + _scored(20, "M3") + _scored(2, "M1") + _scored(9, "M1", rel=2.0)
    short, *_ = discover._curate(_mcfg(), None, ranked, lambda m: None, use_zotero=False,
                                 methods=True)
    assert len(short) == 15 and sum(c.best_query == "M1" for c in short) == 2
    assert all(c.relevance >= 6 for c in short)


def test_a_methods_list_keeps_the_rank_order_so_canon_wins_ties():
    canon, plain = _scored(1, "M1")[0], _scored(6, "M1")
    canon.title = "Canon"
    short = discover._methods_list([canon] + plain, ["M1"], 5, 0.25)
    assert short[0] is canon and len(short) == 5


def test_preprints_are_capped_on_a_methods_list():
    pre = _scored(5, "M1")
    for c in pre:
        c.source, c.item_type = "arxiv", "preprint"
    short = discover._methods_list(pre + _scored(5, "M2"), ["M1", "M2"], 5, 0.25)
    assert sum(filters.is_arxiv(c) for c in short) <= 3


def test_a_literature_gather_still_cuts_at_its_target():
    cfg = SimpleNamespace(ranking={"method": "llm"}, target_max=90)
    short, *_ = discover._curate(cfg, None, _scored(120, "T"), lambda m: None,
                                 use_zotero=False)
    assert len(short) == 90


def _tib(doi, title, family):
    return Candidate(title=title, doi=doi, year=1988, venue="Biometrika",
                     authors=[sources.Author(family=family)])


def test_one_work_under_two_dois_is_listed_once():
    a = _tib("10.2307/2336593", "Variance Stabilization and the Bootstrap", "Tibshirani")
    b = _tib("10.1093/biomet/75.3.433", "Variance stabilization and the bootstrap", "TIBSHIRANI")
    b.abstract = "A method for variance stabilization."
    out = filters.dedupe([a, b])
    assert len(out) == 1 and out[0].abstract


def test_a_snowball_find_under_a_second_doi_is_not_added_again():
    a = _tib("10.2307/2336593", "Variance Stabilization and the Bootstrap", "Tibshirani")
    b = _tib("10.1093/biomet/75.3.433", "Variance stabilization and the bootstrap", "Tibshirani")
    cfg = SimpleNamespace(exclude_publishers=[], date_from=None, date_to=None,
                          include_preprints=False, include_news=False)
    assert discover._merge_new([b], [a], cfg) == []


def test_two_works_sharing_a_title_but_not_a_year_stay_apart():
    a = _tib("10.1/a", "The Bootstrap", "Efron")
    b = _tib("10.1/b", "The Bootstrap and Beyond", "Efron")
    c = Candidate(title="Variance stabilization and the bootstrap", doi="10.1/c", year=1990,
                  authors=[sources.Author(family="Tibshirani")])
    d = _tib("10.1/d", "Variance stabilization and the bootstrap", "Tibshirani")
    assert len(filters.dedupe([a, b, c, d])) == 4


# ── the family pick round (2026-11-17) ───────────────────────────────────────

class _Picker(_Flat):
    """Prefers any paper whose title says 'comparison', in every heat and in the final."""

    def __init__(self):
        self.prompts = []

    def worker_map(self, jobs, **kw):
        out = []
        for _, p in jobs:
            self.prompts.append(p)
            rows = [l for l in p.splitlines() if l.startswith("[")]
            good = [i + 1 for i, l in enumerate(rows) if "comparison" in l]
            rest = [i + 1 for i, l in enumerate(rows) if "comparison" not in l]
            out.append(json.dumps(good + rest))
        return out


def _famcfg():
    return SimpleNamespace(ranking={"method": "llm"}, gather_topics=["M1"], target_max=90)


def test_the_pick_round_puts_a_familys_most_citable_papers_first():
    # 1698: M1's top five by fit held the hippocampus and FASTA; the comparative review ranked lower.
    ranked = _scored(20, "M1")
    ranked[17].title = "A comparison of sequence dissimilarity measures"
    ranked[11].title = "Optimal matching: a comparison of costs"
    brain = _Picker()
    discover._family_pick(_famcfg(), brain, ranked, lambda m: None)
    short = discover._methods_list(ranked, ["M1"], 5, 0.25)
    assert {short[0].title, short[1].title} == {ranked[17].title, ranked[11].title}
    assert len(short) == 5
    assert len(brain.prompts) == 3 + 1          # 20 papers: heats of 8, 8, 4, then a final


def test_an_unreadable_final_keeps_the_rank_order():
    class _Mute(_Flat):
        def worker_map(self, jobs, **kw):
            return ["no idea"] * len(jobs)
    ranked = _scored(12, "M1")
    logs = []
    discover._family_pick(_famcfg(), _Mute(), ranked, logs.append)
    assert all(c.pick == 0 for c in ranked)
    assert discover._methods_list(ranked, ["M1"], 5, 0.25) == ranked[:5]
    assert any("unreadable" in m for m in logs)


def test_a_family_with_no_more_papers_than_places_skips_the_round():
    brain = _Picker()
    discover._family_pick(_famcfg(), brain, _scored(5, "M1"), lambda m: None)
    assert brain.prompts == []


def test_only_papers_that_passed_the_judge_enter_the_round():
    ranked = _scored(6, "M1") + _scored(6, "M1", rel=2.0)
    brain = _Picker()
    discover._family_pick(_famcfg(), brain, ranked, lambda m: None)
    assert all("M1 paper" in p for p in brain.prompts)
    assert sum(p.count("\n[") for p in brain.prompts[:1]) == 6


def test_parse_pick_reads_a_json_list_and_ignores_junk():
    assert discover._parse_pick("Here: [3, 1, 3, 9]", 4) == [2, 0]
    assert discover._parse_pick("2 then 1", 4) == [1, 0]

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

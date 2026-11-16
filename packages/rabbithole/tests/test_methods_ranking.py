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

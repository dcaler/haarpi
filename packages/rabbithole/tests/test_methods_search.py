"""A methods search looks for how a procedure is done, not for a topic.

DigiPros' first methods gather (2026-11-01) searched the project's subject and curated papers on
segregation and diffusion: the manifest's brief overwrote the methods prompt, the gather derived
a topic from that brief, and six leftover topic papers were swept into the methods corpus. A
methods search wants "X did this procedure in this way", the alternatives to it, and the work
that criticises each, wherever it was published.
"""

from __future__ import annotations

import types

import pytest
import yaml

from rabbithole import config, corpus_ledger as cl, discover, ranking, sources
from rabbithole.models import Candidate


@pytest.fixture
def project(tmp_path):
    (tmp_path / "haarpi.yaml").write_text(yaml.safe_dump(
        {"name": "P", "short_title": "P", "brief": "the project's subject matter"}))
    for d, f in (("litReview", "litrev.yaml"), ("methodsReview", "methodsreview.yaml")):
        (tmp_path / d).mkdir()
        (tmp_path / d / f).write_text(yaml.safe_dump(
            {"project_name": "P", "research_prompt": f"{d} prompt"}))
    return tmp_path


def test_the_brief_never_replaces_a_methods_reviews_prompt(project):
    assert config.load_project(project / "methodsReview").research_prompt == "methodsReview prompt"
    assert config.load_project(project / "litReview").research_prompt == \
        "the project's subject matter"


class _Brain:
    def __init__(self):
        self.calls = []

    def coordinator(self, prompt, sys, **k):
        self.calls.append((prompt, sys))
        if "audit" in sys:
            return "OK"
        if "ONE methodological family" in sys:
            return '["block bootstrap critique"]'
        return '["optimal matching substitution costs", "optimal matching critique"]'


def test_methods_queries_name_procedures_and_each_family_gets_its_own():
    cfg = types.SimpleNamespace(topic="how to carry out: OM; bootstrap", focus="",
                                domain_anchor="OM; bootstrap", exclude_topics="subject",
                                gather_topics=["Resampling dependent data: block bootstrap"])
    brain = _Brain()
    queries, origin = discover._generate_queries(brain, cfg, methods=True)
    assert cfg.topic not in queries                  # no raw-topic query
    assert "block bootstrap critique" in queries
    assert origin["block bootstrap critique"].startswith("Resampling")
    sys_prompts = [s for _, s in brain.calls]
    assert all("Global South" not in s for s in sys_prompts)
    assert any("Criticism carries as much weight" in s for s in sys_prompts)


def test_a_methods_gather_with_no_procedures_refuses_rather_than_searching_the_subject(project):
    assert discover.run(str(project / "methodsReview"), use_zotero=False) == 1


def test_the_methods_judge_scores_the_procedure_and_its_critics_not_the_subject():
    seen = {}

    class B:
        def worker_map(self, jobs, **k):
            seen["sys"] = jobs[0][0]
            return ["9"] * len(jobs)

    c = Candidate(title="Optimal matching: a critique", year=2010)
    ranking._llm_rerank([c], "t", "f", B(), 1, "optimal matching", "", methods=True)
    assert "Criticism weighs as much as the procedure" in seen["sys"]
    assert "irrelevant" in seen["sys"]


def test_the_critique_hop_follows_the_most_cited_critiques_forward(monkeypatch):
    crit = [Candidate(title=f"c{i}", year=2020, doi=f"10.1/c{i}", cited_by_count=i,
                      found_by=["chain:critique"]) for i in range(8)]
    plain = Candidate(title="application", year=2020, doi="10.1/app", cited_by_count=999)
    got = {}

    def fake(seeds, email, **k):
        got.update(seeds=seeds, **k)
        return []
    monkeypatch.setattr(sources, "openalex_snowball", fake)
    discover._critique_hop(crit + [plain], types.SimpleNamespace(contact_email=""), lambda m: None)
    assert got["seeds"][0] == "10.1/c7" and "10.1/app" not in got["seeds"]
    assert len(got["seeds"]) == 6 and got["critique"] and not got["refs"]


def _sync(project, monkeypatch, items, **kw):
    from rabbithole import zotero
    monkeypatch.setattr(zotero, "ZoteroClient", lambda gc: types.SimpleNamespace(
        collection_items=lambda coll: items))
    monkeypatch.setattr(zotero, "resolve_collection", lambda zc, cfg: "C")
    return cl.sync(config.project_paths(project / "methodsReview"), None, None, quiet=True, **kw)


def _items(*keys):
    return [{"data": {"key": k, "title": k, "itemType": "journalArticle"}} for k in keys]


def test_a_methods_gather_claims_only_what_it_found(project, monkeypatch):
    cl.add_purpose(project, "OLD", cl.LITERATURE)
    _sync(project, monkeypatch, _items("OLD", "FOUND", "STRAY"), own={"FOUND", "OLD"})
    rows = cl.load(project)
    assert rows["FOUND"].purpose == [cl.METHODS]
    assert rows["STRAY"].purpose == [cl.LITERATURE]
    assert set(rows["OLD"].purpose) == {cl.LITERATURE, cl.METHODS}


def test_collect_still_claims_what_you_add_for_the_review(project, monkeypatch):
    _sync(project, monkeypatch, _items("MINE"), claim_all=True)
    assert cl.load(project)["MINE"].purpose == [cl.METHODS]


# ── the methods report's shape ────────────────────────────────────────────────
from rabbithole import render, summarize  # noqa: E402


def _mcfg():
    return types.SimpleNamespace(
        topic="how to carry out: Sequence dissimilarity; Resampling", focus="",
        gather_topics=["Sequence dissimilarity: optimal matching cost debate",
                       "Resampling: block bootstrap"], project_name="P",
        brain=types.SimpleNamespace(coordinator_model="m", claude_model="c"))


def test_a_methods_review_has_one_fixed_section_per_family():
    secs = summarize.methods_sections(_mcfg())
    assert [s.heading for s in secs] == ["Sequence dissimilarity", "Resampling"]
    assert secs[0].claim == "optimal matching cost debate"


def test_each_section_is_drafted_in_four_parts_with_criticism_as_weighty_as_the_procedure():
    secs = summarize.methods_sections(_mcfg())
    seen = {}

    class B:
        def coordinator(self, prompt, sys, **k):
            seen.update(prompt=prompt, sys=sys)
            return "**The options.** x [@a]."
    summarize._draft_methods_section(B(), _mcfg(), secs, 0, {}, summarize.SYNTH_SYS
                                     + summarize.METHODS_SYS)
    for head, _ in summarize.METHODS_PARTS:
        assert f"**{head}.**" in seen["prompt"]
    assert "why it is not preferred" in seen["prompt"]
    assert "OVERRIDES" in seen["sys"] and "Criticism carries as much weight" in seen["sys"]


def test_a_section_missing_a_part_is_sent_back():
    text = "**The options.** a [@x].\n\n**Against each.** b [@y].\n\n**The choice.** c [@z]."
    missing = summarize.methods_parts_guard(text)
    assert [f.kind for f in missing] == ["methods-part"] and "For the SI" in missing[0].imperative
    assert summarize.methods_parts_guard(text + "\n\n**For the SI.** d [@x].") == []


def test_a_methods_review_mints_a_methodsreview_not_a_litreview(project, monkeypatch):
    monkeypatch.setattr(render, "pandoc_convert", lambda *a, **k: False)
    paths = config.project_paths(project / "methodsReview").ensure()
    md, _ = render.write_review(_mcfg(), paths, "ollama", "A claim [@k].", "", [], [])
    assert md.name.endswith("_P_methodsreview_ra.md")
    assert md.read_text().startswith("# Methods Review: how to carry out")
    assert "## Narrative Review" in md.read_text()     # graft and docxio split on it
    from rabbithole import steering
    assert steering._draft_reviews(str(project / "methodsReview")) == [md]


def test_a_methods_ask_gets_a_query_for_each_procedure_it_names(monkeypatch):
    """Four slots left most of DigiPros' M4 list unsearched (2026-11-16)."""
    from types import SimpleNamespace
    from rabbithole import discover

    class _Brain:
        def coordinator(self, prompt, system, num_ctx=None):
            return '["iid bootstrap dependent data", "moving block bootstrap", ' \
                   '"stationary bootstrap", "subsampling time series", ' \
                   '"m out of n bootstrap", "block length selection", ' \
                   '"bootstrap short time series", "block bootstrap simulation comparison"]'

    cfg = SimpleNamespace(exclude_topics="", topic="t")
    qs = discover._topic_queries(_Brain(), cfg, "Resampling: iid vs block ...", methods=True)
    assert len(qs) == 8
    assert len(discover._topic_queries(_Brain(), cfg, "ask", methods=False)) == 4


class _Stop(Exception):
    pass


def _gather_until_queries(monkeypatch, review_dir):
    seen = {}

    def stop(brain, cfg, methods=False):
        seen["preprints"] = cfg.include_preprints
        raise _Stop

    monkeypatch.setattr(discover, "_make_gather_brain",
                        lambda cfg, gc: types.SimpleNamespace(backend="ollama"))
    monkeypatch.setattr(discover, "_generate_queries", stop)
    with pytest.raises(_Stop):
        discover.run(str(review_dir), use_zotero=False)
    return seen["preprints"]


def test_a_methods_gather_always_takes_preprints(project, monkeypatch):
    """A working paper can carry a new procedure the methods review must acknowledge even when
    it is not adopted, so preprints are in whatever the config says (Cale, 2026-11-16)."""
    f = project / "methodsReview" / "methodsreview.yaml"
    d = yaml.safe_load(f.read_text())
    d.update(gather_topics=["Resampling: block bootstrap"], include_preprints=False)
    f.write_text(yaml.safe_dump(d))
    assert _gather_until_queries(monkeypatch, project / "methodsReview") is True


def test_a_literature_gather_keeps_its_own_preprint_setting(project, monkeypatch):
    f = project / "litReview" / "litrev.yaml"
    d = yaml.safe_load(f.read_text())
    d.update(topic="t", include_preprints=False)
    f.write_text(yaml.safe_dump(d))
    assert _gather_until_queries(monkeypatch, project / "litReview") is False


# ── an ask whose query expansion comes back empty (DigiPros M1, 2026-11-17) ──────────────

class _Flaky:
    """Replies with prose the first time, a JSON list the second."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), 0

    def coordinator(self, prompt, sys, **k):
        self.calls += 1
        return self.replies.pop(0) if self.replies else "no list here"


_M1 = ("Sequence dissimilarity for event/state sequences: optimal matching and its "
       "substitution/indel cost debate (theory-driven vs data-driven costs); alternatives "
       "(e.g. subsequence-, timing- and duration-sensitive measures, dynamic time warping).")


def test_an_empty_expansion_is_retried_once():
    b = _Flaky(["Here are some ideas.", '["optimal matching costs", "dynamic time warping"]'])
    cfg = types.SimpleNamespace(exclude_topics="", topic="t")
    assert discover._topic_queries(b, cfg, _M1, methods=True) == [
        "optimal matching costs", "dynamic time warping"]
    assert b.calls == 2


def test_a_methods_ask_with_no_queries_searches_its_procedures_and_says_so(capsys):
    cfg = types.SimpleNamespace(exclude_topics="", topic="t")
    qs = discover._topic_queries(_Flaky([]), cfg, _M1, methods=True)
    assert "dynamic time warping" in qs and "theory-driven vs data-driven costs" in qs
    assert _M1 not in qs and all(len(q.split()) <= 8 for q in qs)
    assert "no queries came back" in capsys.readouterr().err


def test_a_literature_ask_with_no_queries_is_still_searched_verbatim():
    cfg = types.SimpleNamespace(exclude_topics="", topic="t")
    ask = "households draw down savings in recessions"
    assert discover._topic_queries(_Flaky([]), cfg, ask, methods=False) == [ask]

"""A methods review's gate: claims grounded as a literature review's are, then tagged by role
and set out as one decision table per family (2026-11-20, HAARPi/PLAN_methods_table_gate.html).

Runs the whole chain on the two-paper project of test_ground with a fake model: the families
(from the review's asks) stand in for the topics, roles tag each confirmed claim, and the table
groups them into options whose cells cite claim ids. No GPU.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

from rabbithole import cards as C
from rabbithole import gate as RG
from rabbithole import ground as G
from rabbithole import methods_table as MT

_spec = importlib.util.spec_from_file_location("tg", Path(__file__).with_name("test_ground.py"))
tg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tg)

YAML = """project_name: Proj
topic: how to carry out the methods
gather_topics:
- 'Grant schemes: how public grants are allocated and evaluated.'
- 'Partnering: how firms choose and run partnerships.'
- 'Hierarchical resampling: two-stage bootstrap; nested variance components.'
"""


class MethodsBrain(tg.FakeBrain):
    """test_ground's careful verifier, plus a role tagger and a table builder."""
    calls: list = []

    def coordinator(self, prompt: str, system: str = "", think: bool = True, num_ctx: int = 16384) -> str:
        if system == MT.ROLE_SYS:
            self.calls.append("roles")
            out = {}
            for j, fams, text in re.findall(r"^C(\d+)\. \(families: ([^)]*)\) (.*)$", prompt, re.M):
                low = text.lower()
                role = ("criticises" if "larger firms" in low else "property" if ("increase" in low or "raises" in low)
                        else "proposes" if "partner" in low else "none")
                opt = "partnerships" if "partner" in low else "grants"
                tags = [{"family": f.strip(), "role": role, "option": opt, "condition": ""} for f in fams.split(",")]
                tags.append({"family": "M9", "role": "property", "option": "x"})      # not listed: dropped
                tags.append({"family": fams.split(",")[0].strip(), "role": "praises", "option": "x"})  # dup: dropped
                out[f"C{j}"] = tags
            return json.dumps(out)
        if system == MT.TABLE_SYS:
            self.calls.append("table")
            items = re.findall(r"^C(\d+)\. \[(\w+)\] ([^:(]+)", prompt, re.M)
            col = {role: c for c, role, _ in MT.COLS}
            by: dict[str, dict] = {}
            for j, role, opt in items:
                o = by.setdefault(opt.strip(), {"option": opt.strip(),
                                                **{c: {"text": "", "ids": []} for c, _, _ in MT.COLS}})
                o[col[role]]["ids"].append(int(j))
                o[col[role]]["text"] = "it favours larger firms" if role == "criticises" else f"{role} text"
            rows = list(by.values())
            if rows:
                rows[0]["when"]["ids"].append(99)                     # out of range: dropped
                rows[0]["fixes"] = {"text": "too big to say", "ids": []}   # a phrase with no claim: dropped
                rows[0]["software"] = {"text": "Stata", "ids": [1]}   # claim 1 is not a software claim: dropped
            rows.append({"option": "imagined option", "problems": {"text": "made up", "ids": []}})
            return json.dumps({"options": rows, "open": "short sequences"})
        return super().coordinator(prompt, system, think, num_ctx)


@pytest.fixture
def mrun(tmp_path, monkeypatch):
    cfg = C.CardsConfig(dir=tmp_path / "cards")
    rev = tmp_path / "Proj" / "methodsReview"
    (rev / "work").mkdir(parents=True)
    (rev / "methodsreview.yaml").write_text(YAML)
    MethodsBrain.calls = []
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: MethodsBrain())
    r = G.Run(rev, cfg)
    for ck, (label, title, authors, text) in tg.PAPERS.items():
        cd = r.card(ck)
        cd.write_text(text)
        cd.write_meta({"citekey": ck, "label": label, "title": title, "authors": authors, "abstract": "",
                       "pdf": f"zotero://open-pdf/library/items/{ck.upper()}", "text_version": 3})
    r.dump("papers", {"citekeys": sorted(tg.PAPERS), "skipped": []})
    tg._all_steps(r)
    return r


def test_the_families_are_the_topics_of_a_methods_review(mrun):
    assert MT.is_methods(mrun.project)
    store = mrun.load("topics")
    assert store["topics"] == ["Grant schemes", "Partnering", "Hierarchical resampling"]
    assert store["scores"]["alpha2020#1"] == [3, 1, 1]          # grants: central to M1 only


def test_roles_tag_each_claim_in_its_families_only_and_are_kept(mrun, monkeypatch):
    store = MT.roles(mrun.project, cfg=mrun.cfg)
    tags = store["claims"]
    assert tags["alpha2020#1"] == [{"family": 0, "role": "property", "option": "grants", "condition": ""}]
    assert tags["alpha2020#3"][0]["role"] == "criticises"        # larger firms get more money
    assert all(t["family"] in (0, 1) for ts in tags.values() for t in ts)   # M9 and the dup dropped

    class NoCalls:
        def coordinator(self, *a, **k):
            raise AssertionError("tagged again with nothing changed")
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: NoCalls())
    MT.roles(mrun.project, cfg=mrun.cfg)


def test_a_table_cites_only_claims_and_an_empty_family_costs_no_call(mrun):
    MT.roles(mrun.project, cfg=mrun.cfg)
    MethodsBrain.calls = []
    out = MT.table(mrun.project, cfg=mrun.cfg)
    assert MethodsBrain.calls.count("table") == 2                  # M3 has no tagged claim: no call
    m1, m2, m3 = out["families"]
    assert m3["options"] == [] and m3["claims"] == 0 and MT.thin(m3)
    V = RG.verdicts(mrun)
    for f in (m1, m2):
        for o in f["options"]:
            ids = [cid for c, _, _ in MT.COLS for cid in o[c]["ids"]]
            assert ids and all(cid in V and V[cid]["confirmed"] for cid in ids)
            for c, _, _ in MT.COLS:
                assert bool(o[c]["text"]) == bool(o[c]["ids"])     # a phrase only over claims
    assert not any(o["option"] == "imagined option" for f in out["families"] for o in f["options"])
    grants = next(o for o in m1["options"] if o["option"] == "grants")
    assert grants["problems"] == {"text": "it favours larger firms", "ids": ["alpha2020#3"]}
    assert grants["software"]["ids"] == [] and grants["fixes"]["text"] == ""


def test_two_role_runs_are_compared_pair_by_pair():
    a = {"claims": {"x#1": [{"family": 0, "role": "property", "option": "Block bootstrap"}],
                    "x#2": [{"family": 0, "role": "criticises", "option": "iid"}],
                    "x#3": [{"family": 1, "role": "none", "option": ""}]}}
    b = {"claims": {"x#1": [{"family": 0, "role": "property", "option": "block  bootstrap"}],
                    "x#2": [{"family": 0, "role": "answers", "option": "iid"}],
                    "x#4": [{"family": 1, "role": "proposes", "option": "BCa"}]}}
    ag = MT.agreement(a, b)
    assert ag["pairs"] == 2 and ag["same_role"] == 1 and ag["same_option"] == 1
    assert ag["only_first"] == 1 and ag["only_second"] == 1 and ag["same_role_share"] == 0.5


def test_the_methods_gate_opens_with_the_tables_and_releases_them(mrun, tmp_path):
    with pytest.raises(SystemExit, match="tables"):
        RG.build(mrun.project, cfg=mrun.cfg, short="Proj")
    MT.roles(mrun.project, cfg=mrun.cfg)
    MT.table(mrun.project, cfg=mrun.cfg)
    fp = RG.build(mrun.project, cfg=mrun.cfg, short="Proj")
    assert fp.name.endswith("_Proj_methodsreview_gate_ra.html")
    page = fp.read_text()
    assert page.index("<h2>The map") < page.index("<h2>Coverage") < page.index("2 · What is missing") \
        < page.index("<h2>The tables") and "ramus design session" in page
    assert "Nothing in the corpus fills this table" in page and "M3. Hierarchical resampling" in page
    assert "title='nothing in the corpus'>—</td>" in page          # an empty cell says so, briefly
    assert page.index("table class='dt sum'") < page.index("id='fam-M1'")   # the summary leads
    assert page.count("Alpha, 2020 ·") <= 3                      # one chip a paper, not one a claim
    assert "<details class=chip><summary><a class=pl href=" in page    # the author opens the PDF
    assert "<span class=mut> · <a class=pl href=" in page                # and in the topic lists
    gate = mrun.load("gate")
    assert gate["answers"].endswith("_methodsreview_gate_ra_DCR.json")
    ans = tmp_path / gate["answers"]
    a = {f"{q}|{i}": "yes" for i in gate["sample"] for q in ("says", "own")}
    ans.write_text(json.dumps({"gate": "pass", "sample": gate["sample"], "answers": a}))
    RG.release(mrun.project, ans, tmp_path / "rel.claims.json", cfg=mrun.cfg)
    blob = json.loads((tmp_path / "rel.claims.json").read_text())
    assert [f["label"] for f in blob["tables"]] == ["M1", "M2", "M3"]


def test_the_sample_is_drawn_toward_what_the_tables_cite():
    conf = [{"id": f"p{i}#1", "paper": f"p{i}", "claim": "a plain claim"} for i in range(40)]
    prefer = {f"p{i}#1" for i in range(5)}
    hits = sum(len({r["id"] for r in RG.pick_sample(conf, s, n=5, prefer=prefer)} & prefer) for s in range(40))
    base = sum(len({r["id"] for r in RG.pick_sample(conf, s, n=5)} & prefer) for s in range(40))
    assert hits > 2 * base


def test_a_literature_review_is_unchanged_by_any_of_this(tmp_path):
    lit = tmp_path / "P" / "litReview"
    lit.mkdir(parents=True)
    (lit / "litrev.yaml").write_text("project_name: P\ntopic: t\ntopics:\n- name: A\n")
    assert not MT.is_methods(lit)
    T, _, _ = G.topic_listing(lit)
    assert [t.name for t in T] == ["A"]
    assert RG.page_name("P", "261120") == "261120_P_litreview_gate_ra.html"


# ── options: claims extracted for the families ──────────────────────────────────

OPTS = {"alpha2020": [
    {"family": "M1", "option": "grants", "facet": "problem",
     "claim": "Larger firms receive more public money than small firms in every region observed.",
     "quotes": [{"text": "Larger firms receive more public money than small firms in every region we observe", "page": 2}]},
    {"family": "M9", "option": "x", "facet": "what", "claim": "not a family", "quotes": []},
    {"family": "M2", "option": "partnering", "facet": "opinion", "claim": "not a facet", "quotes": []}]}


def test_options_are_read_per_paper_kept_on_the_card_under_the_families_and_tagged(mrun, monkeypatch):
    class OptBrain(MethodsBrain):
        def coordinator(self, prompt, system="", think=True, num_ctx=16384):
            if system == MT.OPTIONS_SYS:
                ck = "alpha2020" if "Alpha" in prompt else "beta2021"
                return json.dumps({"items": OPTS.get(ck, [])})
            return super().coordinator(prompt, system, think, num_ctx)
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: OptBrain())
    got = MT.options(mrun.project, cfg=mrun.cfg)
    assert got["items"] == 1                                    # M9 and a facet not listed: dropped
    sig = mrun.extra
    cd = mrun.card("alpha2020")
    [c] = cd.meta()["extra_claims"][sig]
    assert c["id"] == f"alpha2020#{sig}.1" and c["facet"] == "problem" and c["family"] == 0
    assert c["id"] in [x["id"] for x in cd.claims()]            # this review's run sees it
    assert c["id"] not in [x["id"] for x in C.card(mrun.cfg, "alpha2020").claims()]   # no other run does
    MT.options(mrun.project, cfg=mrun.cfg)                      # read once: no second call
    tg._all_steps(mrun)                                         # verified like any claim
    assert c["verbatim"]
    V = RG.verdicts(mrun)
    assert c["id"] in V                                         # it went through every check
    if V[c["id"]]["confirmed"]:
        store = MT.roles(mrun.project, cfg=mrun.cfg)
        assert store["claims"][c["id"]] == [{"family": 0, "role": "criticises", "option": "grants",
                                             "condition": "", "given": True}]


def test_a_methods_review_keeps_its_own_verdicts(mrun):
    lit = C.card(mrun.cfg, "alpha2020")
    meth = mrun.card("alpha2020")
    assert meth.extra and meth._step_fp("verdict", None).name == f"verdict_x{meth.extra}.json"
    assert lit._step_fp("verdict", None).name == "verdict.json"


def test_options_read_the_reply_in_any_shape_and_retry_a_paper_that_gave_nothing(mrun, monkeypatch):
    item = OPTS["alpha2020"][0]
    shapes = iter([
        "I could not do this.", "I could not do this.",        # no JSON, twice (ask's own retry)
        json.dumps({"M1: Grants and the like": [{k: v for k, v in item.items() if k != "family"}]}),
    ])
    calls = []

    class OptBrain(MethodsBrain):
        def coordinator(self, prompt, system="", think=True, num_ctx=16384):
            if system == MT.OPTIONS_SYS:
                ck = "alpha2020" if "Alpha" in prompt else "beta2021"
                calls.append(ck)
                if ck == "beta2021":
                    return json.dumps({"items": []})                               # nothing to say
                return next(shapes, "still nothing")
            return super().coordinator(prompt, system, think, num_ctx)
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: OptBrain())
    first = MT.options(mrun.project, cfg=mrun.cfg)
    assert first["failed"] == ["alpha2020"]
    raw = mrun.dir / "options_raw" / "alpha2020.txt"
    assert "I could not do this." in raw.read_text()
    assert sig_of(mrun, "alpha2020", "extra_by") is None                # not marked as read
    assert sig_of(mrun, "beta2021", "extra_none") is True                # an empty list is an answer
    calls.clear()
    second = MT.options(mrun.project, cfg=mrun.cfg)
    assert calls.count("alpha2020") >= 1 and "beta2021" not in calls
    assert second["failed"] == [] and second["items"] == 1
    [c] = mrun.card("alpha2020").meta()["extra_claims"][mrun.extra]
    assert c["family"] == 0 and c["facet"] == "problem"


def sig_of(run, ck, key):
    return (run.card(ck).meta().get(key) or {}).get(run.extra)


def test_option_families_and_facets_are_read_loosely():
    names = ["Sequence dissimilarity", "Clustering sequences"]
    assert MT._family("M2: Clustering sequences", names) == 1
    assert MT._family("M1.", names) == 0 and MT._family("2", names) == 1
    assert MT._family("clustering sequences", names) == 1 and MT._family("bootstrap", names) == -1
    assert MT._facet("What it is") == "what" and MT._facet("Works when") == "when"
    assert MT._facet("Problems") == "problem" and MT._facet("opinion") == ""
    nested = {"families": [{"family": "M2", "items": [{"claim": "c", "option": "o", "facet": "fix"}]}]}
    assert MT._candidates(nested) == [{"claim": "c", "option": "o", "facet": "fix", "family": "M2"}]


def test_items_written_as_objects_one_after_another_are_all_read():
    raw = 'Here are the items:\n{"family": "M1", "claim": "a"}\n{"family": "M2", "claim": "b"},\n```json\n{"family": "M1", "claim": "c"}\n```'
    assert [c["claim"] for c in MT._candidates(MT._json_values(raw))] == ["a", "b", "c"]
    assert MT._json_values("no json { here") == []


def test_a_re_read_numbers_its_items_afresh_and_every_reply_is_kept(mrun, monkeypatch):
    item = OPTS["alpha2020"][0]
    second = {**item, "claim": "Larger firms receive more public money than small firms everywhere."}
    replies = iter([json.dumps(item), json.dumps(item) + "\n" + json.dumps(second)])

    class OptBrain(MethodsBrain):
        def coordinator(self, prompt, system="", think=True, num_ctx=16384):
            if system == MT.OPTIONS_SYS:
                return next(replies) if "Alpha" in prompt else json.dumps({"items": []})
            return super().coordinator(prompt, system, think, num_ctx)
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: OptBrain())
    MT.options(mrun.project, cfg=mrun.cfg)
    sig = mrun.extra
    cd = mrun.card("alpha2020")
    assert [c["id"] for c in cd.meta()["extra_claims"][sig]] == [f"alpha2020#{sig}.1"]
    assert (mrun.dir / "options_raw" / "alpha2020.txt").exists()        # kept though it gave items
    meta = cd.meta()
    meta["extra_by"].pop(sig)                                           # marked for a re-read
    cd.write_meta(meta)
    MT.options(mrun.project, cfg=mrun.cfg)
    ids = [c["id"] for c in cd.meta()["extra_claims"][sig]]
    assert ids == [f"alpha2020#{sig}.2", f"alpha2020#{sig}.3"]           # no id reused


def test_own_skips_a_located_item_whose_claim_was_replaced(mrun):
    tg._all_steps(mrun)
    cd = mrun.card("alpha2020")
    loc = cd.step("located")
    some = next(iter(loc.get("own_items") or {}))
    loc["own_items"]["alpha2020#gone.1"] = loc["own_items"][some]       # a replaced item's passage
    cd.write_step("located", loc)
    for m in mrun.cfg.verifiers:
        G.own(mrun.project, m, cfg=mrun.cfg)                             # no StopIteration


def test_an_options_reply_with_a_stray_comma_keeps_every_item():
    raw = '{"items": [\n{"family": "M1", "claim": "a"},\n{"family": "M2", "claim": "b"},\n]}'
    assert [c["claim"] for c in MT._candidates(MT._json_values(raw))] == ["a", "b"]

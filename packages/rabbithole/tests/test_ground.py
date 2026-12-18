"""Claim grounding, end to end on a two-paper project with a fake model (2026-11-13).

The fake answers the way a careful verifier would: a claim is supported only where its words
are on the pages shown. So real claims pass every check, the planted canaries (a flipped
direction, a changed number, another paper's claim or setting) fail, and the steps, the card
store and the close are tested without a GPU. The port itself was checked against bench FP's
saved answers: close reproduces 395 of 896 confirmed on 153 of 191 papers, stage by stage.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

import pytest

from rabbithole import canaries as K
from rabbithole import cards as C
from rabbithole import ground as G
from rabbithole import facts as F
from rabbithole import ground_prompts as P

PAPERS = {
    "alpha2020": ("Alpha, 2020", "Grants and survival", ["Ann Alpha"],
                  "[p.1]\nIntroduction\nWe study young firms. Public grants increase the survival of young firms "
                  "in the clean energy sector by 12 percent over five years. Smith (2006) found that venture "
                  "capital lowers the failure rate of software start-ups in large cities.\n\n[p.2]\nResults\n"
                  "Firms with partners grow faster than firms without partners in the solar industry. "
                  "Larger firms receive more public money than small firms in every region we observe. "
                  + "Further detail about the sample is reported in the appendix tables here. " * 40),
    "beta2021": ("Beta, 2021", "Partners and learning", ["Bo Beta"],
                 "[p.1]\nIntroduction\nWe study learning. Capability building raises the patent output of "
                 "manufacturing firms in northern Italy by 30 percent. Jones (2010) found that public "
                 "procurement increases the demand for new products in the defence sector.\n\n[p.2]\n"
                 "Results\nPartnerships with universities improve product quality in the biotech sector. "
                 "Higher export shares are associated with faster learning in small open economies. "
                 + "Robustness checks are described at length in the online supplement. " * 40),
}
CLAIMS = {
    "alpha2020": ["Public grants increase the survival of young firms in the clean energy sector by 12 percent over five years.",
                  "Firms with partners grow faster than firms without partners in the solar industry.",
                  "Larger firms receive more public money than small firms in every region we observe."],
    "beta2021": ["Capability building raises the patent output of manufacturing firms in northern Italy by 30 percent.",
                 "Partnerships with universities improve product quality in the biotech sector.",
                 "Higher export shares are associated with faster learning in small open economies."],
}


def _norm(t: str) -> str:
    return " ".join(re.sub(r"[^\w%]+", " ", t.lower()).split())


def _section(prompt: str, head: str, nxt: str | None) -> str:
    a = prompt.index(head) + len(head)
    return prompt[a:prompt.index(nxt, a)] if nxt else prompt[a:]


class FakeBrain:
    """Supports a claim only where its words are on the pages or passages it is shown."""
    scored: list = []

    def coordinator(self, prompt: str, system: str = "", think: bool = True, num_ctx: int = 16384) -> str:
        if system == P.KIND_SYS:
            return json.dumps({"kind": "empirical", "reason": "own data"})
        if system.startswith(P.CARD_SYS[:40]):
            ck = next(k for k, v in PAPERS.items() if f"PAPER: {v[0]}" in prompt)
            return json.dumps({"count": 3, "contributions": [
                {"claim": c, "quotes": [{"text": c.rstrip("."), "page": 1 + (i > 0)}]}
                for i, c in enumerate(CLAIMS[ck])]})
        if system == P.REREAD_SYS:
            claim = re.search(r"claim: (.*)", prompt).group(1)
            ok = _norm(claim) in _norm(_section(prompt, "PAGES", None))
            return json.dumps({"supported": "yes" if ok else "no", "scope": "matches" if ok else "overreaches",
                               "span": claim.rstrip(".") if ok else "", "reason": "fake"})
        if system == P.CONFIRM_SYS:
            claim = _section(prompt, "CLAIM\n", "\n\nPASSAGES")
            ok = _norm(claim) in _norm(_section(prompt, "PASSAGES", None))
            return json.dumps({"says": "yes" if ok else "no", "direction": "same" if ok else "opposite",
                               "numbers": "agree", "reason": "fake"})
        if system in (P.OWN_SYS_REVIEW, P.OWN_SYS_NOT_REVIEW):
            claim = _section(prompt, "CLAIM\n", "\n\nPASSAGES")
            cited = f"found that {_norm(claim)}" in _norm(_section(prompt, "PASSAGES", None))
            return json.dumps({"own_finding": "no" if cited else "yes", "role": "" if cited else "finding",
                               "source": "Smith 2006" if cited else "", "reason": "fake"})
        if system == F._SCORE_SYS:
            n = int(re.search(r"\[(\d+) scores", prompt).group(1))
            rows = re.findall(r"^F(\d+)\. (.*)$", prompt, re.M)
            self.scored.append(prompt)
            # "Grants" (T1) is central to a claim about grants or money, "Partners" (T2) to one
            # about partners; anything else is background
            return json.dumps({f"F{j}": [3 if ("grant" in c.lower() or "money" in c.lower()) and t == 0
                                         else 3 if "partner" in c.lower() and t == 1 else 1
                                         for t in range(n)] for j, c in rows})
        raise AssertionError(f"unexpected prompt: {system[:60]}")


@pytest.fixture
def run(tmp_path, monkeypatch):
    cfg = C.CardsConfig(dir=tmp_path / "cards")
    proj = tmp_path / "Proj"
    (proj / "litReview" / "work").mkdir(parents=True)
    (proj / "litReview" / "litrev.yaml").write_text(
        "project_name: Proj\ntopic: firms\ntopics:\n- name: Grants\n  serves: [1]\n- name: Partners\n  serves: [1]\n")
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: FakeBrain())
    r = G.Run(proj, cfg)
    for ck, (label, title, authors, text) in PAPERS.items():
        cd = r.card(ck)
        cd.write_text(text)
        cd.write_meta({"citekey": ck, "label": label, "title": title, "authors": authors, "abstract": "",
                       "pdf": f"zotero://open-pdf/library/items/{ck.upper()}", "text_version": 3})
    r.dump("papers", {"citekeys": sorted(PAPERS), "skipped": []})
    return r


def _all_steps(r: G.Run) -> dict:
    d = r.project
    for m in r.cfg.kind_models:
        G.kind(d, m, cfg=r.cfg)
    G.extract(d, cfg=r.cfg)
    G.plant(d, cfg=r.cfg)
    for m in r.cfg.verifiers:
        G.reread(d, m, cfg=r.cfg)
    G.locate(d, cfg=r.cfg)
    for m in r.cfg.verifiers:
        G.confirm(d, m, cfg=r.cfg)
        G.own(d, m, cfg=r.cfg)
    s = G.close(d, cfg=r.cfg)
    G.topics(d, cfg=r.cfg)
    return s


def test_every_real_claim_passes_and_no_canary_slips(run):
    s = _all_steps(run)
    assert s["claims"] == 6 and s["confirmed"] == 6 and s["papers_with_a_confirmed_claim"] == 2
    assert s["holds"] == [] and s["roles"] == {"finding": 6} and "flagged_for_the_gate" not in s
    planted = {chk: sum(v["planted"] for v in per.values()) for chk, per in s["canaries"].items()}
    assert planted["step 2"] >= 4 and planted["step 4"] >= 4 and planted["step 2b"] == 2
    assert all(v["slipped"] == 0 for per in s["canaries"].values() for v in per.values())


def test_a_card_holds_its_claims_and_verdicts_in_the_paper_words(run):
    _all_steps(run)
    cd = run.card("alpha2020")
    v = cd.step("verdict")["claims"]["alpha2020#1"]
    assert v["confirmed"] and v["role"] == "finding"
    assert v["passages"][0]["text"].startswith("Public grants increase the survival")
    assert set(p.name for p in cd.dir.iterdir()) >= {
        "card.json", "text.txt", "located.json", "verdict.json",
        "reread_gemma4_31b-it-q4_K_M.json", "reread_gpt-oss_20b.json",
        "confirm_gemma4_31b-it-q4_K_M.json", "own_gpt-oss_20b.json"}


def test_a_second_run_reuses_the_cards_and_asks_nothing(run, monkeypatch):
    _all_steps(run)

    class NoCalls:
        def coordinator(self, *a, **k):
            raise AssertionError("a carded paper was asked again")
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: NoCalls())
    d = run.project
    for m in run.cfg.kind_models:
        G.kind(d, m, cfg=run.cfg)
    G.extract(d, cfg=run.cfg)
    for m in run.cfg.verifiers:
        G.reread(d, m, cfg=run.cfg)
        G.confirm(d, m, cfg=run.cfg)
        G.own(d, m, cfg=run.cfg)


def test_a_verifier_that_passes_everything_lets_canaries_slip_and_holds_the_release(run, monkeypatch):
    class Gullible(FakeBrain):
        def coordinator(self, prompt, system="", think=True, num_ctx=16384):
            if system == P.REREAD_SYS:
                claim = re.search(r"claim: (.*)", prompt).group(1)
                return json.dumps({"supported": "yes", "scope": "matches", "span": claim})
            return super().coordinator(prompt, system, think, num_ctx)
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: Gullible())
    s = _all_steps(run)
    per = s["canaries"]["step 2"]
    assert sum(v["slipped"] for v in per.values()) == sum(v["planted"] for v in per.values())
    assert s["holds"] and all(h.startswith("step 2: ") for h in s["holds"])


def test_canaries_are_made_by_code_and_the_same_each_time():
    claims = [{"id": f"{ck}#{i + 1}", "paper": ck, "claim": c} for ck, cs in CLAIMS.items()
              for i, c in enumerate(cs)]
    a = K.plant(K.STEP2_KINDS, claims, 8, "S2")
    assert a == K.plant(K.STEP2_KINDS, claims, 8, "S2")
    kinds = {c["canary"] for c in a}
    assert {"direction", "number", "setting", "foreign"} <= kinds
    num = K.mutate(claims[0], "number", claims[3:])
    assert "25 percent" in num["claim"]                       # 12 → 2·12+1
    d = K.mutate(claims[0], "direction", [])
    assert d["claim"].startswith("Public grants decrease")
    st = K.mutate(claims[0], "setting", claims[3:])
    assert st["claim"].endswith(f", in {st['setting']}.") and st["setting"] != "the clean energy sector"


def test_a_kind_holds_only_when_even_its_low_bound_is_above_one_in_ten():
    lo, hi = K.wilson(2, 18)                                  # FirmPathways' step-2 direction slips
    assert lo < K.HOLD_RATE < hi
    s = K.slips({f"c{i}": "direction" for i in range(18)}, {"c0", "c1"})
    assert s["direction"] == {"planted": 18, "slipped": 2, "low": round(lo, 3), "high": round(hi, 3),
                              "holds": False}
    assert K.slips({f"c{i}": "number" for i in range(10)}, {f"c{i}" for i in range(6)})["number"]["holds"]



# ── topic scores (2026-11-13) ─────────────────────────────────────────────────────

def test_each_confirmed_claim_is_scored_against_each_topic_one_call_a_paper(run):
    FakeBrain.scored = []
    _all_steps(run)
    store = run.load("topics")
    assert len(FakeBrain.scored) == 2 and store["topics"] == ["Grants", "Partners"]
    assert store["scores"]["alpha2020#1"] == [3, 1]          # grants
    assert store["scores"]["alpha2020#2"] == [1, 3]          # partners
    assert store["scores"]["alpha2020#3"] == [3, 1]          # public money


def test_scores_are_kept_until_the_topics_change(run, monkeypatch):
    _all_steps(run)

    class NoCalls:
        def coordinator(self, *a, **k):
            raise AssertionError("scored again with the topics unchanged")
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: NoCalls())
    G.topics(run.project, cfg=run.cfg)
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: FakeBrain())
    fp = run.project / "litReview" / "litrev.yaml"
    fp.write_text(fp.read_text() + "- name: Learning\n  serves: [1]\n")
    FakeBrain.scored = []
    G.topics(run.project, cfg=run.cfg)
    assert len(FakeBrain.scored) == 2 and len(run.load("topics")["scores"]["beta2021#1"]) == 3


def test_papers_are_placed_by_their_claims_and_the_release_carries_each_claims_scores(run, tmp_path):
    from rabbithole import gate as RG
    _all_steps(run)
    V = RG.verdicts(run)
    _, scores = RG.claim_scores(run)
    placed = RG.placement(RG._per_paper(V, scores), 2)
    assert placed["alpha2020"] == [0, 1] and placed["beta2021"] == [1]   # beta: only partners is central
    RG.build(run.project, cfg=run.cfg, short="Proj")
    gate = run.load("gate")
    ans = tmp_path / gate["answers"]
    a = {f"{q}|{i}": "yes" for i in gate["sample"] for q in ("says", "own")}
    ans.write_text(json.dumps({"gate": "pass", "sample": gate["sample"], "answers": a}))
    RG.release(run.project, ans, tmp_path / "rel.claims.json", cfg=run.cfg)
    blob = json.loads((tmp_path / "rel.claims.json").read_text())
    by = {c["id"]: c for c in blob["claims"]}
    assert by["alpha2020#2"]["scores"] == [1, 3] and by["alpha2020#1"]["scores"] == [3, 1]
    assert [t["name"] for t in blob["topics"]] == ["Grants", "Partners"] and "scores_from" not in blob


def test_the_gate_waits_for_the_scores(run):
    from rabbithole import gate as RG
    _all_steps(run)
    run.file("topics").unlink()
    with pytest.raises(SystemExit, match="cards topics"):
        RG.build(run.project, cfg=run.cfg)


def test_a_judged_claim_is_never_sampled_again_and_one_judged_wrong_stays_out(run, tmp_path, monkeypatch):
    from rabbithole import gate as RG
    monkeypatch.setattr(RG, "SAMPLE", 3)
    monkeypatch.setattr(RG, "pick_sample", lambda conf, seed, n=3, per_paper=2:
                        sorted(conf, key=lambda r: r["id"])[:n])
    _all_steps(run)
    RG.build(run.project, cfg=run.cfg, short="Proj")
    first = run.load("gate")["sample"]
    ans = tmp_path / "a.json"
    a = {f"says|{i}": "yes" for i in first} | {f"own|{i}": "yes" for i in first}
    a[f"says|{first[0]}"] = "no"
    ans.write_text(json.dumps({"gate": "no_confidence", "sample": first, "answers": a}))
    assert RG.record_judged(run.project, ans, cfg=run.cfg) == 3
    RG.build(run.project, cfg=run.cfg, short="Proj")
    second = run.load("gate")["sample"]
    assert not set(first) & set(second)
    b = {f"{q}|{i}": "yes" for i in second for q in ("says", "own")}
    ans2 = tmp_path / "b.json"
    ans2.write_text(json.dumps({"gate": "pass", "sample": second, "answers": b}))
    RG.release(run.project, ans2, tmp_path / "r.claims.json", cfg=run.cfg)
    ids = {c["id"] for c in json.loads((tmp_path / "r.claims.json").read_text())["claims"]}
    assert first[0] not in ids and set(first[1:]) <= ids


def test_a_judgment_lapses_when_the_claim_is_re_extracted_differently(run, tmp_path):
    from rabbithole import gate as RG
    _all_steps(run)
    run.dump("judged", {"alpha2020#1": {"claim": "Something else entirely.", "wrong": True}})
    assert RG.judged_ids(run, RG.verdicts(run)) == set()


def test_init_remakes_a_card_made_from_a_garbled_text_layer_once_the_text_reads_as_words(run):
    from rabbithole import config as rhconfig
    words = ("The gap statistic compares the change in within-cluster dispersion with that "
             "expected under a reference null distribution. ") * 60
    junk = " ".join("#$%&'()*+"[k % 9] + str(k % 7) for k in range(3000))
    recs = [{"key": "K1", "citekey": "tib2001", "title": "Estimating the number of clusters",
             "fulltext": junk, "authors": []}]
    fp = Path(rhconfig.project_paths(run.project).corpus_json)
    fp.write_text(json.dumps(recs))
    G.init(run.project, cfg=run.cfg)
    cd = run.card("tib2001")
    assert G._garbled(cd.text())
    cd.write_step("verdict", {"claims": {"tib2001#1": {"confirmed": False}}})
    G.init(run.project, cfg=run.cfg)                       # still garbled: left as it is
    assert G._garbled(cd.text()) and cd.step("verdict")
    recs[0]["fulltext"] = words
    fp.write_text(json.dumps(recs))
    G.init(run.project, cfg=run.cfg)
    assert not G._garbled(cd.text()) and not cd.step("verdict")
    [old] = list(cd.dir.glob("superseded_*"))
    assert (old / "verdict.json").exists() and (old / "text.txt").exists()
    assert "tib2001" in run.load("papers")["citekeys"]


def test_a_comma_before_a_closing_bracket_is_forgiven_but_never_inside_a_string():
    raw = '{"count": 2, "contributions": [{"claim": "a, ]", "quotes": [{"text": "x ,}", "page": 1},]},\n {"claim": "b"},\n]}'
    got = G._obj(raw)
    assert [c["claim"] for c in got["contributions"]] == ["a, ]", "b"]
    assert got["contributions"][0]["quotes"][0]["text"] == "x ,}"
    assert G._obj('{"a": "say \\"hi\\", ]"}') == {"a": 'say "hi", ]'}
    assert G._obj("nothing") == {}


def test_a_quotation_mark_copied_into_a_string_is_escaped_and_valid_json_is_left_alone():
    """Carlstein 1986's options reply copied a quotation mark from its OCR text, and the whole
    reply was invalid: a mark inside a string ends it only where a string can end."""
    raw = ('{"items": [{"claim": "the "subseries" method, as he calls it", "quotes": '
           '[{"text": "he writes "m" for the block length", "page": 2}]}, {"claim": "b"}]}')
    got = G._obj(raw)
    assert [c["claim"] for c in got["items"]] == ['the "subseries" method, as he calls it', "b"]
    assert got["items"][0]["quotes"][0]["text"] == 'he writes "m" for the block length'
    # the one case it cannot tell: a mark followed by a colon reads as the end of a key
    valid = '{"a": "x", "b": ["y", 2, true, null], "c": {"d": "e"}}'
    assert G._repair_json(valid) == valid


def test_an_answer_the_reader_could_not_read_is_asked_once_more_and_a_real_non_answer_never(run, monkeypatch):
    """2026-11-23: a stray comma or quotation mark emptied whole replies, and 39 cached verifier
    answers held nothing. Those are asked again once; a model's own "can't tell" is an answer,
    and fails the claim as before."""
    _all_steps(run)
    m = run.cfg.verifiers[0]
    ck = sorted(PAPERS)[0]
    cd = run.card(ck)
    got = cd.step("reread", m)
    first, second = sorted(got)[:2]
    got[first] = {}                                   # what the old reader kept for an invalid reply
    got[second] = {"supported": "can't tell"}         # the model's own non-answer
    cd.write_step("reread", got, m)
    Path(run.paths.corpus_json).write_text(json.dumps([{"citekey": k} for k in PAPERS]))
    need = G.need(run.project, cfg=run.cfg)
    assert need["reread"][m] == 1 and need["reread"][run.cfg.verifiers[1]] == 0
    # what a changed reread may now pass has to be confirmed and checked for ownership too
    assert all(need[s][v] == 1 for s in ("confirm", "own") for v in run.cfg.verifiers)
    asked = []

    class Counting(FakeBrain):
        def coordinator(self, prompt, system="", think=True, num_ctx=16384):
            asked.append(system)
            return super().coordinator(prompt, system, think, num_ctx)
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: Counting())
    G.reread(run.project, m, cfg=run.cfg)
    assert len(asked) == 1                            # the empty one only
    after = cd.step("reread", m)
    assert after[first].get("supported") and after[first]["v"] == G.ANSWER_V
    assert after[second] == {"supported": "can't tell"}
    # the reread is newer than the confirm answers now: confirm and own are still due
    import os, time as _t
    for v in run.cfg.verifiers:
        for st in ("confirm", "own"):
            fp = cd.dir / f"{st}_{C.slug(v)}.json"
            os.utime(fp, (_t.time() - 60, _t.time() - 60))
    n2 = G.need(run.project, cfg=run.cfg)
    assert n2["reread"][m] == 0 and n2["confirm"][m] == 1 and n2["own"][m] == 1
    # asked again and still unreadable: not asked a third time
    after[first] = {"v": G.ANSWER_V}
    cd.write_step("reread", after, m)
    assert G.need(run.project, cfg=run.cfg)["reread"][m] == 0
    G.reread(run.project, m, cfg=run.cfg)
    assert len(asked) == 1


# ── context around the gate's evidence (Cale, DigiPros methods gate, 2026-12-10) ──────────────

def test_passage_context_is_whole_sentences_before_and_after_and_leaves_the_passage_alone():
    from rabbithole import gate as RG
    full = "One came first. Two set it up. Three named the sample. The finding holds here. Five followed. Six."
    s = full.index("The finding"); e = s + len("The finding holds here.")
    pre, post = RG.passage_context(full, s, e)
    assert pre == "Two set it up. Three named the sample." or pre.startswith("One came first.")
    assert "The finding" not in pre and "The finding" not in post
    assert post == "Five followed."
    assert RG.passage_context("", 0, 0) == ("", "")


def test_the_gate_shows_each_passage_with_greyed_context_from_the_card_text(run, monkeypatch):
    from rabbithole import gate as RG
    monkeypatch.setattr(RG, "pick_sample", lambda conf, seed, n=0, per_paper=0, prefer=None:
                        [r for r in conf if r["id"] == "alpha2020#2"])
    _all_steps(run)
    page = RG.build(run.project, cfg=run.cfg, short="Proj").read_text()
    card = page[page.index("<div class=card>"):]
    card = card[:card.index("</div></div></div>")]
    ev = re.search(r"<span class=ev>(.*?)</span>", card).group(1)
    assert "Firms with partners grow faster" in ev                     # the passage the verifiers judged
    pre, post = re.findall(r"<span class=ctx>(.*?)</span>", card)
    assert "Smith (2006) found that venture capital" in pre            # the set-up before it
    assert post.startswith("Larger firms receive more public money")
    assert card.index(pre) < card.index(ev) < card.index(post)
    assert "read in its context, say the claim?" in card and "context\nthey did not see" in page


# ── end to end: the step-2 canaries that got through, carried on (2026-12-18) ──────────────────

class GullibleBoth(FakeBrain):
    """Passes every claim at step 2, quoting a real sentence of the pages it is shown, and
    passes every claim at step 4: what a slip that a real claim's path never catches does."""
    confirms: list = []

    def coordinator(self, prompt, system="", think=True, num_ctx=16384):
        if system == P.REREAD_SYS:
            pages = _section(prompt, "PAGES", None)
            first = re.search(r"\[p\.1\]\n(?:Introduction\n)?([^.]+\.[^.]+\.)", pages).group(1)
            return json.dumps({"supported": "yes", "scope": "matches", "span": first.strip()})
        if system == P.CONFIRM_SYS:
            self.confirms.append(_section(prompt, "CLAIM\n", "\n\nPASSAGES"))
            return json.dumps({"says": "yes", "direction": "same", "numbers": "agree"})
        return super().coordinator(prompt, system, think, num_ctx)


def test_with_careful_verifiers_nothing_is_carried_and_nothing_gets_through_end_to_end(run):
    s = _all_steps(run)
    assert run.load("canaries")["carried"] == {}
    e2e = s["end_to_end"]
    assert {k: v["planted"] for k, v in e2e.items()} == {k: v["planted"] for k, v in s["canaries"]["step 2"].items()}
    assert all(v["slipped"] == 0 and "holds" not in v for v in e2e.values())


def test_a_slip_whose_quote_is_not_in_the_paper_is_stopped_at_step_3(run, monkeypatch):
    class Gullible(FakeBrain):
        def coordinator(self, prompt, system="", think=True, num_ctx=16384):
            if system == P.REREAD_SYS:
                claim = re.search(r"claim: (.*)", prompt).group(1)
                return json.dumps({"supported": "yes", "scope": "matches", "span": claim})
            return super().coordinator(prompt, system, think, num_ctx)
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: Gullible())
    s = _all_steps(run)
    carried = run.load("canaries")["carried"]
    assert len(carried) == sum(v["planted"] for v in s["canaries"]["step 2"].values())
    assert all(v["slipped"] == 0 for v in s["end_to_end"].values())
    # the step-4 canaries are the run's own, untouched by the carry
    assert all(k.startswith("canary|S4|") for k in run.load("canaries")["S4"])


def test_a_slip_both_later_checks_miss_gets_through_end_to_end_and_holds_nothing_new(run, monkeypatch):
    GullibleBoth.confirms = []
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: GullibleBoth())
    s = _all_steps(run)
    planted2 = {k: v["planted"] for k, v in s["canaries"]["step 2"].items()}
    assert {k: v["slipped"] for k, v in s["end_to_end"].items()} == planted2
    assert all(not h.startswith("end") for h in s["holds"])
    carried = run.load("canaries")["carried"]
    # each verifier judged each carried canary against the OTHER one's passage, keyed as a real item
    V = run.cfg.verifiers
    for j, f in ((V[0], V[1]), (V[1], V[0])):
        got = run.load("canary_confirm", j)
        assert all(f"{f}|{cid}" in got for cid in carried)
    # a re-run asks nothing again: carried answers are cached like any canary's
    GullibleBoth.confirms = []
    G.locate(run.project, cfg=run.cfg)
    for m in V:
        G.confirm(run.project, m, cfg=run.cfg)
    assert GullibleBoth.confirms == []


def test_end_to_end_is_unmeasured_before_the_carry_or_while_a_carried_canary_is_unjudged(run, monkeypatch):
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: GullibleBoth())
    _all_steps(run)
    can = run.load("canaries")
    m = run.cfg.verifiers[0]
    ans = run.load("canary_confirm", m)
    run.dump("canary_confirm", {k: v for k, v in ans.items() if "carried|" not in k}, m)
    assert G.need(run.project, cfg=run.cfg)["confirm"][m] == 1
    assert G.close(run.project, cfg=run.cfg)["end_to_end"] is None
    run.dump("canary_confirm", ans, m)
    del can["carried"]
    run.dump("canaries", can)
    assert G.close(run.project, cfg=run.cfg)["end_to_end"] is None


def test_the_gate_shows_each_check_on_its_own_plants_then_the_end_to_end_table(run, monkeypatch):
    from rabbithole import gate as GT
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: GullibleBoth())
    s = _all_steps(run)
    page = GT._slips_block(s)
    for chk in ("step 2", "step 4", "step 2b"):
        assert GT.CHECKS[chk].replace("'", "&#x27;") in page
    assert "its own</b> planted claims" in page and "Got past every check" in page
    assert page.index(GT.CHECKS["step 2b"].replace("'", "&#x27;")) < page.index("End to end")
    assert "Not measured" in GT._slips_block(dict(s, end_to_end=None))


def test_a_replanted_canary_is_asked_again_not_scored_on_the_old_ones_answer(run, monkeypatch):
    """FirmPathways 1927: canaries re-made after the claims changed kept their ids, and the old
    canaries' answers were read as theirs."""
    _all_steps(run)
    can = run.load("canaries")
    first = sorted(can["S2"])[0]
    can["S2"][first] = dict(can["S2"][first], claim="Public grants decrease the survival of young firms.")
    run.dump("canaries", can)
    s = G.close(run.project, cfg=run.cfg)
    assert s["unanswered"] == {"step 2": len(run.cfg.verifiers)}
    from rabbithole import gate as GT
    assert "Not measured:" in GT._slips_block(s)
    assert all(G.need(run.project, cfg=run.cfg)["reread"][m] == 1 for m in run.cfg.verifiers)

    asked = []

    class Counting(FakeBrain):
        def coordinator(self, prompt, system="", think=True, num_ctx=16384):
            asked.append(system)
            return super().coordinator(prompt, system, think, num_ctx)
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: Counting())
    for m in run.cfg.verifiers:
        G.reread(run.project, m, cfg=run.cfg)
    assert asked == [P.REREAD_SYS] * len(run.cfg.verifiers)        # only the changed canary
    assert G.close(run.project, cfg=run.cfg)["unanswered"] == {}

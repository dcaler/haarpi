"""The methods review ends in the claims gate (2026-11-23, HAARPi/PLAN_methods_port.html).

The scope rung's chain ends in `haarpi ground methods`, which sizes the grounding from the card
store and queues it as a graph with the methods-only steps (options, roles, table and its
check) under the methods review's own name. Its gate answers are design-stage markup; a pass
releases the claims, the tables and everything else the gate page shows as
`…_methodsreview.claims.json`, and queues the binding session; missing ideas go back to the
methods search; no confidence goes to Cale and Claude under the methods review's name.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from haarpi import planner, project
from rabbithole import cards as C, gate as RG, ground as G, methods_table as MT

_HERE = Path(__file__).resolve()
_spec = importlib.util.spec_from_file_location("tmt", _HERE.parents[2] / "rabbithole" / "tests" /
                                               "test_methods_table.py")
TMT = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(TMT)
TG = TMT.tg

sys.path.insert(0, str(_HERE.parent))
from test_claims_gate import FakeClient          # noqa: E402
from test_grounding_plan import _by, _need       # noqa: E402


# ── the graph ────────────────────────────────────────────────────────────────

def _mneed(new: int, options: int) -> dict:
    return {**_need(new), "options": options, "roles": 1}


def test_a_methods_graph_reads_the_options_before_the_canaries_and_tables_before_the_gate():
    p = _by(planner.grounding_plan(_mneed(4, 6)))
    assert p["cards-options"]["after"] == ["cards-init", "cards-extract#1"]
    assert p["cards-plant"]["after"] == ["cards-init", "cards-extract#1", "cards-options"]
    assert p["cards-options"]["hours"] == pytest.approx(0.6)
    assert p["cards-roles"]["after"] == ["cards-topics"]
    assert p["cards-table"]["after"] == p["cards-roles-check"]["after"] == ["cards-roles"]
    assert p["cards-gate"]["after"] == ["cards-table", "cards-roles-check"]
    order = [t["name"] for t in planner.grounding_plan(_mneed(4, 6))]
    assert all(order.index(a) < order.index(t["name"])
               for t in planner.grounding_plan(_mneed(4, 6)) for a in t["after"])


def test_a_methods_review_with_everything_carded_queues_only_its_tables_and_gate():
    need = {**_need(0), "topics": 0, "options": 0, "roles": 1}
    names = [t["name"] for t in planner.grounding_plan(need)]
    assert "cards-options" not in names and "cards-reread-1" not in names
    assert names[-6:] == ["cards-roles", "cards-table", "cards-roles-check", "cards-gate", "gate", "next"]


def test_a_literature_graph_has_no_methods_steps():
    names = {t["name"] for t in planner.grounding_plan(_need(4))}
    assert not names & {"cards-options", "cards-roles", "cards-table", "cards-roles-check"}


# ── a methods project end to end ─────────────────────────────────────────────

@pytest.fixture
def mproj(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    (tmp_path / "cfg" / "haarpi").mkdir(parents=True)
    (tmp_path / "cfg" / "haarpi" / "config.toml").write_text(
        '[trundlr]\nurl = "http://trundlr.invalid"\ngpu_resource = 9\ngpus_resource = 8\n'
        'cpu_resource = 3\nhuman_resource = 1\nclaude_resource = 4\n')
    root = tmp_path / "260812_myproject"
    root.mkdir()
    assert planner.run_init(root, name="myproject", short_title="myproj", brief="firms",
                            initials="DCR", priority=2, no_trundlr=True) == 0
    m = project.load_manifest(root)
    m.trundlr_project_id = 7
    project.save_manifest(m, root)
    monkeypatch.setattr(planner.trundlr, "TrundlrClient", FakeClient)
    FakeClient.tasks = []

    cfg = C.CardsConfig(dir=tmp_path / "cards")
    monkeypatch.setattr(C, "load_config", lambda: cfg)
    monkeypatch.setattr(G, "brain_for", lambda cfg_, model: TMT.MethodsBrain())
    rev = root / "methodsReview"
    (rev / "work").mkdir(parents=True)
    (rev / "methodsreview.yaml").write_text(TMT.YAML.replace("Proj", "myproj"))
    run = G.Run(rev, cfg)
    for ck, (label, title, authors, text) in TG.PAPERS.items():
        cd = run.card(ck)
        cd.write_text(text)
        cd.write_meta({"citekey": ck, "label": label, "title": title, "authors": authors,
                       "abstract": "", "pdf": f"zotero://open-pdf/{ck}", "text_version": 3})
    run.dump("papers", {"citekeys": sorted(TG.PAPERS), "skipped": []})
    TG._all_steps(run)
    MT.roles(rev, cfg=cfg)
    MT.table(rev, cfg=cfg)
    page = RG.build(rev, cfg=cfg, short="myproj")
    return root, run, page


def _answer(run, *, outcome="pass", wrong=0, missing=None) -> Path:
    gate = run.load("gate")
    a = {}
    for i, cid in enumerate(gate["sample"]):
        a[f"says|{cid}"] = "no" if i < wrong else "yes"
        a[f"own|{cid}"] = "yes"
    for t, text in (missing or {}).items():
        a[f"missing|{t}"] = text
    fp = Path(run.paths.output) / gate["answers"]
    fp.write_text(json.dumps({"project": "myproj", "seed": gate["seed"], "sample": gate["sample"],
                              "gate": outcome, "answers": a}))
    return fp


def test_the_methods_gate_answers_are_design_markup(mproj):
    root, run, page = mproj
    assert page.parent == root / "methodsReview" / "output"
    fp = _answer(run)
    assert fp.name.endswith("_myproj_methodsreview_gate_ra_DCR.json")
    assert planner.find_finished_markup(root, project.load_manifest(root)) == ("design", fp)


def test_a_pass_releases_everything_the_page_shows_and_queues_the_binding_session(mproj):
    root, run, _ = mproj
    m = project.load_manifest(root)
    assert project.methods_review_pending(root, m)
    _answer(run, wrong=1)
    assert planner.run_next(root) == 0
    assert not project.methods_review_pending(root, m)
    rel = sorted((root / "methodsReview" / "output").glob("*_myproj_methodsreview.claims.json"))
    assert len(rel) == 1
    blob = json.loads(rel[0].read_text())
    assert blob["format"] == "claims-release/1" and blob["gate"]["wrong"] == 1
    fams = {f["label"] for f in blob["tables"]}
    assert "M1" in fams and all("coverage" in f and "thin" in f for f in blob["tables"])
    claims = {c["id"]: c for c in blob["claims"]}
    assert claims["alpha2020#1"]["roles"] == [{"family": "M1", "option": "grants", "facet": "Works when"}]
    assert any(c["in_table"] for c in claims.values())
    assert sum("judged" in c for c in claims.values()) == len(run.load("gate")["sample"]) - 1
    assert blob["canaries"] and all(c["check"] in RG.CHECKS.values() and c["what"] in RG.PLANTED.values()
                                    and isinstance(c["planted"], int) for c in blob["canaries"])
    src = next(iter(blob["sources"].values()))
    assert {"authors", "year", "review", "zotero"} <= set(src)
    titles = [t["title"] for t in FakeClient.tasks]
    assert titles[0].startswith("ramus design_bind") and titles[-1].startswith("ramus next")
    assert FakeClient.tasks[0]["command"] == "haarpi ramus design"


def test_missing_ideas_go_back_to_the_methods_search(mproj):
    root, run, _ = mproj
    _answer(run, missing={"M1": "matched-pair evaluations of grants"})
    assert planner.run_next(root) == 0
    assert [t["command"] for t in FakeClient.tasks] == [
        "haarpi rabbithole gather methods", None, "haarpi rabbithole collect methods",
        "haarpi rabbithole build methods", "haarpi ground methods"]
    from rabbithole import config as rh
    assert rh.load_project(str(root / "methodsReview")).gather_topics == ["matched-pair evaluations of grants"]
    assert project.methods_review_pending(root, project.load_manifest(root))


def test_no_confidence_goes_to_cale_and_claude_under_the_methods_reviews_name(mproj):
    root, run, _ = mproj
    _answer(run, outcome="no_confidence", wrong=2)
    assert planner.run_next(root) == 0
    assert [t["title"] for t in FakeClient.tasks] == [
        "rabbithole cards-review methods 1", "rabbithole cards-gate methods 1",
        "rabbithole gate methods 1", "rabbithole next methods 1"]
    assert FakeClient.tasks[1]["command"] == "haarpi rabbithole cards gate methods"
    assert FakeClient.tasks[0]["resource_ids"] == [1, 4]


def test_ground_methods_queues_under_the_methods_reviews_name_and_cycle(mproj):
    root, run, _ = mproj
    FakeClient.tasks = [{"id": 1, "title": "rabbithole cards-gate methods 6", "status": "done"},
                        {"id": 2, "title": "rabbithole cards-gate 9", "status": "done"}]
    assert planner.run_ground(root, review="methods") == 0
    new = FakeClient.tasks[2:]
    assert all(t["title"].endswith(" methods 7") for t in new)
    cmds = {t["title"].split()[1]: t["command"] for t in new}
    assert cmds["cards-table"] == "haarpi rabbithole cards table methods"
    assert cmds["cards-gate"] == "haarpi rabbithole cards gate methods"
    assert cmds["next"] == "haarpi next" and cmds["gate"] is None

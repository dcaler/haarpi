"""The methods review — a rung inside the design stage, not a stage of its own.

It was tried as a stage twice, and both placements were wrong. Before `design`, nothing could
spur the search: the ramus conversation is what works out which methodological families the
approach needs. After `design`, the search had nothing to be scoped by. It is one conversation
interrupted by the search it calls for:

    ramus init    -> scope          the framework + METHODS_SCOPE.md
    rabbitHole    -> methodsreview  gather/collect/build/report against that scope
    ramus design  -> prereg         binds the methods, plans the study
"""

from __future__ import annotations

import pytest

from haarpi import planner, project
from rabbithole import config as rh


def test_the_ladder_has_six_stages_again():
    assert list(project.DEFAULT_STAGES) == ["litreview", "design", "build",
                                            "experiments", "paper", "deck"]
    assert "methodsreview" not in project.DEFAULT_STAGES


def test_design_climbs_three_rungs():
    assert planner._DESIGN_LADDER == ("scope", "methodsreview", "")
    assert planner.has_rungs("design") and planner.has_rungs("paper")
    assert not planner.has_rungs("build")


def test_the_scope_rung_queues_the_methods_search():
    """It ends in the grounding, which queues the claims gate (2026-11-23); the report the
    methods review used to end in is retired from the ladder."""
    assert planner.DESIGN_LADDER["scope"] == [
        "methods_gather", "methods_collect", "methods_build", "methods_ground"]
    assert "methods_report" not in planner.STAGE_STEPS["design"]


def test_the_methods_review_rung_queues_the_second_conversation():
    assert planner.DESIGN_LADDER["methodsreview"] == ["design_bind", "comment"]


def test_the_two_ramus_sessions_are_distinct_verbs():
    """`plan` was the obvious name for the second and is taken twice already — `raster plan`
    and `rayleigh plan` both mean "plan against something already built", the opposite of
    this."""
    steps = planner.STAGE_STEPS["design"]
    assert steps["design_session"].command == "haarpi ramus init"
    assert steps["design_bind"].command == "haarpi ramus design"
    assert steps["design_session"].attended and steps["design_bind"].attended


def test_the_methods_steps_name_the_review():
    """Same rabbitHole verbs as a literature review, pointed at the methods one by name."""
    steps = planner.STAGE_STEPS["design"]
    for name, verb in (("methods_gather", "gather"), ("methods_ledger", "collect"),
                       ("methods_build", "build")):
        assert steps[name].command == f"haarpi rabbithole {verb} methods"
    assert steps["methods_ground"].command == "haarpi ground methods"


def test_the_design_stage_still_mints_the_prereg():
    """raster's build target is unchanged: the rung with no word in its chain."""
    assert project.DEFAULT_STAGES["design"]["infix"] == "prereg"
    assert planner._DESIGN_LADDER[-1] == ""


def test_a_scope_markup_is_recognised_as_its_rung(tmp_path):
    from pathlib import Path as _P
    got = planner._deliverable_of(_P("260917_X_scope_ra_DCR.docx"), "X", "design")
    assert got == "scope"


def test_a_prereg_markup_is_the_final_rung(tmp_path):
    from pathlib import Path as _P
    assert planner._deliverable_of(_P("260917_X_prereg_ra_DCR.docx"), "X", "design") == ""


def test_the_scope_brief_is_what_seeds_the_methods_config(tmp_path):
    """The brief names the families; the config inverts the anchor onto them and EXCLUDES the
    project's own subject matter. Getting that backwards is what made five rounds of steering
    fail to find sequence-analysis methodology."""
    import yaml
    (tmp_path / "haarpi.yaml").write_text(yaml.safe_dump(
        {"name": "X", "short_title": "X", "brief": "firm funding pathways"}))
    m = project.load_manifest(tmp_path)
    d = tmp_path / m.stages["design"]["dir"] / "designdocs"
    d.mkdir(parents=True, exist_ok=True)
    (d / project.METHODS_SCOPE).write_text(
        "Optimal matching and sequence distance measures\nCluster validity indices")

    planner._seed_methods_config(tmp_path, m)
    md = tmp_path / rh.REVIEW_KINDS["methods"].dir
    cfg = rh.load_project(md)
    assert "Optimal matching" in cfg.domain_anchor
    assert "methodological contribution" in cfg.exclude_topics
    assert cfg.target_max <= 30, "a methods review is small by design"
    assert cfg.include_preprints, "the newest answer to a critique is often a working paper"


def test_seeding_never_overwrites_an_edited_config(tmp_path):
    import yaml
    (tmp_path / "haarpi.yaml").write_text(yaml.safe_dump(
        {"name": "X", "short_title": "X", "brief": "b"}))
    m = project.load_manifest(tmp_path)
    d = tmp_path / m.stages["design"]["dir"] / "designdocs"
    d.mkdir(parents=True, exist_ok=True)
    (d / project.METHODS_SCOPE).write_text("families")
    md = tmp_path / rh.REVIEW_KINDS["methods"].dir
    md.mkdir(parents=True, exist_ok=True)
    (md / "methodsreview.yaml").write_text("project_name: MINE\n")

    planner._seed_methods_config(tmp_path, m)
    assert (md / "methodsreview.yaml").read_text() == "project_name: MINE\n"


def test_no_brief_seeds_nothing(tmp_path):
    import yaml
    (tmp_path / "haarpi.yaml").write_text(yaml.safe_dump(
        {"name": "X", "short_title": "X", "brief": "b"}))
    m = project.load_manifest(tmp_path)
    planner._seed_methods_config(tmp_path, m)
    assert rh.latest_project_file(tmp_path / rh.REVIEW_KINDS["methods"].dir) is None


def test_a_new_design_cycle_seeds_its_own_dated_config_beside_the_old(tmp_path):
    """2026-12-22: an existing config was never re-seeded, so FirmPathways' re-opened cycle
    would have gathered against its September scope. The new cycle's scope seeds
    {cycle}_{short}_methodsreview.yaml; the old config stays as it was; a second seed in the
    same cycle keeps the author's edits; revisions number on inside the cycle."""
    import yaml
    (tmp_path / "haarpi.yaml").write_text(yaml.safe_dump(
        {"name": "FP", "short_title": "FP", "brief": "firm funding pathways"}))
    m = project.load_manifest(tmp_path)
    (tmp_path / "design").mkdir(exist_ok=True)
    (tmp_path / "design" / "ramus.yaml").write_text("cycle: '261222'\n")
    d = tmp_path / "design" / "designdocs"
    d.mkdir(parents=True, exist_ok=True)
    (d / "261222_FP_METHODS_SCOPE.md").write_text("Multistate transition models\nEvent history")
    md = tmp_path / rh.REVIEW_KINDS["methods"].dir
    md.mkdir(parents=True, exist_ok=True)
    (md / "methodsreview.yaml").write_text("project_name: SEPTEMBER\n")

    planner._seed_methods_config(tmp_path, m)
    new = md / "261222_FP_methodsreview.yaml"
    assert new.is_file() and (md / "methodsreview.yaml").read_text() == "project_name: SEPTEMBER\n"
    assert rh.latest_project_file(md) == new
    assert "Multistate" in rh.load_project(md).domain_anchor

    new.write_text(new.read_text().replace("Multistate", "EDITED"))
    planner._seed_methods_config(tmp_path, m)                          # same cycle: left alone
    assert "EDITED" in new.read_text()
    assert rh.next_project_file(md).name == "261222_FP_methodsreview_2.yaml"
    assert rh.kind_of(md).stem == "methodsreview"


def test_an_old_cycles_scope_never_reseeds(tmp_path):
    import yaml
    (tmp_path / "haarpi.yaml").write_text(yaml.safe_dump({"name": "FP", "short_title": "FP", "brief": "b"}))
    m = project.load_manifest(tmp_path)
    (tmp_path / "design").mkdir(exist_ok=True)
    (tmp_path / "design" / "ramus.yaml").write_text("cycle: '261222'\n")
    d = tmp_path / "design" / "designdocs"
    d.mkdir(parents=True, exist_ok=True)
    (d / "260917_FP_METHODS_SCOPE.md").write_text("old families")       # superseded, not this cycle's
    md = tmp_path / rh.REVIEW_KINDS["methods"].dir
    md.mkdir(parents=True, exist_ok=True)
    (md / "methodsreview.yaml").write_text("project_name: SEPTEMBER\n")
    planner._seed_methods_config(tmp_path, m)
    assert sorted(p.name for p in md.iterdir()) == ["methodsreview.yaml"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_the_anchor_lists_the_families_not_the_briefs_title():
    """DigiPros' brief opens with a title line; as the anchor it would have filtered the
    methods search on "DigiPros — Methods scope for a second literature review"."""
    brief = ("# DigiPros — Methods scope for a second literature review (cycle 261101)\n\n"
             "*Written during `ramus init`.*\n\n"
             "## M1 — Sequence dissimilarity for event/state sequences\n- used in A1\n"
             "## M2 — Clustering sequences and choosing the number of clusters\n"
             "## Judged already covered (no new review needed)\n- Abbott 1990\n")
    assert planner._scope_anchor(brief) == (
        "the methodology of any of: Sequence dissimilarity for event/state sequences; "
        "Clustering sequences and choosing the number of clusters")
    assert planner._scope_anchor("Optimal matching and sequence distance measures\nmore") \
        == "Optimal matching and sequence distance measures"


def test_each_family_becomes_its_own_gather_ask_with_what_must_be_defended(tmp_path):
    """One guaranteed set of searches per family, phrased in the brief's own procedural terms;
    the 'already covered' section is not a family."""
    import yaml
    (tmp_path / "haarpi.yaml").write_text(yaml.safe_dump(
        {"name": "X", "short_title": "X", "brief": "firm funding pathways"}))
    m = project.load_manifest(tmp_path)
    d = tmp_path / m.stages["design"]["dir"] / "designdocs"
    d.mkdir(parents=True, exist_ok=True)
    (d / project.METHODS_SCOPE).write_text(
        "# Title\n\n## M1 — Sequence dissimilarity\n- **Used in:** A1.\n"
        "- **Need to defend:** optimal matching cost debate.\n\n"
        "## M4 — Resampling ordered data\n- **Need to defend:** block bootstrap.\n\n"
        "## Judged already covered (no new review needed)\n- Burn-in.\n")
    planner._seed_methods_config(tmp_path, m)
    cfg = rh.load_project(tmp_path / rh.REVIEW_KINDS["methods"].dir)
    assert cfg.gather_topics == ["Sequence dissimilarity: optimal matching cost debate.",
                                 "Resampling ordered data: block bootstrap."]
    assert cfg.topic.startswith("how to carry out: Sequence dissimilarity")
    assert "firm funding" not in cfg.research_prompt


def test_a_wrapped_need_to_defend_bullet_is_read_whole():
    """DigiPros' brief is hard-wrapped; reading only the bullet's first line cut every family
    mid-phrase, and M6 lost the very condition it exists to defend (2026-11-16)."""
    brief = ("# Title\n\n## M6 — Hierarchical resampling\n"
             "- **Used in:** Q3.\n"
             "- **Need to defend:** two-stage / hierarchical bootstrap; nested random-effects\n"
             "  estimators of variance components; bias when the within-run variance is itself\n"
             "  a bootstrap estimate.\n"
             "- **Covered:** none directly.\n\n"
             "## M4 — Resampling ordered data\n"
             "- **Need to defend:** block bootstrap; block length.\n")
    assert planner._scope_families(brief) == [
        "Hierarchical resampling: two-stage / hierarchical bootstrap; nested random-effects "
        "estimators of variance components; bias when the within-run variance is itself a "
        "bootstrap estimate.",
        "Resampling ordered data: block bootstrap; block length."]


def test_the_brief_is_kept_out_by_whole_sentence():
    assert planner._first_sentence(
        "A method for X — the first. ABMs record every action, yet more") == \
        "A method for X — the first."

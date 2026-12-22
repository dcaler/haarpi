"""Datestamped design and results docs (2026-12-22): the newest datestamp is current, an older
one is superseded and never written, and nothing is archived or moved."""
from __future__ import annotations

from pathlib import Path

import yaml

from haarpi import designdocs as D
from haarpi import project


def test_the_newest_datestamp_is_current_and_an_unstamped_file_counts_as_oldest(tmp_path):
    (tmp_path / "EXPERIMENTS.md").write_text("legacy")
    (tmp_path / "260917_FP_EXPERIMENTS.md").write_text("sep")
    (tmp_path / "261222_FP_EXPERIMENTS.md").write_text("dec")
    (tmp_path / "261222_FP_REVIEW.md").write_text("not this one")
    assert [p.name for p in D.doc_versions(tmp_path, "EXPERIMENTS.md")] == [
        "261222_FP_EXPERIMENTS.md", "260917_FP_EXPERIMENTS.md", "EXPERIMENTS.md"]
    assert D.current_doc(tmp_path, "EXPERIMENTS.md").name == "261222_FP_EXPERIMENTS.md"
    assert D.prior_doc(tmp_path, "EXPERIMENTS.md", "261222").name == "260917_FP_EXPERIMENTS.md"
    assert D.current_doc(tmp_path, "PROGRESS.md") is None


def test_adopting_names_the_old_file_for_its_cycle_without_touching_it(tmp_path):
    (tmp_path / "EXPERIMENTS.md").write_text("august")
    (tmp_path / "PLANNING.md").write_text("regenerated, never stamped")
    got = D.adopt_unstamped(tmp_path, "260917", "FP")
    assert [p.name for p in got] == ["260917_FP_EXPERIMENTS.md"]
    assert (tmp_path / "260917_FP_EXPERIMENTS.md").read_text() == "august"
    assert (tmp_path / "PLANNING.md").is_file()
    (tmp_path / "EXPERIMENTS.md").write_text("a second legacy file")
    assert D.adopt_unstamped(tmp_path, "260917", "FP") == []            # never over a stamped one
    assert (tmp_path / "260917_FP_EXPERIMENTS.md").read_text() == "august"


def test_cycle_doc_keeps_an_unstamped_project_where_it_is(tmp_path):
    (tmp_path / "REVIEW.md").write_text("in flight")
    assert D.cycle_doc(tmp_path, "REVIEW.md", "261222", "FP").name == "REVIEW.md"
    (tmp_path / "260917_FP_REVIEW.md").write_text("old")
    assert D.cycle_doc(tmp_path, "REVIEW.md", "261222", "FP").name == "261222_FP_REVIEW.md"


def test_prompts_get_the_current_versions(tmp_path):
    dd = tmp_path / "design" / "designdocs"
    dd.mkdir(parents=True)
    (dd / "261222_FP_EXPERIMENTS.md").write_text("x")
    text = "read design/designdocs/EXPERIMENTS.md and results/RESULTS.md"
    assert D.with_current_docs(text, tmp_path) == (
        "read design/designdocs/261222_FP_EXPERIMENTS.md and results/RESULTS.md")


def test_an_earlier_cycles_methods_scope_is_not_this_cycles(tmp_path):
    (tmp_path / "haarpi.yaml").write_text(yaml.safe_dump({"name": "FP", "short_title": "FP"}))
    m = project.load_manifest(tmp_path)
    dd = tmp_path / "design" / "designdocs"
    dd.mkdir(parents=True)
    (dd / "260917_FP_METHODS_SCOPE.md").write_text("OMspell costs")
    (tmp_path / "design" / "ramus.yaml").write_text("cycle: '260917'\n")
    assert project.methods_scope_brief(tmp_path, m).name == "260917_FP_METHODS_SCOPE.md"
    (tmp_path / "design" / "ramus.yaml").write_text("cycle: '261222'\n")
    assert project.methods_scope_brief(tmp_path, m) is None              # the new cycle must say
    (dd / "261222_FP_METHODS_SCOPE.md").write_text("sequence analysis")
    assert project.methods_scope_brief(tmp_path, m).name == "261222_FP_METHODS_SCOPE.md"

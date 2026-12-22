"""Builds side by side: each in its own worktree, landing on main without touching another's
files (DigiPros, 2026-12-17: the pool ran Phase 0 tasks two at a time in one shared code/)."""
import subprocess
from types import SimpleNamespace

import pytest

from raster import build, execlib, ollama, worktree
from raster.config import Config
from raster.queue import dependencies, linearize
from raster.spec import Project


def git(where, *args):
    return subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@t",
                           *args], capture_output=True, text=True, check=True).stdout.strip()


SPEC = {
    "meta": {"package": "pkg", "project": "P", "workers": {"strong": "qwen", "worker": "llama"},
             "think": False},
    "execution": {"resources": {"gpu": 9, "cpu": 3}},
    "modules": [
        {"id": "M0", "name": "two", "tasks": [
            {"id": "M0.T1", "title": "a", "worker": "worker", "deliverables": ["pkg/a.py"],
             "spec": "a", "depends_on": [],
             "unit_test": {"file": "tests/t.py", "cmd": "pytest -q tests/t.py"}},
            {"id": "M0.T2", "title": "b", "worker": "worker", "deliverables": ["pkg/b.py"],
             "spec": "b", "depends_on": [],
             "unit_test": {"file": "tests/t.py", "cmd": "pytest -q tests/t.py"}},
        ]},
    ],
}


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(execlib, "GIT_PUSH", True)
    monkeypatch.delenv("RASTER_WORKTREE", raising=False)
    code = tmp_path / "code"
    (code / "pkg").mkdir(parents=True)
    (code / "pkg" / "__init__.py").write_text("")
    git(tmp_path, "init", "-q", str(code))
    git(code, "add", "-A")
    git(code, "commit", "-qm", "scaffold")
    return Project(root=tmp_path, code=code, cfg=Config(), ry={"project": "P", "package": "pkg"},
                   spec=SPEC)


def test_two_builds_see_only_main_and_both_land(project):
    a = worktree.open_for(project, "M0.T1")
    b = worktree.open_for(project, "M0.T2")
    assert a.code.name == b.code.name == "code"                 # the prompts name the folder
    (a.code / "pkg" / "a.py").write_text("A = 1\n")
    (b.code / "pkg" / "b.py").write_text("B = 2\n")
    assert not (b.code / "pkg" / "a.py").exists()                # no half-written neighbour
    assert not (project.code / "pkg" / "a.py").exists()          # nor on main before it lands
    assert worktree.land(project, a, "M0.T1 (implement): a")
    assert worktree.land(project, b, "M0.T2 (implement): b")
    assert (project.code / "pkg" / "a.py").read_text() == "A = 1\n"
    assert (project.code / "pkg" / "b.py").read_text() == "B = 2\n"
    assert git(project.code, "log", "--format=%s").splitlines()[:2] == [
        "M0.T2 (implement): b", "M0.T1 (implement): a"]
    worktree.close(project, a, keep=False)
    worktree.close(project, b, keep=False)
    assert not a.code.exists() and not b.code.exists()


def test_two_builds_writing_one_file_fail_instead_of_overwriting(project):
    a = worktree.open_for(project, "M0.T1")
    b = worktree.open_for(project, "M0.T2")
    (a.code / "pkg" / "x.py").write_text("FIRST = 1\n")
    (b.code / "pkg" / "x.py").write_text("SECOND = 2\n")
    assert worktree.land(project, a, "first")
    assert not worktree.land(project, b, "second")
    assert (project.code / "pkg" / "x.py").read_text() == "FIRST = 1\n"
    assert git(project.code, "status", "--porcelain") == ""      # main left clean, no half-pick


def test_a_passing_build_runs_in_its_worktree_and_lands(project, monkeypatch):
    seen = []
    monkeypatch.setattr(build, "load_project", lambda d: project)
    monkeypatch.setattr(ollama, "chat", lambda *a, **k:
                        "=== FILE: pkg/a.py ===\nA = 1\n=== END FILE ===\n")
    monkeypatch.setattr(execlib, "run_test", lambda proj, cmd, stub_pkg=None, timeout=None:
                        (seen.append(proj.code) or True, "1 passed"))
    rc = build.run_build(SimpleNamespace(dir=str(project.root), task="M0.T1", dry_run=False,
                                         max_attempts=1))
    assert rc == 0
    assert seen and seen[0] != project.code and seen[0].name == "code"
    assert (project.code / "pkg" / "a.py").read_text() == "A = 1\n"
    assert not seen[0].exists()                                  # a passed build's copy is gone


def test_without_git_a_build_works_in_code_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(execlib, "GIT_PUSH", True)
    (tmp_path / "code").mkdir()
    p = Project(root=tmp_path, code=tmp_path / "code", cfg=Config(), ry={}, spec=SPEC)
    assert worktree.open_for(p, "M0.T1") is None


def test_the_queue_follows_depends_on_not_one_line():
    spec = {"meta": {}, "modules": [
        {"id": "P0", "tasks": [{"id": "P0.T0", "depends_on": []},
                               {"id": "P0.M0", "depends_on": ["P0.T0"]},
                               {"id": "P0.M1", "depends_on": ["P0.T0"]}],
         "gate": {"id": "GP0"}},
        {"id": "M0", "checkpoint": "look", "tasks": [{"id": "M0.T1", "depends_on": ["P0.M1"]}],
         "gate": {"id": "G0"}},
        {"id": "M1", "tasks": [{"id": "M1.T1", "depends_on": ["M0.T1"]},
                               {"id": "M1.T2", "depends_on": ["M0.T1"]}],
         "gate": {"id": "G1"}},
    ], "final_checkpoint": "all"}
    p = Project(root=None, code=None, cfg=Config(), ry={}, spec=spec)
    chain = linearize(p, "raster")
    deps = dependencies(chain)
    by = {(c["kind"], c["id"]): [chain[k]["id"] for k in d] for c, d in zip(chain, deps)}
    assert by[("task", "P0.M0")] == by[("task", "P0.M1")] == ["P0.T0"]     # side by side
    assert by[("gate", "freeze-review")] == ["P0.T0", "P0.M0", "P0.M1", "GP0"]
    assert by[("checkpoint", "M0")] == ["GP0", "freeze-review"]
    assert by[("task", "M0.T1")] == ["GP0", "freeze-review", "M0"]
    assert by[("task", "M1.T1")] == by[("task", "M1.T2")] == ["freeze-review", "G0"]
    assert by[("gate", "G1")] == ["M1.T1", "M1.T2"]
    assert by[("checkpoint", "final")] == ["GP0", "G0", "G1"]


def test_hardening_sits_after_each_module_and_the_next_waits_on_it(monkeypatch):
    # bake-off B4, lever B (Cale, 2026-12-22): after each module, before the next builds on it
    monkeypatch.delenv("RASTER_HARDEN", raising=False)
    spec = {"meta": {"harden": True}, "modules": [
        {"id": "P0", "tasks": [{"id": "P0.M0", "depends_on": []}, {"id": "P0.M1", "depends_on": []}]},
        {"id": "M0", "tasks": [{"id": "M0.T1", "depends_on": ["P0.M1"]}], "gate": {"id": "G0"}},
        {"id": "M1", "tasks": [{"id": "M1.T1", "depends_on": ["M0.T1"]}]},
    ], "final_checkpoint": "all"}
    p = Project(root=None, code=None, cfg=Config(), ry={}, spec=spec)
    chain = linearize(p, "raster")
    deps = dependencies(chain)
    by = {(c["kind"], c["id"]): [chain[k]["id"] for k in d] for c, d in zip(chain, deps)}
    assert by[("harden", "HM0")] == ["G0"]
    assert by[("task", "M1.T1")] == ["freeze-review", "HM0"]
    assert by[("harden", "HM1")] == ["M1.T1"]                 # no gate: after its tasks
    assert "HM0" in by[("checkpoint", "final")] and "HM1" in by[("checkpoint", "final")]
    assert not any(c["kind"] == "harden" and c["module"] == "P0" for c in chain)
    cmd = next(c for c in chain if c["id"] == "HM0")["command"]
    assert cmd == "raster harden M0"
    p.spec["meta"]["harden"] = False
    assert not any(c["kind"] == "harden" for c in linearize(p, "raster"))

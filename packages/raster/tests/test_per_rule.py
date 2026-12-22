"""Phase 0 rule by rule (bake-off B4, lever A): the rule list parsed from DESIGN.md, the chain of asks,
and the coverage check."""
from types import SimpleNamespace

from raster import execlib, ollama, per_rule, rules
from raster.config import Config
from raster.spec import Project

DESIGN = """# Toy design

## 3. Canonical registry

### 3.1 Grid (`pkg/grid.py`)
- `make_grid(n: int) -> list` builds an n × n grid of zeros. The grid wraps at the edges (a torus).
- `neighbours(g, x, y) -> list` gives the 8 Moore neighbours (0 neighbours → happy).

### 3.2 Models (`pkg/models/`)
- Every model has `step()`; all randomness from `self.rng`.

**Walker** (a toy).
- *Move:* one cell per step, never onto an occupied cell.

**Grower** (another).
- *Grow:* +1 per step, capped at capacity.

### 3.3 Costs (`pkg/costs.py`, `pkg/dist.py`)
- `cost_table(v) -> list`: 2 off the diagonal.
- `dist(a, b) -> float` is symmetric.
"""

SPEC = {
    "meta": {"project": "P", "package": "pkg",
             "workers": {"strong": "m"}, "ladder": [{"worker": "strong", "think": True}]},
    "modules": [
        {"id": "P0", "tasks": [
            {"id": "P0.M1", "title": "Freeze M1 tests", "spec": "freeze M1",
             "deliverables": ["tests/test_grid.py", "tests/test_walker.py", "tests/test_grower.py",
                              "tests/test_costs.py", "tests/test_dist.py", "tests/gate_m1.py"],
             "unit_test": {"cmd": "pytest --collect-only -q tests/"}}]},
        {"id": "M1", "gate": {"id": "G1", "spec": "everything runs",
                              "integration_test": {"file": "tests/gate_m1.py", "cmd": "pytest -q tests/gate_m1.py"}},
         "tasks": [
             {"id": "M1.T1", "title": "Grid", "spec": "grid", "deliverables": ["pkg/grid.py"],
              "unit_test": {"file": "tests/test_grid.py", "cmd": "pytest -q tests/test_grid.py"}},
             {"id": "M1.T2", "title": "Walker", "spec": "walker", "deliverables": ["pkg/models/walker.py"],
              "unit_test": {"file": "tests/test_walker.py", "cmd": "pytest -q tests/test_walker.py"}},
             {"id": "M1.T3", "title": "Grower", "spec": "grower", "deliverables": ["pkg/models/grower.py"],
              "unit_test": {"file": "tests/test_grower.py", "cmd": "pytest -q tests/test_grower.py"}},
             {"id": "M1.T4", "title": "Costs", "spec": "build cost_table", "deliverables": ["pkg/costs.py"],
              "unit_test": {"file": "tests/test_costs.py", "cmd": "pytest -q tests/test_costs.py"}},
             {"id": "M1.T5", "title": "Dist", "spec": "build dist", "deliverables": ["pkg/dist.py"],
              "unit_test": {"file": "tests/test_dist.py", "cmd": "pytest -q tests/test_dist.py"}}]}]}


def _project(tmp_path, spec=SPEC):
    code = tmp_path / "code"
    (code / "designdocs").mkdir(parents=True)
    (code / "tests").mkdir()
    (code / "designdocs" / "DESIGN.md").write_text(DESIGN)
    return Project(root=tmp_path, code=code, cfg=Config(), ry={"project": "P", "package": "pkg"}, spec=spec)


def _task():
    return SPEC["modules"][0]["tasks"][0]


def test_rules_are_parsed_one_per_sentence_and_placed_by_file(tmp_path):
    rs = rules.task_rules(_project(tmp_path), _task())
    by = {r.text: r.test_file for r in rs}
    assert by["The grid wraps at the edges (a torus)."] == "tests/test_grid.py"     # sentences split
    assert any("Moore" in t and f == "tests/test_grid.py" for t, f in by.items())
    assert by["*Move:* one cell per step, never onto an occupied cell."] == "tests/test_walker.py"  # by label
    assert by["*Grow:* +1 per step, capped at capacity."] == "tests/test_grower.py"
    assert any("self.rng" in t and f == "tests/gate_m1.py" for t, f in by.items())   # whole section -> gate
    assert any("cost_table" in t and f == "tests/test_costs.py" for t, f in by.items())  # placed by task spec
    assert any("symmetric" in t and f == "tests/test_dist.py" for t, f in by.items())
    assert not any(t.startswith("**Walker**") for t in by)                 # a label alone is no rule
    assert [r.id for r in rs] == [f"M1.R{i}" for i in range(1, len(rs) + 1)]


def test_groups_never_mix_files_or_sections():
    R = rules.Rule
    rs = [R("M.R1", "a", "s1", "x"), R("M.R2", "a", "s1", "x"), R("M.R3", "b", "s1", "x"),
          R("M.R4", "b", "s2", "x")] + [R(f"M.R{i}", "c", "s3", "x") for i in range(5, 11)]
    assert [[r.id for r in g] for g in rules.groups(rs, size=4)] == [
        ["M.R1", "M.R2"], ["M.R3"], ["M.R4"], ["M.R5", "M.R6", "M.R7", "M.R8"], ["M.R9", "M.R10"]]


def test_coverage_reads_rule_marks(tmp_path):
    f = tmp_path / "test_x.py"
    f.write_text("import pytest\n\n@pytest.mark.rule('M.R1', 'M.R2')\ndef test_a():\n    pass\n\n"
                 "class TestB:\n    @pytest.mark.rule('M.R3')\n    def test_b(self):\n        pass\n")
    assert set(rules.tagged(f)) == {"M.R1", "M.R2", "M.R3"}
    rs = [rules.Rule(f"M.R{i}", "test_x.py", "s", "t") for i in (1, 3, 4)]
    assert [r.id for r in rules.uncovered(tmp_path, rs)] == ["M.R4"]


def _drive(tmp_path, monkeypatch, reply_for):
    """Run the real chain offline: the fake model answers each ask with reply_for(prompt, files)."""
    project = _project(tmp_path)
    task = _task()
    rs = rules.task_rules(project, task)
    prompts = []

    def fake_chat(host, model, messages, label="", think=None):
        prompts.append((label, messages[0]["content"]))
        return reply_for(label, messages[0]["content"], project)

    monkeypatch.setattr(ollama, "chat", fake_chat)
    monkeypatch.setattr(execlib, "run_test", lambda *a, **k: (True, "1 test collected"))
    monkeypatch.setattr(execlib, "git_commit_push", lambda *a, **k: None)
    monkeypatch.setattr(per_rule.plan_api, "plan_problems", lambda p, w: [])
    files = [d for d in task["deliverables"]]
    args = SimpleNamespace(task=task["id"])
    rc = per_rule.run(project, project, args, None, task, SPEC["meta"]["ladder"], 0,
                      "pytest --collect-only -q tests/", {}, "pkg", rs)
    return rc, prompts, rs, files, project


def _blocks(d):
    return "".join(f"=== FILE: {k} ===\n{v}\n=== END FILE ===\n" for k, v in d.items())


def _good(label, prompt, project):
    code = project.code
    if "skeleton" in label:
        return _blocks({f: "import pytest\n" for f in _task()["deliverables"]})
    if "rules" in label:
        ids = label.split("(", 1)[1].split(")", 1)[0].split(", ")
        tf = next(line.split(" in ", 1)[1].strip() for line in prompt.splitlines()
                  if line.startswith("## This step: tests for"))
        cur = (code / tf).read_text()
        add = "".join(f"\n@pytest.mark.rule('{i}')\ndef test_{i.replace('.', '_')}():\n    assert True\n" for i in ids)
        return _blocks({tf: cur + add})
    return ""                                     # spec asks: nothing to add (no file -> not accepted)


def test_the_chain_passes_when_every_rule_gets_a_test(tmp_path, monkeypatch):
    rc, prompts, rs, files, project = _drive(tmp_path, monkeypatch, _good)
    assert rc == 0
    assert rules.uncovered(project.code, rs) == []
    labels = [l for l, _ in prompts]
    assert labels[0].startswith("P0.M1 skeleton")
    assert sum("rules" in l for l in labels) == len(rules.groups(rs))
    rep = rules.rules_path(project, "P0.M1").with_suffix(".report.json")
    assert rep.exists() and '"covered": %d' % len(rs) in rep.read_text()


def test_a_reply_that_drops_a_test_is_refused_and_the_file_restored(tmp_path, monkeypatch):
    seen = {"n": 0}

    def drops(label, prompt, project):
        if "rules 2/" in label:
            seen["n"] += 1
            tf = next(line.split(" in ", 1)[1].strip() for line in prompt.splitlines()
                      if line.startswith("## This step: tests for"))
            return _blocks({tf: "import pytest\n"})       # throws away the earlier tests, tags nothing
        return _good(label, prompt, project)

    rc, prompts, rs, files, project = _drive(tmp_path, monkeypatch, drops)
    assert rc == 1 and seen["n"] == per_rule.ASK_ATTEMPTS
    missing = {r.id for r in rules.uncovered(project.code, rs)}
    assert missing == {r.id for r in rules.groups(rs)[1]}   # only that group's rules are uncovered
    assert all(r.id not in missing for r in rules.groups(rs)[0])   # the earlier tests survived


def test_a_rule_left_untagged_is_named_back_to_the_model(tmp_path, monkeypatch):
    sent = []

    def skips(label, prompt, project):
        if "rules 1/" in label and "a1" in label:
            return _blocks({rules.groups(rules.task_rules(project, _task()))[0][0].test_file: "import pytest\n"})
        return _good(label, prompt, project)

    rc, prompts, rs, files, project = _drive(tmp_path, monkeypatch, skips)
    assert rc == 0
    assert any("rules 1/" in l and "a2" in l for l, _ in prompts)


def test_feedback_names_the_untagged_rule(tmp_path, monkeypatch):
    project = _project(tmp_path)
    rs = rules.task_rules(project, _task())
    g = rules.groups(rs)[0]
    (project.code / g[0].test_file).write_text("import pytest\n")
    monkeypatch.setattr(execlib, "run_test", lambda *a, **k: (True, "ok"))
    monkeypatch.setattr(per_rule.plan_api, "plan_problems", lambda p, w: [])
    a = per_rule.Asker(project, project, SimpleNamespace(task="P0.M1"), _task(), SPEC["meta"]["ladder"], 0,
                       "pytest", {}, "pkg")
    problems = a._check([g[0].test_file], {}, g)
    assert len(problems) == len(g) and f'@pytest.mark.rule("{g[0].id}")' in problems[0]
    assert g[0].text in problems[0]


def test_off_unless_switched_on(tmp_path, monkeypatch):
    monkeypatch.delenv("RASTER_PER_RULE", raising=False)
    p = _project(tmp_path)
    assert not per_rule.enabled(p)
    spec = {**SPEC, "meta": {**SPEC["meta"], "authoring": {"per_rule": True}}}
    assert per_rule.enabled(_project(tmp_path / "b", spec))
    monkeypatch.setenv("RASTER_PER_RULE", "0")
    assert not per_rule.enabled(_project(tmp_path / "c", spec))

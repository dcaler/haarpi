"""Raster fix 10 (review 2335, 2026-12-19): frozen tests are held to the plan's interfaces."""
from __future__ import annotations

import textwrap
from types import SimpleNamespace

from raster import plan_api as A

DESIGN = textwrap.dedent("""\
    # DESIGN

    ## 2. The spine
    Words.

    ## 3. Canonical registry (names, vocabulary, signatures — every task uses exactly these)
    Every task uses exactly these.

    ### 3.1 Schema (`pkg/schema.py`)
    - `@dataclass RunMeta(run_id, seed, n_ticks, params: dict = None)`.
    - `class Logger(run_id, enabled=True)`; `emit(agent_id, tick, *, attributes=None)`.

    ### 3.2 Distances (`pkg/omspell.py`)
    - `omspell_pair(s1, s2, C, indel=1.0, expcost=0.5) -> float`.
    - `pair(a, b)` and later `pair(a, b, c)`: written two ways.

    ### 3.3 Models (`pkg/models/`)
    - `Model(seed: int, logger, params)`.

    ## 4. Architecture
    Not interfaces.
    """)
TASKS = "modules: []\n# Vocabulary and GOLDEN are named here\n"


def test_signatures_are_read_from_backticks_and_a_name_written_two_ways_is_dropped():
    s = A.signatures(DESIGN)
    assert s["RunMeta"].params == ("run_id", "seed", "n_ticks", "params")
    assert s["RunMeta"].required == ("run_id", "seed", "n_ticks")
    assert s["Logger"].required == ("run_id",)
    assert s["emit"].var_pos and "attributes" in s["emit"].params
    assert s["omspell_pair"].required == ("s1", "s2", "C")
    assert "pair" not in s


def test_the_excerpt_leads_with_the_modules_own_section_then_its_siblings_under_the_rule():
    ex = A.design_excerpt(DESIGN, ["pkg/omspell.py", "tests/test_omspell.py"])
    heads = [line for line in ex.splitlines() if line.startswith("#")]
    assert heads[0].startswith("## 3. Canonical registry")
    assert heads[1].startswith("### 3.2 Distances")
    assert any(h.startswith("### 3.1") for h in heads) and not any(h.startswith("## 4") for h in heads)
    # a subpackage matches by its folder; the package root alone matches nothing
    assert "### 3.3 Models" in A.design_excerpt(DESIGN, ["pkg/models/schelling.py"])
    assert A.design_excerpt(DESIGN, ["pkg/other.py"]) == ""


def _lint(tmp_path, body: str) -> list[str]:
    f = tmp_path / "test_x.py"
    f.write_text(textwrap.dedent(body))
    return A.lint_interfaces([f], "pkg", DESIGN, DESIGN + TASKS)


def test_calls_that_do_not_fit_the_plan_are_named(tmp_path):
    v = _lint(tmp_path, """\
        from pkg.schema import RunMeta, Logger
        from pkg import omspell
        def test_a():
            RunMeta(run_id="r", seed=1, n_steps=5)
            Logger()
            omspell.omspell_pair([(0, 1)], [(0, 1)], C, 1.0, 0.5, 9)
        """)
    assert any("RunMeta" in x and "no parameter n_steps" in x and "missing n_ticks" in x for x in v)
    assert any("Logger" in x and "missing run_id" in x for x in v)
    assert any("omspell_pair" in x and "6 positional arguments, the plan has 5" in x for x in v)


def test_calls_that_fit_and_calls_inside_pytest_raises_pass(tmp_path):
    assert _lint(tmp_path, """\
        import pytest
        from pkg.schema import RunMeta, Logger
        from pkg.omspell import omspell_pair
        def test_a():
            RunMeta("r", 1, n_ticks=3)
            Logger("r", enabled=False).emit(1, 2, 3, 4, attributes={})
            omspell_pair(a, b, C, expcost=0.25)
            with pytest.raises(TypeError):
                Logger()
            RunMeta(**kw)
        """) == []


def test_an_import_of_a_name_the_plan_never_defines_is_named(tmp_path):
    v = _lint(tmp_path, """\
        from pkg.schema import RunMeta, Vocabulary, SchellingAgent
        from tests.golden import ANYTHING
        """)
    assert v == ["test_x.py:1: imports 'SchellingAgent' from pkg.schema, a name the plan (DESIGN.md, tasks.yaml) never defines"]


def test_plan_problems_reads_only_the_files_the_attempt_wrote(tmp_path):
    code = tmp_path / "code"
    (code / "designdocs").mkdir(parents=True)
    (code / "designdocs" / "DESIGN.md").write_text(DESIGN)
    (code / "designdocs" / "tasks.yaml").write_text(TASKS)
    (code / "tests").mkdir()
    (code / "tests" / "test_new.py").write_text("from pkg.schema import Logger\nLogger()\n")
    (code / "tests" / "test_old.py").write_text("from pkg.schema import Logger\nLogger()\n")
    project = SimpleNamespace(code=code, package="pkg", spec={"modules": []})
    got = A.plan_problems(project, ["tests/test_new.py", "pkg/schema.py"])
    assert got and all(g.startswith("test_new.py") for g in got)
    assert A.plan_problems(project, ["pkg/schema.py"]) == []

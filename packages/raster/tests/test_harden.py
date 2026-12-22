"""Hardening after a module passes (bake-off B4, lever B): wrong versions of the plan's rules are
planted in the real code, and a test that catches a survivor is kept only if it passes on the code,
fails on the wrong version, and a checker agrees the rule says what it asserts."""
import json

from raster import execlib, harden, ollama
from raster.config import Config
from raster.spec import Project

DESIGN = """# Toy

## 3. Registry

### 3.1 Grower (`pkg/grower.py`)
- `grow(x: int, cap: int) -> int` adds 1 per step, capped at cap.
"""

SPEC = {
    "meta": {"project": "P", "package": "pkg", "workers": {"strong": "m", "checker": "c"},
             "ladder": [{"worker": "strong", "think": True}]},
    "modules": [
        {"id": "P0", "tasks": [{"id": "P0.M1", "title": "freeze", "spec": "s",
                                "deliverables": ["tests/test_grower.py"],
                                "unit_test": {"cmd": "pytest --collect-only -q tests/"}}]},
        {"id": "M1", "tasks": [{"id": "M1.T1", "title": "Grower", "spec": "grow", "deliverables": ["pkg/grower.py"],
                                "unit_test": {"file": "tests/test_grower.py", "cmd": "pytest -q tests/test_grower.py"}}]}]}

GOOD_TEST = ("from pkg.grower import grow\nimport pytest\n\n"
             "@pytest.mark.rule('M1.R1')\ndef test_capped():\n    assert grow(5, 5) == 5\n")
PINS_MORE = ("from pkg.grower import grow\nimport pytest\n\n"
             "@pytest.mark.rule('M1.R1')\ndef test_capped():\n    assert grow(5, 5) == 5\n")


def _project(tmp_path, blind=True):
    code = tmp_path / "code"
    for d in ("designdocs", "tests", "pkg"):
        (code / d).mkdir(parents=True)
    (code / "designdocs" / "DESIGN.md").write_text(DESIGN)
    (code / "pkg" / "__init__.py").write_text("")
    (code / "pkg" / "grower.py").write_text("def grow(x, cap):\n    return min(cap, x + 1)\n")
    (code / "tests" / "test_grower.py").write_text(
        "from pkg.grower import grow\n\ndef test_grows():\n    assert grow(1, 5) == 2\n"
        + ("" if blind else "\ndef test_cap():\n    assert grow(5, 5) == 5\n"))
    return Project(root=tmp_path, code=code, cfg=Config(), ry={"project": "P", "package": "pkg"}, spec=SPEC)


def _fake(monkeypatch, verdict="YES, it asserts the cap.", test_file=GOOD_TEST):
    seen = []

    def chat(host, model, messages, label="", think=None):
        seen.append((model, label))
        if "wrong versions" in label:
            return '```json\n[{"file": "pkg/grower.py", "old": "min(cap, x + 1)", "new": "x + 1", "why": "uncapped"}]\n```'
        if "plan check" in label:
            return verdict
        return f"=== FILE: tests/harden_m1.py ===\n{test_file}\n=== END FILE ===\n"
    monkeypatch.setattr(ollama, "chat", chat)
    monkeypatch.setattr(execlib, "git_commit_push", lambda *a, **k: None)
    return seen


def _report(project):
    return json.loads((project.root / ".haarpi/raster/harden/M1.report.json").read_text())


def test_a_survivor_gets_a_test_that_is_kept(tmp_path, monkeypatch):
    p = _project(tmp_path)
    seen = _fake(monkeypatch)
    assert harden.harden(p, p, "M1") == 0
    rep = _report(p)
    assert rep["summary"] == {"caught by a new test": 1} and len(rep["kept"]) == 1
    assert (p.code / "tests/harden_m1.py").read_text().strip() == GOOD_TEST.strip()
    assert ("c", "M1.R1 plan check") in seen                 # the checker, not the hardener, judges it
    assert (p.code / "tests/test_grower.py").read_text().count("def test_") == 1   # frozen file untouched


def test_a_test_the_checker_rejects_is_dropped(tmp_path, monkeypatch):
    p = _project(tmp_path)
    _fake(monkeypatch, verdict="NO, the rule does not say that.")
    assert harden.harden(p, p, "M1") == 0
    rep = _report(p)
    assert rep["kept"] == [] and len(rep["dropped_by_check"]) == 1
    assert not (p.code / "tests/harden_m1.py").exists()


def test_a_wrong_version_the_tests_already_catch_needs_no_test(tmp_path, monkeypatch):
    p = _project(tmp_path, blind=False)
    seen = _fake(monkeypatch)
    assert harden.harden(p, p, "M1") == 0
    assert _report(p)["summary"] == {"caught by existing tests": 1}
    assert not any("test a" in l for _, l in seen)


def test_a_test_that_fails_on_the_real_code_is_refused(tmp_path, monkeypatch):
    p = _project(tmp_path)
    _fake(monkeypatch, test_file=GOOD_TEST.replace("== 5", "== 6"))
    assert harden.harden(p, p, "M1") == 0
    rep = _report(p)
    assert rep["kept"] == [] and rep["failed_asks"] == 1
    assert rep["summary"] == {"no accepted test": 1}


def test_an_edit_that_does_not_match_the_code_is_skipped(tmp_path):
    p = _project(tmp_path)
    assert not harden.apply_edit(p.code, {"file": "pkg/grower.py", "old": "nothing like it", "new": "x"})
    assert harden._json_list('noise [{"file": "a", "old": "b", "new": "c"}] noise') == [
        {"file": "a", "old": "b", "new": "c"}]


def test_on_the_bench_tests_that_fail_on_the_code_are_set_aside(tmp_path, monkeypatch):
    p = _project(tmp_path)
    with open(p.code / "tests/test_grower.py", "a") as f:
        f.write("\ndef test_wrong_expectation():\n    assert grow(1, 5) == 3\n")
    _fake(monkeypatch)
    assert harden.harden(p, p, "M1") == 1                     # raster's own flow: refuses
    monkeypatch.setattr(harden, "SET_ASIDE_FAILING", True)
    assert harden.harden(p, p, "M1") == 0
    rep = _report(p)
    assert rep["set_aside"] == ["tests/test_grower.py::test_wrong_expectation"]
    assert len(rep["kept"]) == 1

"""An attended session has a command AND needs a person at the keyboard.

The shape this fixes, found on a real board. `rayleigh design session` was queued with no
command and booked to the human resource alone, while its description said "run: haarpi
rayleigh init". Attendance was INFERRED from having no command, so the only way to stop a
runner claiming a step was to drop its command — which left the reader retyping a verb the
task already knew, and showed Claude's time as free while a session occupied it.

What actually gates runner pickup is the RESOURCE: neither the human nor the Claude resource
has a runner attached, so an attended task carrying its command is claimed by nobody.

Runnable two ways:
    pytest tests/test_attended_sessions.py
    python tests/test_attended_sessions.py
"""

from __future__ import annotations

from haarpi import planner
from haarpi.planner import Step


_TR = {"human_resource": 1, "claude_resource": 4, "gpu_resource": 2, "cpu_resource": 3,
       }


class _Client:
    def __init__(self): self.tasks = []

    def all_tasks(self): return list(self.tasks)

    def tasks_for_project(self, pid): return [t for t in self.tasks if t["project_id"] == pid]

    def create_task(self, title, project_id, command=None, depends_on_ids=None,
                    description="", resource_id=None, duration=None, resource_ids=None):
        t = {"id": len(self.tasks) + 1, "title": title, "project_id": project_id,
             "command": command, "description": description, "depends_on_ids": depends_on_ids or [],
             "resource_ids": resource_ids if resource_ids is not None
             else ([resource_id] if resource_id else [])}
        self.tasks.append(t)
        return t


# ── the three states a step can be in ────────────────────────────────────────

def test_an_attended_step_books_the_human_and_claude():
    s = Step("haarpi ramus init", 2.0, "design session",
             resource="human", attended=True)
    assert s.human is True, "it waits for a person"
    assert s.resources == ("human", "claude")


def test_a_step_with_nothing_to_run_books_the_human_alone():
    s = Step(None, 0.15, "Review the new draft and annotate it.", resource="human")
    assert s.human is True and s.resources == ("human",)


def test_a_machine_step_books_exactly_what_it_declared():
    assert Step("haarpi rabbithole gather", 1.3, "g", resource="gpu").resources == ("gpu",)
    assert Step("haarpi rayleigh process", 1.0, "p", resource="cpu").resources == ("cpu",)


def test_a_step_must_name_its_resource():
    """There is no default. A step that says nothing used to fall through to the GPU, which
    is how `rayleigh process` — zero model calls — came to hold the scarce resource."""
    import pytest
    with pytest.raises(TypeError):
        Step("haarpi rabbithole gather", 1.3, "no resource named")


def test_every_registered_step_names_a_real_resource():
    real = {"human", "gpu", "gpus", "cpu", "claude"}      # gpus: both cards at once
    for stage, steps in planner.STAGE_STEPS.items():
        for name, st in steps.items():
            assert st.resource in real, f"{stage}:{name} declares {st.resource!r}"


def test_the_cpu_only_step_is_not_on_the_gpu():
    """`rayleigh process` runs process_outputs, which makes no model calls."""
    assert planner.STAGE_STEPS["experiments"]["process"].resource == "cpu"


# ── the registry ─────────────────────────────────────────────────────────────

def test_every_claude_launching_step_is_marked_attended():
    """These verbs launch an interactive `claude` session in the project root. A step that
    runs one and is not marked attended would be claimed by a runner and driven headlessly."""
    launches_claude = {"haarpi ramus init", "haarpi rayleigh plan",
                       "haarpi rayleigh review", "haarpi raster plan"}
    for stage, steps in planner.STAGE_STEPS.items():
        for name, s in steps.items():
            if (s.command or "") in launches_claude:
                assert s.attended, f"{stage}:{name} launches claude but is not attended"


def test_the_sessions_carry_their_commands():
    """The command belongs in the command field, not only in prose the reader retypes."""
    want = {("experiments", "review_session"): "haarpi rayleigh review",
            ("design", "design_session"):      "haarpi ramus init",
            ("build", "build_session"):        "haarpi raster plan"}
    for (stage, name), cmd in want.items():
        s = planner.STAGE_STEPS[stage][name]
        assert s.command == cmd and s.attended


def test_the_genuinely_human_steps_keep_no_command():
    """The comment gates are the person's OWN work — there is nothing to run.

    `collect` is one of them again: it is the fetching and filing alone, and the verb that
    codes what was filed into the corpus ledger runs behind it as its own runner step.
    """
    for stage, name in (("litreview", "comment"), ("paper", "comment"),
                        ("experiments", "comment"), ("deck", "comment")):
        s = planner.STAGE_STEPS[stage][name]
        assert s.command is None and not s.attended and s.resources == ("human",)


def test_collect_is_the_humans_and_the_ledger_verb_is_the_runners():
    """Fetching and filing is the person's; coding it into the ledger runs on the CPU behind
    it. As one attended step the verb went unrun (DigiPros 1677, 2026-11-18)."""
    for stage, c, l, cmd in (("litreview", "collect", "ledger", "haarpi rabbithole collect"),
                             ("design", "methods_collect", "methods_ledger",
                              "haarpi rabbithole collect methods")):
        s = planner.STAGE_STEPS[stage][c]
        assert s.command is None and s.resources == ("human",)
        v = planner.STAGE_STEPS[stage][l]
        assert v.command == cmd and v.resources == ("cpu",)
    assert planner.STAGE_STEPS["design"]["design_bind"].resources == ("human", "claude")


# ── what reaches the board ───────────────────────────────────────────────────

def test_a_queued_attended_step_lands_with_both_resources_and_its_command():
    c = _Client()
    planner.queue_chain(c, 7, "design", ["design_session"], _TR)
    t = c.tasks[0]                      # [-1] is the `haarpi next` every chain ends with
    assert t["command"] == "haarpi ramus init"
    assert sorted(t["resource_ids"]) == [1, 4]


def test_a_queued_human_step_still_books_only_the_human():
    c = _Client()
    planner.queue_chain(c, 7, "litreview", ["comment"], _TR)
    t = c.tasks[0]
    assert t["command"] is None and t["resource_ids"] == [1]


def test_a_queued_machine_step_is_unaffected():
    c = _Client()
    planner.queue_chain(c, 7, "litreview", ["gather"], _TR)
    t = c.tasks[0]
    assert t["command"] == "haarpi rabbithole gather"
    assert t["resource_ids"] == [2], "declared gpu"


def test_an_unconfigured_claude_resource_degrades_to_the_human_alone():
    """Not every install books Claude as a resource. Missing it must cost the booking, not
    the task — the session still waits for a person either way."""
    c = _Client()
    planner.queue_chain(c, 7, "design", ["design_session"],
                        {"human_resource": 1, "gpu_resource": 2})
    t = c.tasks[0]
    assert t["resource_ids"] == [1]
    assert t["command"] == "haarpi ramus init", "and it still carries its verb"


def test_create_task_still_accepts_a_single_resource():
    """The single-resource callers are not rewritten."""
    c = _Client()
    t = c.create_task("x", 1, resource_id=3)
    assert t["resource_ids"] == [3]


if __name__ == "__main__":
    import traceback
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failures = 0
    for fn in fns:
        try:
            fn()
            print(f"  PASS  {fn.__name__}")
        except Exception:  # noqa: BLE001
            failures += 1
            print(f"  FAIL  {fn.__name__}")
            traceback.print_exc()
    print(f"\n{len(fns) - failures}/{len(fns)} passed")
    raise SystemExit(1 if failures else 0)


# ── every queued command must be a verb that exists ──────────────────────────

def test_every_command_the_planner_queues_is_a_real_verb():
    """THE CHECK THAT WAS MISSING, twice in one day.

    After the ramus split, three briefs and two runtime log lines still told you to run
    `rayleigh init` — a verb that had moved. Then the design ladder queued `haarpi ramus
    design` while ramus had only `init`. Both were invisible: the registries agreed with
    themselves, the figure agreed with the registries, and nothing asked the TOOLS.

    Asks each tool's CLI to PARSE the verb rather than inspecting its parser — tools build
    their parsers differently, and a structural check quietly skipped the one tool that was
    broken. Parsing is the thing the runner will actually do.
    """
    import importlib
    import contextlib
    import io

    seen = {}
    for stage, steps in planner.STAGE_STEPS.items():
        for name, step in steps.items():
            cmd = (step.command or "").split()
            if len(cmd) < 3 or cmd[0] != "haarpi":
                continue                      # `haarpi next`, or a command-less human step
            seen.setdefault((cmd[1], cmd[2]), f"{stage}.{name}")

    missing = []
    for (tool, verb), where in sorted(seen.items()):
        try:
            cli = importlib.import_module(f"{tool}.cli")
        except ImportError:                   # tool not installed in this stack
            continue
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                cli.main([verb, "--help"])
        except SystemExit as e:
            if e.code not in (0, None):       # argparse exits 2 on an unknown verb
                missing.append(f"{where} queues `haarpi {tool} {verb}`, which {tool} rejects: "
                               f"{buf.getvalue().strip().splitlines()[-1:]}")
        except Exception:                     # noqa: BLE001 — a verb that runs rather than
            pass                              # printing help is present, which is the question
    assert not missing, "\n".join(missing)


def test_every_collect_is_followed_by_its_ledger_step():
    """Whatever chain asks for a collect — a ladder, a rework tier, a cross-stage escalation —
    the runner codes it into the ledger before anything reads the corpus."""
    assert planner.with_ledger(["gather", "collect", "audit"]) == \
        ["gather", "collect", "ledger", "audit"]
    assert planner.with_ledger(["litreview:gather", "litreview:collect", "litreview:audit"]) == \
        ["litreview:gather", "litreview:collect", "litreview:ledger", "litreview:audit"]
    assert planner.with_ledger(["methods_gather", "methods_collect", "methods_build"]) == \
        ["methods_gather", "methods_collect", "methods_ledger", "methods_build"]
    assert planner.with_ledger(["collect", "ledger", "build"]) == ["collect", "ledger", "build"]
    assert planner.with_ledger(["build", "revise"]) == ["build", "revise"]

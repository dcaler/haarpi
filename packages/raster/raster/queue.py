"""`raster queue` — linearize tasks.yaml into a single-parent trundlr task chain.

The two-level DAG (modules -> tasks + a gate) is flattened into one ordered chain:
per module, each task in order, then the module's gate; a failure auto-breaks
everything downstream (trundlr dependency_broken). Coding tasks run `raster build
<id>` on the GPU resource; gates run `raster test <id>` on the CPU resource.
"""

import os
import re

from raster import trundlr
from raster.build import resolve_rung, start_index
from raster.spec import load_project


def _cache_project_id(project, pid: int) -> None:
    """Write the resolved numeric id back into code/raster.yaml (text-replace so comments
    survive), so the next `raster queue` is a direct submit with no name lookup."""
    ry = project.code / "raster.yaml"
    if not ry.is_file():
        return
    text = ry.read_text()
    # replace only the value, preserving indentation and any trailing comment
    new = re.sub(r"(?m)^(\s*project_id:\s*)[^#\n]*?(\s*(?:#.*)?)$", rf"\g<1>{pid}\g<2>", text, count=1)
    if new != text:
        ry.write_text(new)
        print(f"[raster queue] cached project id {pid} in code/raster.yaml")


# Static run-time priors (hours) per (tier, think). One measured point —
# strong+think ≈ 1.75h (postIneq P0 authoring) — the rest are estimates, used only
# until `recent_run_hours` has real history of similar runs to replace them.
_RUN_HOURS = {
    ("worker", False): 0.25,
    ("worker", True):  0.5,
    ("strong", False): 0.5,
    ("strong", True):  1.75,
}


def recent_run_hours(worker: str, think: bool, history=None):
    """Median wall-clock of recent SIMILAR runs (same tier + think), or None when we
    have no history yet — the caller then falls back to the static prior. `history`
    is an iterable of {worker, think, hours} records (eventually harvested from
    trundlr's completed `raster:` tasks); None/empty means 'no data yet'."""
    samples = sorted(h["hours"] for h in (history or [])
                     if h.get("worker") == worker and bool(h.get("think")) == bool(think))
    return samples[len(samples) // 2] if samples else None


def estimate_hours(kind: str, worker: str, *, think: bool = False,
                   escalates: bool = False, history=None) -> float:
    if kind == "gate":
        return 0.1
    if kind == "checkpoint":
        return 1.0    # a manual human+claude review ~1h (and >0, which trundlr requires)
    # A strong-floored task starts think-OFF but is one climb from the think-on rung,
    # and the hard ones land there — so reserve it at the think-on cost up front.
    reasoning = bool(think or escalates)
    observed = recent_run_hours(worker, reasoning, history)
    if observed is not None:
        return observed
    return _RUN_HOURS.get((worker, reasoning), _RUN_HOURS[("strong", reasoning)])


def _think_budget(project, task: dict, authoring: bool):
    """(think_at_start, escalates_into_think) for a coding task. think_at_start: does
    the task's START rung reason (P0 authoring, a meta/per-task pin, or a think-on
    floor)? escalates_into_think: a think-OFF start whose very next rung flips think
    ON — one climb away (strong-floored impl), the case we budget at the think-on cost."""
    ladder = project.ladder()
    start = start_index(ladder, task.get("worker", "strong"))
    _, think_start = resolve_rung(ladder, start, task, authoring, project.meta)
    nxt = ladder[min(start + 1, len(ladder) - 1)]
    escalates = (not think_start) and bool(nxt["think"])
    return think_start, escalates


def _checkpoint_text(ck) -> str:
    """A checkpoint may be a bare prompt string or a {prompt/description, title} dict.
    The description IS the prompt — the literal instruction handed to the reviewer."""
    if isinstance(ck, dict):
        return (ck.get("prompt") or ck.get("description") or "").strip()
    return str(ck).strip()


def _checkpoint_item(cid: str, prompt: str, reviewers: list) -> dict:
    """A Layer-2 review checkpoint: a `command: null` task on the [human, claude]
    resources, sitting on a dependency edge. No automated runner claims those
    resources, so it stays `todo` and blocks everything downstream until a human
    marks it done — failing-closed with no special 'hold' primitive needed."""
    return {
        "id": cid,
        "title": f"raster: checkpoint {cid}",
        "description": prompt or f"Review checkpoint before {cid} — confirm nothing is haywire; end with go/no-go.",
        "command": None,                 # null command => no runner claims it => it blocks
        "resource": None,
        "resources": reviewers,
        "kind": "checkpoint",
        "duration": estimate_hours("checkpoint", ""),
    }


def _budgeted(duration: float, item: dict) -> float:
    """Reserve at least the task/gate's `budget:` (seconds) as the trundlr duration (hours),
    so a legitimately long gate (a GA/optimizer) gets a scheduling window matching its timeout."""
    b = item.get("budget")
    return max(duration, b / 3600.0) if b else duration


def _freeze_review_item(exec_cmd: str, cpu) -> dict:
    """The pre-queue gate node: runs once after all P0 authoring, before any implementation.
    `raster freeze-review` lints + EXECUTES red-before-green over the frozen suite and fails
    closed (non-zero => trundlr breaks the downstream chain), so the GPU build budget is spent
    only on a freeze that already cleared the cheap mechanical checks (freeze_review_gate UU/VV)."""
    return {
        "id": "freeze-review",
        "title": "raster: freeze-review",
        "description": "Pre-queue gate — lint + executed red-before-green over the frozen suite "
                       "(fails closed before any GPU build).",
        "command": f"{exec_cmd} freeze-review",
        "resource": cpu,
        "resources": [cpu],
        "kind": "gate",
        "duration": 0.25,
    }


def hardening_on(project) -> bool:
    """Lever B of bake-off B4 (Cale, 2026-12-22: after each module): on by `meta.harden: true` in
    tasks.yaml or RASTER_HARDEN=1, until B4 has measured it."""
    env = os.environ.get("RASTER_HARDEN")
    if env is not None:
        return env not in ("0", "false", "no", "")
    return bool((project.meta or {}).get("harden"))


def _harden_item(mid: str, exec_cmd: str, gpu) -> dict:
    return {
        "id": f"H{mid}",
        "title": f"raster: harden {mid}",
        "description": f"harden {mid}: plant wrong versions of the plan's rules in the passed code, "
                       f"add tests that catch them (checked against the plan)",
        "command": f"{exec_cmd} harden {mid}",
        "resource": gpu,
        "resources": [gpu],
        "kind": "harden",
        "module": mid,
        "duration": 2.0,
    }


def linearize(project, exec_cmd: str) -> list:
    res = project.execution.get("resources", {}) or {}
    gpu = res.get("gpu", project.cfg.gpu_resource)
    cpu = res.get("cpu", project.cfg.cpu_resource)
    reviewers = [r for r in (project.cfg.human_resource, project.cfg.claude_resource) if r]
    chain = []
    saw_authoring = False
    review_inserted = False
    for m in project.spec.get("modules", []) or []:
        # The freeze-review gate sits on the freeze->impl boundary: after every P0 authoring task,
        # before the first implementation module runs (and before that module's checkpoint).
        is_impl_module = not str(m.get("id", "")).startswith("P0")
        if saw_authoring and is_impl_module and not review_inserted:
            chain.append(_freeze_review_item(exec_cmd, cpu))
            review_inserted = True
        ck = m.get("checkpoint")
        if ck:                           # a review BEFORE this module's tasks run
            chain.append(dict(_checkpoint_item(m["id"], _checkpoint_text(ck), reviewers),
                              module=m["id"]))
        for t in m.get("tasks", []) or []:
            authoring = str(t.get("id", "")).startswith("P0")
            saw_authoring = saw_authoring or authoring
            think_start, escalates = _think_budget(project, t, authoring)
            chain.append({
                "id": t["id"],
                "title": f"raster: {t['id']}",
                "description": t.get("title", ""),
                "command": f"{exec_cmd} build {t['id']}",
                "resource": gpu,
                "resources": [gpu],
                "kind": "task",
                "module": m["id"],
                "depends_on": list(t.get("depends_on") or []),
                "duration": _budgeted(estimate_hours("task", t.get("worker", "strong"),
                                                     think=think_start, escalates=escalates), t),
            })
        g = m.get("gate")
        if g:
            chain.append({
                "id": g["id"],
                "title": f"raster: {g['id']}",
                "description": f"gate — {m.get('name', '')}",
                "command": f"{exec_cmd} test {g['id']}",
                "resource": cpu,
                "resources": [cpu],
                "kind": "gate",
                "module": m["id"],
                "depends_on": list(g.get("depends_on") or []),
                "duration": _budgeted(estimate_hours("gate", ""), g),
            })
        if is_impl_module and m.get("tasks") and hardening_on(project):
            chain.append(_harden_item(m["id"], exec_cmd, gpu))
    fck = project.spec.get("final_checkpoint")
    if fck:                              # a whole-system sign-off after the last module
        chain.append(_checkpoint_item("final", _checkpoint_text(fck), reviewers))
    return chain


def dependencies(chain: list) -> list[list[int]]:
    """For each chain item, the earlier items it really waits on (indexes into `chain`).

    The chain used to be one line, each item waiting on the one before, whatever `depends_on`
    said, so the GPU pool never had two raster tasks to run at once (DigiPros, 2026-12-17). Now:
    a task waits on what its `depends_on` names, its module's checkpoint, and (an implementation
    task) the freeze-review gate. A prerequisite in ANOTHER module is reached through that
    module's gate, when it has one: its work is trusted only once the gate has passed. A gate
    waits on its module's tasks; a checkpoint on what its module's tasks need from outside it;
    freeze-review on all of Phase 0; the final checkpoint on every gate. Each build runs in its
    own worktree (raster/worktree.py), so tasks that do not depend on each other can run side
    by side."""
    at = {}
    for i, c in enumerate(chain):
        if c["kind"] in ("task", "gate") or c["id"] == "freeze-review":
            at[c["id"]] = i
    module_of = {c["id"]: c["module"] for c in chain if c["kind"] == "task"}
    tasks_of, gate_of, ck_of, harden_of = {}, {}, {}, {}
    for i, c in enumerate(chain):
        if c["kind"] == "harden":
            harden_of[c["module"]] = i
        if c["kind"] == "task":
            tasks_of.setdefault(c["module"], []).append(i)
        elif c["kind"] == "gate" and c.get("module"):
            gate_of[c["module"]] = i
        elif c["kind"] == "checkpoint" and c.get("module"):
            ck_of[c["module"]] = i
    fr = at.get("freeze-review")

    def resolve(dep: str, mid: str | None) -> list[int]:
        if dep in module_of:                                  # a task
            other = module_of[dep]
            if other != mid and other in harden_of:           # trusted once hardened
                return [harden_of[other]]
            if other != mid and other in gate_of:
                return [gate_of[other]]
            return [at[dep]]
        if dep in at:                                         # a gate (or freeze-review)
            return [at[dep]]
        if dep in tasks_of:                                   # a module
            if dep in harden_of:
                return [harden_of[dep]]
            return [gate_of[dep]] if dep in gate_of else list(tasks_of[dep])
        return []                                             # unknown: `raster lint` names it

    def external(mid: str) -> list[int]:
        own = set(tasks_of.get(mid, []))
        out = []
        for j in tasks_of.get(mid, []):
            out += [k for d in chain[j].get("depends_on", []) for k in resolve(d, mid) if k not in own]
        return out

    deps: list[list[int]] = []
    for i, c in enumerate(chain):
        mid = c.get("module")
        impl = bool(mid) and not str(mid).startswith("P0")
        if c["kind"] == "task":
            d = [k for dep in c.get("depends_on", []) for k in resolve(dep, mid)]
            if mid in ck_of:
                d.append(ck_of[mid])
            if impl and fr is not None:
                d.append(fr)
        elif c["kind"] == "gate" and c["id"] != "freeze-review":
            d = list(tasks_of.get(mid, [])) + [k for dep in c.get("depends_on", [])
                                               for k in resolve(dep, mid)]
        elif c["kind"] == "harden":
            d = [gate_of[mid]] if mid in gate_of else list(tasks_of.get(mid, []))
        elif c["id"] == "freeze-review":
            d = [j for m, js in tasks_of.items() if str(m).startswith("P0") for j in js]
            d += [g for m, g in gate_of.items() if str(m).startswith("P0")]
        elif c["kind"] == "checkpoint" and mid:
            d = external(mid) + ([fr] if impl and fr is not None else [])
        else:                                                 # the final checkpoint
            d = (list(gate_of.values()) + list(harden_of.values())) or [j for js in tasks_of.values() for j in js]
        d = sorted({k for k in d if k != i})
        if not d and i:
            d = [i - 1] if c["kind"] == "checkpoint" else []
        bad = [k for k in d if k > i]
        if bad:
            raise ValueError(f"{c['id']} depends on {[chain[k]['id'] for k in bad]}, which come "
                             f"later in tasks.yaml: order the modules so prerequisites come first")
        deps.append(d)
    return deps


def run_queue(args) -> int:
    project = load_project(args.dir)
    exec_cmd = args.exec_cmd or os.environ.get("RASTER_EXEC_CMD", "haarpi raster")
    chain = linearize(project, exec_cmd)
    if not chain:
        print("[raster queue] tasks.yaml has no modules yet — run `raster plan` first.")
        return 1

    checkpoints = [c for c in chain if c["kind"] == "checkpoint"]
    if checkpoints and not (project.cfg.human_resource and project.cfg.claude_resource):
        print("[raster queue] WARNING: this spec declares review checkpoints, but "
              "human_resource/claude_resource are unset in ~/.config/raster/config.toml.\n"
              "  Checkpoints will be queued with no reviewer resources — they still block "
              "downstream, but won't show up as anyone's task. Set both to fix.")

    try:
        deps = dependencies(chain)
    except ValueError as e:
        print(f"[raster queue] {e}")
        return 1

    if args.dry_run:
        total = sum(c["duration"] for c in chain)
        print(f"{len(chain)} tasks ({len(checkpoints)} checkpoint(s), ~{total:.2f}h), "
              f"exec_cmd={exec_cmd!r}:\n")
        for i, c in enumerate(chain):
            dep = ",".join(chain[k]["id"] for k in deps[i]) or "—"
            resv = ",".join(map(str, c.get("resources") or [])) or "—"
            cmd = c["command"] or "MANUAL REVIEW (human+claude) — blocks until signed off"
            print(f"  {c['title']:26} res={resv:5}  {c['duration']:.2f}h  "
                  f"dep={dep:10}  [{cmd}]")
        return 0

    pid_raw = project.trundlr_project_id()
    if not pid_raw:
        print("[raster queue] no trundlr project id — set trundlr.project_id in code/raster.yaml.")
        return 1
    api = project.cfg.trundlr_api

    # trundlr keys projects by a NUMERIC id. The init default is the project NAME, so resolve
    # it to an id (creating the project if it doesn't exist yet) and cache the id for next time.
    if str(pid_raw).isdigit():
        pid = int(pid_raw)
    else:
        try:
            pid, created = trundlr.resolve_project_id(
                api, str(pid_raw), folder=str(project.root),
                description=project.description or None)
        except trundlr.TrundlrError as e:
            print(f"[raster queue] could not resolve trundlr project {pid_raw!r}: {e}")
            return 1
        print(f"[raster queue] {'created' if created else 'found'} trundlr project "
              f"{pid_raw!r} -> id {pid}")
        _cache_project_id(project, pid)

    try:
        trundlr.set_project_directory(api, pid, str(project.root))
        print(f"[raster queue] set project {pid} directory -> {project.root}")
    except Exception as e:
        print(f"[raster queue] warning: could not set project_directory: {e}")

    prev_id = None
    ids: list[int] = []
    for i, c in enumerate(chain):
        try:
            created = trundlr.create_task(api, {
                "title": c["title"],
                "description": c["description"],
                "command": c["command"],          # null for checkpoints => no runner claims it
                "project_id": pid,
                "resource_ids": c.get("resources") or [c["resource"]],
                "depends_on_ids": [ids[k] for k in deps[i]],
                "duration": c["duration"],
                "status": "todo",
            })
        except trundlr.TrundlrError as e:
            where = f"after {prev_id}" if prev_id else "on the first task"
            print(f"[raster queue] FAILED creating {c['id']} ({where}): {e}")
            print(f"[raster queue] aborted — {'no' if not prev_id else 'a partial chain of'} "
                  f"tasks were created; fix the cause and re-run.")
            return 1
        prev_id = created["id"]
        ids.append(prev_id)
        print(f"[raster queue] created #{prev_id:<4} {c['title']}")

    print(f"[raster queue] done — {len(chain)} tasks chained under project {pid}")
    return 0

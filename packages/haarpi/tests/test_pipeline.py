"""End-to-end pipeline verbs against fake trundlr + fake Ollama servers.

init queues the opening chain; a clean markup mints a release and advances the
DAG; a dirty markup is classified and queued as a self-feeding rework chain;
the loop guard refuses to plan one annotation set twice.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from haarpi import planner, project, trundlr
from packages.haarpi.tests.test_release_gate import _make_markup


class FakeTrundlr(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/projects/"):
            self._json(self.server.projects)
        elif self.path.startswith("/api/tasks/"):
            self._json(self.server.tasks)
        else:
            self._json({}, 404)

    def do_POST(self):
        self.server.posts.append(self.path)
        if self.path.startswith("/api/schedule/reflow"):
            self._json({})
            return
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n))
        if self.path.startswith("/api/projects/"):
            body["id"] = len(self.server.projects) + 1
            self.server.projects.append(body)
        else:
            body["id"] = len(self.server.tasks) + 1
            body.setdefault("status", "todo")
            self.server.tasks.append(body)
        self._json(body)

    def do_PATCH(self):
        self.send_response(204)
        self.end_headers()


class FakePlannerOllama(BaseHTTPRequestHandler):
    """Streams one canned JSON classification (server.reply)."""

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        self.rfile.read(n)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        self.wfile.write(json.dumps(
            {"message": {"content": self.server.reply}}).encode() + b"\n")
        self.wfile.write(json.dumps({"done": True, "eval_count": 1,
                                     "eval_duration": 1}).encode() + b"\n")


@pytest.fixture()
def servers(tmp_path, monkeypatch):
    tr = ThreadingHTTPServer(("127.0.0.1", 0), FakeTrundlr)
    tr.projects, tr.tasks, tr.posts = [], [], []
    ol = ThreadingHTTPServer(("127.0.0.1", 0), FakePlannerOllama)
    ol.reply = json.dumps({"tier": "gap_fill", "assessment": "needs more on X",
                           "gather_topics": ["X"]})
    for s in (tr, ol):
        threading.Thread(target=s.serve_forever, daemon=True).start()

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    cfgdir = tmp_path / "cfg" / "haarpi"
    cfgdir.mkdir(parents=True)
    (cfgdir / "config.toml").write_text(f"""
[ollama]
url = "http://127.0.0.1:{ol.server_address[1]}"
coordinator = "m"
worker = "w"

[trundlr]
url = "http://127.0.0.1:{tr.server_address[1]}"
gpu_resource = 2
cpu_resource = 3
human_resource = 1
claude_resource = 4
""")
    yield tr, ol
    tr.shutdown()
    ol.shutdown()


@pytest.fixture()
def proj(tmp_path, servers):
    root = tmp_path / "260812_myproject"
    root.mkdir()
    rc = planner.run_init(root, name="myproject", short_title="myproj",
                          brief="test brief", initials="DCR", priority=2)
    assert rc == 0
    return root


def test_a_chain_is_queued_with_one_reflow_not_one_per_task(proj, servers):
    """trundlr re-flows the board after every write unless told not to (2026-11-13): the
    opening chain's tasks skip it, and one re-flow follows them."""
    tr, _ = servers
    task_posts = [p for p in tr.posts if p.startswith("/api/tasks/")]
    assert len(task_posts) == len(tr.tasks) > 1
    assert all(p.endswith("?skip_reflow=true") for p in task_posts)
    assert tr.posts.count("/api/schedule/reflow") == 1
    assert tr.posts[-1] == "/api/schedule/reflow"


def test_init_writes_manifest_scaffold_and_opening_chain(proj, servers):
    tr, _ = servers
    m = project.load_manifest(proj)
    assert m.trundlr_project_id == 1 and m.short_title == "myproj"
    # the answered priority reaches trundlr and is remembered for a later `queue`
    assert tr.projects[0]["priority"] == 2 and m.trundlr_priority == 2
    assert (proj / "litReview" / "output").is_dir()
    assert (proj / ".haarpi" / "plans").is_dir()
    titles = [t["title"] for t in tr.tasks]
    # a new review is grounded claim by claim (2026-11-13): questions and topics are settled
    # with the person first, and the chain ends in `cards-plan`, which queues the grounding,
    # its gate and the `next` behind it once the corpus is built
    assert titles == ["rabbithole topics 1", "rabbithole topics-review 1",
                      "rabbithole topics-apply 1", "rabbithole gather 1", "rabbithole collect 1",
                      "rabbithole ledger 1", "rabbithole audit 1", "rabbithole build 1", "rabbithole cards-plan 1"]
    cfg = yaml.safe_load((proj / "litReview" / "litrev.yaml").read_text())
    assert cfg["report_format"] == "facts" and cfg["questions"] == []
    # chained, umbrella-form commands, human steps command-less
    assert tr.tasks[1]["depends_on_ids"] == [tr.tasks[0]["id"]]
    assert tr.tasks[0]["command"] == "haarpi rabbithole topics"
    assert "command" not in tr.tasks[1]                            # the person reviews the page
    assert tr.tasks[2]["command"] == "haarpi rabbithole topics --apply"
    assert tr.tasks[8]["command"] == "haarpi ground"


def test_init_does_not_publish_runnable_work_before_the_project_exists(
        tmp_path, servers, monkeypatch):
    """A queued `rabbithole gather` is claimable the instant it is POSTed.

    init used to queue the chain BEFORE scaffolding, so a runner idle at that moment took the
    gather and died on "No litrev.yaml found in litReview" one second later — and, unable to
    record a failure that finished before its own scheduled start, held the task in_progress and
    stopped every other task on its resource (humanTraject, 2026-08-31). Registering the trundlr
    PROJECT first is fine; it creates no runnable work.
    """
    root = tmp_path / "260831_racy"
    root.mkdir()
    seen = {}
    real = planner.queue_chain

    def spy(*a, **kw):
        seen["litrev"] = (root / "litReview" / "litrev.yaml").is_file()
        seen["manifest"] = (root / project.MANIFEST).is_file()
        seen["output_dir"] = (root / "litReview" / "output").is_dir()
        return real(*a, **kw)

    monkeypatch.setattr(planner, "queue_chain", spy)
    assert planner.run_init(root, name="racy", short_title="racy", brief="b",
                            initials="DCR", priority=2) == 0
    assert seen["litrev"], "the gather was queued before litrev.yaml existed"
    assert seen["manifest"], "the gather was queued before haarpi.yaml existed"
    assert seen["output_dir"], "the gather was queued before its output dir existed"


def test_init_still_records_the_trundlr_id_it_registered_before_scaffolding(tmp_path, servers):
    """The manifest is saved after the id is known, so splitting register from queue must not
    lose it."""
    root = tmp_path / "260831_ided"
    root.mkdir()
    assert planner.run_init(root, name="ided", short_title="ided", brief="b",
                            initials="DCR", priority=2) == 0
    assert project.load_manifest(root).trundlr_project_id == 1


def test_init_that_cannot_reach_trundlr_still_scaffolds_the_project(tmp_path, servers,
                                                                    monkeypatch):
    """A queue failure must not cost the project its directories: the scaffold now happens
    before the queueing, so an unreachable server leaves a usable project behind."""
    root = tmp_path / "260831_offline"
    root.mkdir()

    def boom(*a, **kw):
        raise trundlr.TrundlrError("connection refused")

    monkeypatch.setattr(planner, "queue_chain", boom)
    assert planner.run_init(root, name="offline", short_title="offline", brief="b",
                            initials="DCR", priority=2) == 0
    assert (root / "litReview" / "litrev.yaml").is_file()
    assert (root / "litReview" / "output").is_dir()
    assert (root / ".haarpi" / "plans").is_dir()


def test_init_asks_priority_and_defaults_to_trundlrs_own_band(tmp_path, servers,
                                                              monkeypatch):
    """Unanswered, a new project takes trundlr's default band — it does not barge in
    at priority 1 ahead of everything already queued."""
    tr, _ = servers
    root = tmp_path / "260814_asked"
    root.mkdir()
    asked: list[str] = []

    def fake_input(prompt=""):
        asked.append(prompt)
        return ""            # accept every offered default

    monkeypatch.setattr("builtins.input", fake_input)
    assert planner.run_init(root, name="asked", short_title="asked",
                            brief="b", initials="DCR") == 0
    assert any("priority" in p for p in asked)
    assert tr.projects[0]["priority"] == trundlr.PRIORITY_DEFAULT
    assert project.load_manifest(root).trundlr_priority == trundlr.PRIORITY_DEFAULT


def test_init_reads_a_pasted_multiparagraph_brief_without_spilling(
        tmp_path, servers, monkeypatch):
    """A pasted multi-line brief is consumed whole — every line up to the `.`/EOF
    terminator, blank paragraph breaks included — so its later paragraphs never fall
    through into the initials/priority prompts. This is the paste corruption that once
    split a brief across `brief` and `initials`."""
    tr, _ = servers
    root = tmp_path / "260801_pasted"
    root.mkdir()
    # brief lines (with a paragraph break) → sentinel → initials → priority(default)
    # → research questions → sentinel
    feed = iter(["para one of the brief", "", "para two of the brief", ".",
                 "JQ", "", "Why does it happen?", "."])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(feed))
    assert planner.run_init(root, name="pasted", short_title="pasted") == 0
    m = project.load_manifest(root)
    assert m.brief == "para one of the brief\n\npara two of the brief"
    assert m.initials == "JQ"          # the 2nd paragraph did NOT leak here
    cfg = yaml.safe_load((root / "litReview" / "litrev.yaml").read_text())
    assert cfg["questions"] == ["Why does it happen?"]


def test_init_multiline_brief_ends_on_eof(tmp_path, servers, monkeypatch):
    """Ctrl-D (EOF) is an equally valid terminator for the pasted brief."""
    tr, _ = servers
    root = tmp_path / "260801_eof"
    root.mkdir()
    calls = iter(["only paragraph"])

    def fake_input(prompt=""):
        try:
            return next(calls)
        except StopIteration:
            raise EOFError
    monkeypatch.setattr("builtins.input", fake_input)
    assert planner.run_init(root, name="eof", short_title="eof",
                            initials="DCR", priority=2) == 0
    assert project.load_manifest(root).brief == "only paragraph"


def test_init_clamps_a_priority_trundlr_would_reject(tmp_path, servers):
    """Trundlr accepts 1..4. A typo lands in range instead of failing the init."""
    tr, _ = servers
    root = tmp_path / "260814_clamped"
    root.mkdir()
    assert planner.run_init(root, name="clamped", short_title="clamped", brief="b",
                            initials="DCR", priority=9) == 0
    assert tr.projects[0]["priority"] == trundlr.PRIORITY_MAX


def test_a_litreview_docx_is_no_longer_markup(proj, servers):
    """A literature review is gated on its claims page now (test_claims_gate.py); an old
    narrative draft left marked up in litReview/output is history, not work to plan."""
    tr, _ = servers
    m = project.load_manifest(proj)
    out = m.output_dir(proj, "litreview")
    markup = out / "260710_myproj_litreview_ra_DCR.docx"
    _make_markup(markup, resolved=True, tracked=True)
    assert planner.find_finished_markup(proj, m) is None
    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    assert len(tr.tasks) == before and markup.exists()
    assert project.latest_release(proj, m, "litreview") is None


_NARRATIVE_RETIRED = pytest.mark.skip(
    reason="2026-11-13: a litreview docx is no longer markup, so the narrative rework path "
           "(decompose -> chain_from_tasks) is unreachable; kept for the methods-review redesign")


def _narrative(root):
    """Turn a freshly inited (fact-base) review back into a narrative one."""
    from rabbithole import config as rh
    cfg = rh.load_project(root)
    cfg.report_format = "narrative"
    rh.save_project(cfg, root)


@_NARRATIVE_RETIRED
def test_dirty_markup_classifies_queues_and_loop_guards(proj, servers):
    tr, ol = servers
    _narrative(proj)
    # litreview now decomposes into a per-comment task list; a 'sources' task yields gap_fill.
    ol.reply = json.dumps({"tasks": [{"comments": [1], "need": "sources", "query": "X"}]})
    m = project.load_manifest(proj)
    out = m.output_dir(proj, "litreview")
    markup = out / "260710_myproj_litreview_ra_DCR.docx"
    _make_markup(markup, resolved=False)                         # unresolved ask

    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    new = [t["title"] for t in tr.tasks[before:]]
    # gap_fill chain, cycle 2: new sources are audited then EMBEDDED (`build`) before revise,
    # which loads a cached corpus and no longer embeds.
    assert new == ["rabbithole gather 2", "rabbithole collect 2", "rabbithole ledger 2", "rabbithole audit 2",
                   "rabbithole build 2", "rabbithole revise 2", "rabbithole mindmap 2",
                   "rabbithole comment 2", "rabbithole next 2"]
    entry = [e for e in project.list_plans(proj) if e.get("type") == "plan"][-1]
    assert entry["tier"] == "gap_fill" and entry["annotation_hash"]

    # the loop guard: same annotation set is never planned twice
    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    assert len(tr.tasks) == before


def test_status_reports_stage_states(proj, capsys):
    capsys.readouterr()
    assert planner.run_status(proj) == 0
    outp = capsys.readouterr().out
    assert "litreview" in outp and "open" in outp
    assert "waiting" in outp                                     # downstream stages gated


@_NARRATIVE_RETIRED
def test_redirection_runs_hands_free_by_default(proj, servers):
    """The author's COMMENTS are the gate. By default (confirm_tiers empty) even a redirection
    queues its fix chain with NO 'approve plan' task — the head is the first real step."""
    tr, ol = servers
    # a 'redirect' task derives tier=redirection (and steers gather at its query).
    ol.reply = json.dumps({"tasks": [{"comments": [1], "need": "redirect", "query": "Y"}]})
    m = project.load_manifest(proj)
    markup = m.output_dir(proj, "litreview") / "260710_myproj_litreview_ra_DCR.docx"
    _make_markup(markup, resolved=False)

    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    new = tr.tasks[before:]
    assert not any(t["title"].startswith("rabbithole approve") for t in new)  # no gate
    assert new[0]["command"].startswith("haarpi rabbithole")   # head is the first real step
    assert "depends_on_ids" not in new[0]                        # nothing gates the head


@_NARRATIVE_RETIRED
def test_confirm_tiers_can_gate_a_chain_when_opted_in(proj, servers, monkeypatch):
    """The knob is retained: set confirm_tiers and the 'approve plan' human gate returns at the
    head of that tier's chain."""
    tr, ol = servers
    cfg = planner.pipeline_config()
    cfg.setdefault("planner", {})["confirm_tiers"] = ["redirection"]
    monkeypatch.setattr(planner, "pipeline_config", lambda: cfg)
    ol.reply = json.dumps({"tasks": [{"comments": [1], "need": "redirect", "query": "Y"}]})
    m = project.load_manifest(proj)
    markup = m.output_dir(proj, "litreview") / "260710_myproj_litreview_ra_DCR.docx"
    _make_markup(markup, resolved=False)

    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    new = tr.tasks[before:]
    assert new[0]["title"].startswith("rabbithole approve")     # confirm_tiers head
    assert "command" not in new[0]                             # human, command-less
    assert new[1]["depends_on_ids"] == [new[0]["id"]]             # chain gated behind it
    assert "gather topics: Y" in new[0]["description"]         # the human reads the plan


def test_paper_markup_escalates_upstream_literature(proj, servers):
    tr, ol = servers
    ol.reply = json.dumps({"tier": "upstream_literature",
                           "assessment": "claims need citation support",
                           "gather_topics": ["Schelling dynamics"]})
    m = project.load_manifest(proj)
    markup = m.output_dir(proj, "paper") / "260710_myproj_ra_DCR.docx"
    _make_markup(markup, resolved=False)

    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    steps = [t["title"].rsplit(" ", 1)[0] for t in tr.tasks[before:]]
    # cross-stage chain: new sources are carded and grounded, and the claims gate (queued by
    # `haarpi ground`) decides what comes back to the paper
    assert steps == ["rabbithole gather", "rabbithole collect", "rabbithole ledger",
                     "rabbithole audit",
                     "rabbithole build", "rabbithole cards-plan"]
    assert tr.tasks[-1]["command"] == "haarpi ground"
    assert tr.tasks[before]["command"].startswith("haarpi rabbithole")


def test_release_refreshes_idle_downstream_stage(proj, servers):
    tr, _ = servers
    m = project.load_manifest(proj)
    from haarpi import redline
    # the litreview is released, and the paper already produced a release (idle, nothing in flight)
    _make_markup(m.output_dir(proj, "litreview") / "260709_myproj_litreview.docx", resolved=True)
    paper_rel = m.output_dir(proj, "paper") / "260709_myproj.docx"
    _make_markup(paper_rel, resolved=True)
    redline.mint_release(paper_rel, paper_rel, md_sibling=False)  # normalize in place

    markup = m.output_dir(proj, "design") / "260710_myproj_prereg_ra_DCR.docx"
    _make_markup(markup, resolved=True)
    before = len(tr.tasks)
    assert planner.run_next(proj) == 0                          # mints the prereg

    titles = [t["title"] for t in tr.tasks[before:]]
    assert any(t.startswith("raconteur revise") for t in titles)    # staleness re-fired paper
    entry = [e for e in project.list_plans(proj) if e.get("type") == "refresh"][-1]
    assert entry["stage"] == "paper" and entry["bindings"].get("design")


def test_reordered_ladder_puts_design_before_build(proj):
    """The experiment DESIGN (preregistration) is its own stage, before build, in its own
    directory; build and experiments both depend on it."""
    m = project.load_manifest(proj)
    assert list(m.stages) == ["litreview", "design", "build", "experiments", "paper", "deck"]
    assert m.stages["design"]["inputs"] == ["litreview"]
    assert m.stages["design"]["dir"] == "design"
    assert m.stages["design"]["infix"] == "prereg"
    assert "design" in m.stages["build"]["inputs"]
    assert "design" in m.stages["experiments"]["inputs"]
    assert (proj / "design" / "output").is_dir()          # own workspace, scaffolded


def test_dirty_prereg_reopens_the_binding_session(proj, servers):
    """A prereg annotation that isn't clean re-opens the session that WROTE the prereg —
    `ramus design` — not `ramus init`, which renders a scope and would send the design back
    to the start of its ladder."""
    tr, ol = servers
    ol.reply = json.dumps({"tier": "revise", "assessment": "tighten E2's metric"})
    m = project.load_manifest(proj)
    markup = m.output_dir(proj, "design") / "260710_myproj_prereg_ra_DCR.docx"
    _make_markup(markup, resolved=False)

    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    new = tr.tasks[before:]
    assert new[0]["title"].startswith("ramus design_bind")
    # Attended: yours to run, and it carries the verb rather than making you
    # retype it. What keeps a runner off it is the RESOURCE — neither the human
    # nor the Claude resource has one attached.
    assert new[0]["command"] == "haarpi ramus design"
    assert sorted(new[0]["resource_ids"]) == [1, 4]                         # attended session, yours


def test_legacy_rayleigh_design_titles_still_parse_to_design():
    """rayleigh OWNED both stages until the ramus split, and the board is full of titles
    saying so. They must still resolve to `design`, or the planner loses the realised-duration
    history and the in-flight check for every design task ever queued."""
    assert planner._parse_title("rayleigh design_session 2")[0] == "design"
    assert planner._parse_title("ramus design_session 2")[0] == "design"
    assert planner._parse_title("rayleigh process 2")[0] == "experiments"
    assert planner._parse_title("rayleigh review_session 3")[0] == "experiments"


def test_clean_methods_mints_build_and_opens_experiments(proj, servers):
    """raster's methods digest, rendered to a docx, mints the build stage on a clean read and
    unlocks experiments — the build rung is no longer unwired."""
    tr, _ = servers
    m = project.load_manifest(proj)
    # build's inputs (litreview + design) already released
    for stage, infix in (("litreview", "litreview"), ("design", "prereg")):
        rel = m.output_dir(proj, stage) / f"260710_myproj_{infix}.docx"
        _make_markup(rel, resolved=True)                      # token-free name == a release
    markup = m.output_dir(proj, "build") / "260710_myproj_methods_ra_DCR.docx"
    _make_markup(markup, resolved=True, tracked=True)         # clean methods review

    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    assert project.latest_release(proj, m, "build") is not None     # build minted
    # experiments opens with the interactive `rayleigh plan` session (executable experiments)
    opened = [t for t in tr.tasks[before:] if t["title"] == "rayleigh executable experiments"]
    assert opened and "rayleigh plan" in opened[0]["description"]


def test_dirty_methods_reopens_the_build_session(proj, servers):
    """An annotation on the methods digest re-opens the attended build session (raster
    re-builds and re-emits) — mirrors design's design_session."""
    tr, ol = servers
    ol.reply = json.dumps({"tier": "revise", "assessment": "the frozen test for E2 is wrong"})
    m = project.load_manifest(proj)
    markup = m.output_dir(proj, "build") / "260710_myproj_methods_ra_DCR.docx"
    _make_markup(markup, resolved=False)

    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    new = tr.tasks[before:]
    assert new[0]["title"].startswith("raster build_session")
    # Attended: yours to run, and it carries the verb rather than making you
    # retype it. What keeps a runner off it is the RESOURCE — neither the human
    # nor the Claude resource has one attached.
    assert new[0]["command"] == "haarpi raster plan"
    assert sorted(new[0]["resource_ids"]) == [1, 4]                            # attended session, yours
    assert "raster" in new[0]["description"]


def test_experiments_extend_escalates_to_attended_review(proj, servers):
    tr, ol = servers
    ol.reply = json.dumps({"tier": "extend", "assessment": "needs more seeds"})
    m = project.load_manifest(proj)
    markup = m.output_dir(proj, "experiments") / "260710_myproj_results_ra_DCR.docx"
    _make_markup(markup, resolved=False)

    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    new = tr.tasks[before:]
    assert new[0]["title"].startswith("rayleigh review_session")
    # Attended: yours to run, and it carries the verb rather than making you
    # retype it. What keeps a runner off it is the RESOURCE — neither the human
    # nor the Claude resource has one attached.
    assert new[0]["command"] == "haarpi rayleigh review"
    assert sorted(new[0]["resource_ids"]) == [1, 4]                              # attended session, yours


def test_manifest_round_trips_deck_formats(tmp_path):
    m = project.Manifest(name="x", short_title="x", brief="b",
                         deck_formats=["shorttalk", "longtalk"])
    project.save_manifest(m, tmp_path)
    assert project.load_manifest(tmp_path).deck_formats == ["shorttalk", "longtalk"]


def test_old_manifest_gains_deck_stage_and_empty_formats_on_load(tmp_path):
    """A manifest written before the deck stage existed loads WITH it (DEFAULT_STAGES merge) and an
    empty deck_formats — migration is by load, no rewrite needed."""
    (tmp_path / project.MANIFEST).write_text(
        "name: old\nshort_title: old\nbrief: b\n"
        "stages:\n  litreview:\n    dir: litReview\n")
    m = project.load_manifest(tmp_path)
    assert "deck" in m.stages and m.stages["deck"]["tool"] == "razzle"
    assert m.deck_formats == []


def _human_client(tr):
    return trundlr.TrundlrClient(f"http://127.0.0.1:{tr.server_address[1]}")


def test_deck_opens_with_the_interview_and_a_next_behind_it(proj, servers):
    """WHICH deck deliverables exist is itself a human choice, made in the interview — so the
    stage cannot queue its own authoring when it opens. It opens the way every other chain in
    the pipeline ends: with `haarpi next`, which reads the config the interview wrote."""
    tr, _ = servers
    cfg = {"human_resource": 1, "gpu_resource": 2, "runner_resource": 2}
    for fmts in ([], ["shorttalk", "longtalk"]):
        m = project.load_manifest(proj)
        m.deck_formats = fmts
        before = len(tr.tasks)
        planner._open_deck(_human_client(tr), m, cfg)
        new = tr.tasks[before:]
        assert len(new) == 2                          # never a task per format: none are known yet

        configure, nxt = new
        assert "configure" in configure["title"]
        assert "razzle interview" in configure["description"]   # the pure-python interview
        assert "command" not in configure                       # attended: the human runs it
        assert configure["resource_ids"] == [1]

        assert nxt["command"] == "haarpi next"
        assert nxt["depends_on_ids"] == [configure["id"]]          # cannot read a config not yet written


def test_next_queues_one_deck_chain_per_configured_format(proj, servers):
    """That `haarpi next` is where the per-format work appears — one chain each, NAMED BY VENUE,
    so every deck gets its own title, its own duration history, and its own pass through the
    gate. The venue is what a deck is for; the format is a property of the talk."""
    tr, _ = servers
    cfg = {"human_resource": 1, "gpu_resource": 2, "runner_resource": 2}
    m = project.load_manifest(proj)
    m.deck_formats = ["shorttalk", "longtalk"]
    m.decks = {"shorttalk": {"venue": "ISMIR"}, "longtalk": {"venue": "CSS2026"}}
    project.record_plan(proj, {"type": "opened", "stage": "deck"})

    client = _human_client(tr)
    assert planner._queue_deck_formats(proj, m, client, cfg) == ["ISMIR", "CSS2026"]
    titles = [t["title"] for t in tr.tasks]
    for venue in ("ISMIR", "CSS2026"):
        assert any("author" in t and venue in t for t in titles)
        assert any("comment" in t and venue in t for t in titles)
    # the authoring command is told which deck it is writing, by venue
    authored = [t for t in tr.tasks if "author" in t["title"]]
    assert {t["command"] for t in authored} == {
        "haarpi razzle deck --venue ISMIR", "haarpi razzle deck --venue CSS2026"}

    # idempotent: `haarpi next` runs at the end of every chain, so this is reached constantly
    assert planner._queue_deck_formats(proj, m, client, cfg) == []


def test_a_deck_rework_is_told_which_deck_it_is_re_authoring(proj):
    """A deck lives in slides/<venue>/, like a manuscript lives in paper/<venue>/. A rework not
    told the venue would re-author whichever deck `--format` happens to default to."""
    step = planner.STAGE_STEPS["deck"]["deck_session"]
    assert not step.human and step.resource == "gpu"
    assert planner._venued(step.command, "CSS2026").endswith("--venue CSS2026")
    # the same flag the manuscript verbs take — one venue vocabulary across the pipeline
    assert planner._venued("haarpi raconteur draft", "jasss").endswith("--venue jasss")


def test_submission_assembled_recognises_built_submissions():
    assert planner._submission_assembled("assembled  (no PDF; template ready)")
    assert planner._submission_assembled("packaged   260901_x_submission.docx")
    assert not planner._submission_assembled("pending    (no template)")


def test_deck_trigger_waits_for_an_assembled_submission(proj, monkeypatch):
    """The deck opens on submission-assembled (paper finished + venue committed), not a bare
    manuscript release — a built submission for a selected venue is what flips the gate."""
    m = project.load_manifest(proj)
    monkeypatch.setattr(planner, "_selected_venues", lambda root: ["css2026"])
    assert not planner._has_assembled_submission(proj, m)          # nothing built yet
    sub = m.stage_dir(proj, "paper") / "submission" / "css2026"
    sub.mkdir(parents=True)
    (sub / "draft.tex").write_text("x")                            # assembled (uncompiled)
    assert planner._has_assembled_submission(proj, m)


def test_run_queue_registers_and_queues_for_late_trundlr(tmp_path, servers):
    tr, _ = servers
    root = tmp_path / "260813_other"
    root.mkdir()
    planner.run_init(root, name="other", short_title="other", brief="b",
                     initials="DCR", priority=1, no_trundlr=True)
    assert project.load_manifest(root).trundlr_project_id is None
    assert planner.run_queue(root) == 0
    m = project.load_manifest(root)
    assert m.trundlr_project_id is not None
    # deferred registration still opens the project in the band init answered
    created = [p for p in tr.projects if p["name"] == "other"]
    assert created and created[0]["priority"] == 1
    titles = [t["title"] for t in tr.tasks if t.get("project_id") == m.trundlr_project_id]
    assert titles[0].startswith("rabbithole topics")
    assert planner.run_queue(root) == 0                         # idempotent: nothing doubled
    assert len([t for t in tr.tasks
                if t.get("project_id") == m.trundlr_project_id]) == 9


def test_a_clean_scope_mints_and_queues_the_methods_search(proj, servers):
    """The methods guard held the SCOPE rung as well as the prereg — but minting scope is what
    queues the methods search, so the design stage waited on itself (DigiPros, 2026-11-01)."""
    tr, _ = servers
    m = project.load_manifest(proj)
    docs = proj / "design" / "designdocs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / project.METHODS_SCOPE).write_text("Process-level validation of agent-based models\n")
    assert project.methods_review_pending(proj, m)
    _make_markup(m.output_dir(proj, "design") / "260710_myproj_scope_ra_DCR.docx", resolved=True)

    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    new = tr.tasks[before:]
    assert [t.get("command") for t in new] == [
        "haarpi rabbithole gather methods", None, "haarpi rabbithole collect methods",
        "haarpi rabbithole build methods", "haarpi ground methods"]   # it queues the rest
    # no comment and no `next` here: the grounding it queues ends in the gate and the next
    # and the gather has a config to read, seeded from the scope brief
    from rabbithole import config as rh
    mcfg = rh.load_project(proj / rh.REVIEW_KINDS["methods"].dir)
    assert "Process-level validation" in mcfg.domain_anchor

    # the prereg itself is still held until the methods review releases
    _make_markup(m.output_dir(proj, "design") / "260710_myproj_prereg_ra_DCR.docx", resolved=True)
    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    assert tr.tasks[before:] == []
    assert not (m.output_dir(proj, "design") / "260710_myproj_prereg.docx").exists()


def test_a_dirty_scope_reopens_the_framework_session(proj, servers):
    tr, ol = servers
    ol.reply = json.dumps({"tier": "revise", "assessment": "RQ2 is too broad"})
    m = project.load_manifest(proj)
    _make_markup(m.output_dir(proj, "design") / "260710_myproj_scope_ra_DCR.docx",
                 resolved=False)
    before = len(tr.tasks)
    assert planner.run_next(proj) == 0
    assert tr.tasks[before]["command"] == "haarpi ramus init"


class _Board:
    """Just enough trundlr for _advance: what is on the board, and what gets created."""
    def __init__(self, tasks=()):
        self.tasks, self.created = list(tasks), []

    def tasks_for_project(self, pid):
        return self.tasks

    def create_task(self, title, pid, **kw):
        self.created.append({"title": title, **kw})
        return {"id": len(self.created)}


def _released_litreview(proj, m, date):
    rel = m.output_dir(proj, "litreview") / f"{date}_myproj_litreview.docx"
    _make_markup(rel, resolved=True)                          # token-free name == a release
    return rel


def test_a_stage_opened_on_a_superseded_input_and_never_released_is_reopened(proj, servers):
    """FirmPathways (1928, 2026-12-22): design was opened on the August review, its session
    ended with no prereg, and the new claims release opened nothing. It re-opens on the new one,
    once, and says what it re-opened on."""
    m = project.load_manifest(proj)
    project.record_plan(proj, {"type": "opened", "stage": "design",
                               "bindings": {"litreview": "260814_myproj_litreview.md"}})
    rel = _released_litreview(proj, m, "261222")
    board = _Board([{"title": "rayleigh design session", "status": "done", "project_id": m.trundlr_project_id}])
    got = planner._advance(proj, m, board, {})
    assert got == [f"design (re-opened on {rel.name})"]
    assert board.created[0]["command"] == "haarpi ramus init --new-cycle"     # supersede, not rewrite
    assert rel.name in board.created[0]["description"]
    last = [e for e in project.list_plans(proj) if e.get("type") == "opened"][-1]
    assert last["bindings"] == {"litreview": rel.name} and last["reopened_on"] == {"litreview": rel.name}
    assert planner._advance(proj, m, board, {}) == []                   # once per release


def test_no_reopen_while_its_session_is_still_on_the_board_or_nothing_moved(proj, servers):
    m = project.load_manifest(proj)
    rel = _released_litreview(proj, m, "261222")
    project.record_plan(proj, {"type": "opened", "stage": "design", "bindings": {"litreview": rel.name}})
    assert planner._advance(proj, m, _Board(), {}) == []                 # opened on this very release
    project.record_plan(proj, {"type": "opened", "stage": "design",
                               "bindings": {"litreview": "260814_myproj_litreview.md"}})
    waiting = _Board([{"title": "ramus analytical framework", "status": "todo",
                       "project_id": m.trundlr_project_id}])
    assert planner._advance(proj, m, waiting, {}) == [] and not waiting.created

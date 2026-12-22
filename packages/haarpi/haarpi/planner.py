"""The planner harness — parseNplan generalized to every human gate.

`haarpi next` runs as a commanded trundlr task at the end of every chain the
planner queues, firing when the human marks their gate task done. Flow:

  1. find the markup the human just finished (newest in-flight file whose
     chain ends in their initials), unless told --file/--stage;
  2. MECHANICAL gate check (haarpi.redline.gate_check — no LLM): clean markup
     -> mint a RELEASE, archive the spent chain, advance downstream stages;
  3. otherwise classify the unresolved asks into a tier (local brain), map the
     tier to a step chain, and queue it in trundlr — ending, as always, with
     the next `haarpi next`. The loop feeds itself.

Oversight without a terminal: the plan is emailed (haarpi.notify), the chain
sits in trundlr's UI during the resource wait (cancellation window), and the
ledger records every decision. One annotation set is never planned twice
(annotation-set hash loop guard).

The tier definitions and their prompts are per-stage judgment; the litreview
prompt inherits rabbitHole parseNplan's tuned rules (presence is not
sufficiency; never downgrade to cosmetic because the topic already has
sources). The paper/experiments prompts are initial and expected to earn
their tuning in use.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import config as hconfig
from . import comment_kinds, naming, project, redline, signoff, trundlr


# ── step registries ──────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Step:
    command: str | None      # None = nothing to run; the step IS the human's own work
    hours: float             # cold-start estimate; history overrides
    desc: str
    # MANDATORY, and named for a resource that actually exists on the board. There used to be
    # a "runner" default that resolved to the GPU whenever a step said nothing — which was
    # almost every step, because saying nothing was the easy path. It encoded a fact about
    # which MACHINE ("the runners live on oddjob") when resources 2 and 3 are contention
    # domains on that same machine, and it hid a real error: `rayleigh process` makes no model
    # calls at all and sat on the GPU, holding the scarce resource for arithmetic. A default
    # is only needed because a step is allowed not to say; requiring it removes the question.
    resource: str            # "human" | "gpu" | "gpus" (both cards) | "cpu" | "claude"
    # An ATTENDED step has a command AND needs a person at the keyboard: the interactive
    # design, build and review sessions, which launch a Claude session in the project root.
    # Attendance used to be inferred from having no command, so the only way to make such a
    # step wait in the queue instead of being claimed by a runner was to drop its command —
    # which left the person reading the description to retype a verb the task already knew,
    # and booked the human resource alone while Claude's time showed as free. A session is
    # both things at once, and the registry has to be able to say so.
    attended: bool = False
    # ...but not every attended step is a Claude session. `collect` is the person at the
    # keyboard filing PDFs into Zotero and running the verb: Cale alone (2026-11-02, DigiPros
    # task 1472 was booked Cale + Claude).
    session: bool = True

    @property
    def human(self) -> bool:
        """Waits for a person — whether because there is nothing to run, or because a
        person has to run it."""
        return self.command is None or self.attended

    @property
    def resources(self) -> tuple[str, ...]:
        """Every resource the step occupies.

        An attended session books the human AND the Claude agent; booking one of the two
        makes the other look available. An attended step that is no session (`collect`) books
        the human alone. Every other step books exactly what it declared.
        """
        if self.attended and self.session:
            return ("human", "claude")
        return ("human",) if self.command is None else (self.resource,)


# Commands are queued in umbrella form (`haarpi <tool> <verb>`) — on the shared
# runner box the old standalone stack owns the bare names (oddjob coexistence).
STAGE_STEPS: dict[str, dict[str, Step]] = {
    "litreview": {
        "ingest":  Step("haarpi rabbithole ingest", 0.5,
                        "Pull reviewer-supplied references into the corpus.", resource="gpu"),
        "gather":  Step("haarpi rabbithole gather", 1.3,
                        "Search, rank and curate candidate sources into the collect-list. "
                        "The HUMAN adds them to Zotero at `collect`; gather puts nothing "
                        "there itself.", resource="gpu"),
        # The fetching and filing is the human's; coding what they filed into the corpus ledger
        # is the runner's (`ledger`, queued right behind it by queue_chain). They were one
        # attended step whose command the person had to notice and run, and nobody did:
        # DigiPros' methods collect 1677 was marked done with the verb never run, so the papers
        # fetched for it had no ledger row, a methods build takes only rows marked `methods`,
        # and report 1702 was written without them (2026-11-18).
        "collect": Step(None, 0.25,
                        "Download the new PDFs and add them to the Zotero collection, then mark "
                        "this done. The `ledger` step after it codes them into the corpus "
                        "ledger.", resource="human"),
        "ledger":  Step("haarpi rabbithole collect", 0.05,
                        "Code what collect added into the corpus ledger (an item with no row "
                        "takes this review's purpose) and list the items still without a PDF.",
                        resource="cpu"),
        "audit":   Step("haarpi rabbithole audit", 0.5,
                        "Word-sense filter: quarantine lexical false-friends (shared word, no "
                        "conceptual transfer) from the finalised corpus (reversible).", resource="gpu"),
        "build":   Step("haarpi rabbithole build", 1.0,
                        "Embed the audited Zotero collection into the working corpus "
                        "(candidates, citekeys, ChromaDB index, per-paper notes). Needed "
                        "before a `revise` re-draft, which reads a cached corpus and never "
                        "embeds; `report` calls the same builder inline and needs no step.", resource="gpu"),
        # 4.0h of redline, plus ~3.5h PER SECTION the markup asks for: drafting and peer review
        # both run with the coordinator's chain-of-thought on (they are judgement work, unlike
        # lint and the redline itself), so a section costs three thinking calls. A `Step` carries
        # one scalar and the planner cannot know how many sections a markup asks for, so this
        # cold start assumes one and reads low for a multi-section pass until history fills in.
        "revise":  Step("haarpi rabbithole revise --no-queue", 7.5,
                        "Answer every comment in kind: a tracked rewrite for a prose comment, a "
                        "drafted section spliced in at the comment that asked for it, and the "
                        "cycle's term corrections applied across the document.", resource="gpu"),
        # VESTIGIAL: nothing calls this. `haarpi next` stopped selecting it when `revise`
        # absorbed section-grafting, and the only remaining caller of graft.run() is cli.py.
        # The live code is graft.draft_sections/choose_position, which revise imports. Kept as
        # an entry point rather than deleted, but do not describe it as a route anything takes.
        "graft":   Step("haarpi rabbithole graft", 3.5,
                        "Draft ONLY the requested section and splice it into the reviewer's "
                        "own .docx as a tracked insertion — existing paragraphs untouched, "
                        "comment threads intact.", resource="gpu"),
        "report":  Step("haarpi rabbithole report", 3.0,
                        "Re-plan the review's sections and re-synthesise from the corpus.", resource="gpu"),
        "mindmap": Step("haarpi rabbithole mindmap", 0.5,
                        "Regenerate the contribution map beside the new draft — a per-draft "
                        "diagnostic of the reference budget and which themes are peripheral.",
                        resource="gpu"),
        "comment": Step(None, 0.15, "Review the new draft and annotate it.", resource="human"),
        # A fact base scores every fact against approved topics serving the research questions,
        # so a person settles both before the first `report`: drafted, reviewed on a page in
        # litReview/output, adopted into the config. See rabbithole.topics.
        "topics":       Step("haarpi rabbithole topics", 0.2,
                             "Draft the research questions and topics from the brief and write "
                             "the review page (`*_topics_ra.html`) into litReview/output.",
                             resource="gpu"),
        "topics-review": Step(None, 0.25,
                              "Open the `*_topics_ra.html` page in litReview/output: accept or "
                              "reject each research question and topic, edit, add. Save the JSON "
                              "into litReview/output, then mark this done. Leaving everything "
                              "pending adopts the draft as it is.", resource="human"),
        "topics-apply": Step("haarpi rabbithole topics --apply", 0.05,
                             "Adopt the saved questions and topics into a new numbered config.",
                             resource="cpu"),
        # CLAIM GROUNDING (rabbithole.ground, adopted 2026-11-13): each paper's claims are read
        # and confirmed in its own words by two verifiers, into the shared card store. A paper
        # carded before costs nothing, so these cold starts are for a rework's handful of new
        # papers; history overrides them. `--model 1|2` names the configured model ([cards]),
        # so a queued command never goes stale when the lineup changes. Linear for now: the
        # parallel chain (both verifiers side by side on the pool) is the planner slice.
        # Queues the grounding below as a graph, sized from the card store once the corpus is
        # built (`haarpi ground`, `queue_grounding`): the chain that opens or reworks a review
        # ends here, and this step queues the rest, the gate and the `haarpi next` itself.
        "cards-plan":      Step("haarpi ground", 0.05,
                                "Count what each grounding step still has to do and queue the steps "
                                "as a graph: verifiers side by side, extract in ~8 h parts, the gate "
                                "and the next `haarpi next` last.", resource="cpu"),
        "cards-init":      Step("haarpi rabbithole cards init", 0.1,
                                "Give each paper in the built corpus its card (text from its PDF).",
                                resource="cpu"),
        "cards-kind-1":    Step("haarpi rabbithole cards kind --model 1", 0.1,
                                "Is each new paper a review? (first of two models)", resource="gpu"),
        "cards-kind-2":    Step("haarpi rabbithole cards kind --model 2", 0.1,
                                "Is each new paper a review? (second of two models)", resource="gpu"),
        "cards-extract":   Step("haarpi rabbithole cards extract", 2.0,
                                "Extract each new paper's claims with their quotes (llama3.3, both "
                                "cards; ~0.2 h a paper).", resource="gpus"),
        "cards-plant":     Step("haarpi rabbithole cards plant", 0.05,
                                "Plant this run's canaries from its own claims.", resource="cpu"),
        "cards-reread-1":  Step("haarpi rabbithole cards reread --model 1", 0.6,
                                "First verifier re-reads each claim on its pages.", resource="gpu"),
        "cards-reread-2":  Step("haarpi rabbithole cards reread --model 2", 0.6,
                                "Second verifier re-reads each claim on its pages.", resource="gpu"),
        "cards-locate":    Step("haarpi rabbithole cards locate", 0.1,
                                "Find the verifiers' spans in the paper's words.", resource="cpu"),
        "cards-confirm-1": Step("haarpi rabbithole cards confirm --model 1", 0.15,
                                "First verifier judges each claim on the other's passage.", resource="gpu"),
        "cards-confirm-2": Step("haarpi rabbithole cards confirm --model 2", 0.15,
                                "Second verifier judges each claim on the other's passage.", resource="gpu"),
        "cards-own-1":     Step("haarpi rabbithole cards own --model 1", 0.15,
                                "Is it the paper's own finding, and in what role? (first verifier)",
                                resource="gpu"),
        "cards-own-2":     Step("haarpi rabbithole cards own --model 2", 0.15,
                                "Is it the paper's own finding, and in what role? (second verifier)",
                                resource="gpu"),
        # A METHODS review's extra steps (rabbithole.methods_table, ported 2026-11-23 from the
        # DigiPros benches 1752-1844): each paper read once more for what it says about each
        # family's options, and, once the claims are scored, each confirmed claim given its
        # family, option and facet, and the tables built from them.
        "cards-options":   Step("haarpi rabbithole cards options", 0.5,
                                "Read each paper for its own claims about the families' options, one "
                                "assertion an item (llama3.3, both cards).", resource="gpus"),
        "cards-roles":     Step("haarpi rabbithole cards roles", 0.05,
                                "Give each confirmed claim its family, option and facet.", resource="gpu"),
        "cards-table":     Step("haarpi rabbithole cards table", 0.2,
                                "Build one table a family from the confirmed claims, each cell over "
                                "the claims that carry it.", resource="gpu"),
        "cards-roles-check": Step("haarpi rabbithole cards roles-check", 0.05,
                                  "Tag the roles again with the other model: how often the two agree.",
                                  resource="gpu"),
        "cards-close":     Step("haarpi rabbithole cards close", 0.05,
                                "Each claim confirmed or where it failed; what the canaries say slipped.",
                                resource="cpu"),
        "cards-topics":    Step("haarpi rabbithole cards topics", 0.5,
                                "Score each confirmed claim 0-3 against the project's topics "
                                "(one call a paper).", resource="gpu"),
        "cards-gate":      Step("haarpi rabbithole cards gate", 0.05,
                                "Build the gate page (map, slips, sample, missing) into litReview/output.",
                                resource="cpu"),
        "gate":            Step(None, 0.75,
                                "Do the gate on the newest `*_gate_ra.html` in the review's output/ "
                                "(litReview/output, or methodsReview/output for a methods review): "
                                "the sample (~25 min), then what is missing (~15 min); choose pass / no "
                                "confidence / hold, save the JSON into litReview/output, then mark this "
                                "done.", resource="human"),
        "cards-review":    Step(None, 2.0,
                                "The gate found too many confirmed claims wrong, or a canary kind holds "
                                "the release: find what let them through and fix it before a fresh gate.",
                                resource="human", attended=True),
    },
    "paper": {
        "revise":   Step("haarpi raconteur draft", 2.0,
                         "Answer each comment in place with tracked changes.", resource="gpu"),
        "onepager": Step("haarpi raconteur onepager", 1.0,
                         "Answer the one-pager annotations with tracked changes.", resource="gpu"),
        "recut":    Step("haarpi raconteur onepager --resynth", 1.0,
                         "Re-cut the narrative from scratch; the annotations are the brief.", resource="gpu"),
        "venue":    Step("haarpi raconteur venue", 1.0,
                         "Analyse candidate venues from the narrative.", resource="gpu"),
        "skeleton": Step("haarpi raconteur skeleton", 0.6,
                         "Phase one: plan the sections and subsections, and the words "
                         "each can afford.", resource="gpu"),
        "outline":  Step("haarpi raconteur outline", 1.0,
                         "Phase two: add the content beats to the approved skeleton.", resource="gpu"),
        # After every outline: the trundlr project's notes, checked against it (Cale,
        # 2026-12-17). It writes `<outline>.notes.md` and names it on the review task; it
        # never blocks, since a note may be out of this paper's scope on purpose.
        "notes":    Step("haarpi raconteur notes", 0.2,
                         "Check the project's notes against the new outline: addressed, "
                         "partly, or not.", resource="gpu"),
        "draft":    Step("haarpi raconteur draft", 3.0,
                         "Write the full paper from the outline and upstream releases.", resource="gpu"),
        "comment":  Step(None, 0.25, "Review the new draft and annotate it.", resource="human"),
    },
    "experiments": {
        "process": Step("haarpi rayleigh process", 1.0,
                        "Re-reduce data to the preregistered outputs and write-up.", resource="cpu"),
        "comment": Step(None, 0.25, "Review the results write-up and annotate it.", resource="human"),
        "review_session": Step("haarpi rayleigh review", 1.0,
                               "Deep review needed (new cells/seeds/experiments): the attended "
                               "session designs and queues the follow-on chain itself.",
                               resource="human", attended=True),
    },
    # The DESIGN (preregistration) stage. Its rework is always an attended re-run of the
    # design session — rayleigh re-authors experiments.yaml + the prereg docx addressing the
    # annotations (mirrors experiments' `review_session`). Rework queues no `comment`: re-running
    # the session ends by re-rendering the prereg for the author to annotate again. The RUNG
    # chains do (DESIGN_LADDER) — the methods review and the prereg each wait on the author —
    # and the step they name has to exist, or the first scope mint dies on a KeyError.
    "design": {
        "comment": Step(None, 0.25, "Review the new draft (the methods review, or the prereg) "
                        "and annotate it.", resource="human"),
        # The methods search, inside the design stage. Same rabbitHole verbs as a literature
        # review, pointed at the methods review by its name.
        "methods_gather": Step("haarpi rabbithole gather methods", 3.0,
                               "Search the methodological families METHODS_SCOPE.md named — "
                               "anchored on them, with this project's own subject matter "
                               "excluded.", resource="gpu"),
        "methods_collect": Step(None, 0.25,
                                "Add the real sources to Zotero with their PDFs, then mark this "
                                "done. The `methods_ledger` step after it codes them into the "
                                "corpus ledger with purpose `methods`.", resource="human"),
        "methods_ledger": Step("haarpi rabbithole collect methods", 0.05,
                               "Code what collect added into the corpus ledger with purpose "
                               "`methods`, and list the items still without a PDF.",
                               resource="cpu"),
        "methods_build": Step("haarpi rabbithole build methods", 1.0,
                              "Embed the methods corpus — only the ledger rows whose purpose "
                              "is `methods`.", resource="gpu"),
        # The methods review ends in the claims gate, not a synthesised report (2026-11-23):
        # its claims are grounded like a literature review's, tabled per family, and judged on
        # one page; a pass releases them, tables and all, to `ramus design`.
        "methods_ground": Step("haarpi ground methods", 0.05,
                               "Count what each grounding step still has to do for the methods "
                               "review and queue the steps as a graph: options, verifiers, roles "
                               "and tables, then the gate and the next `haarpi next`.",
                               resource="cpu"),
        # The SECOND conversation. `plan` was the obvious name and is taken twice already —
        # `raster plan` authors the build spec, `rayleigh plan` the executable experiments,
        # and both mean "plan against something already built", which is the opposite of this.
        "design_bind": Step("haarpi ramus design", 1.5,
                            "Bind the methods now that their literature is in hand, and plan "
                            "the study. Mints the prereg — raster's build target.",
                            resource="human", attended=True),
        "design_session": Step("haarpi ramus init", 1.0,
                               "Re-open the design session to address the annotations and "
                               "re-render the scope docx. The EXECUTABLE experiments.yaml is "
                               "not written here — `rayleigh plan` authors it in the "
                               "experiments stage, against the code raster built.",
                               resource="human", attended=True),
    },
    # The BUILD stage. raster's `handoff` renders the methods digest to a docx the gate mints;
    # rework re-opens the attended build session (raster re-plans/re-builds and re-emits the
    # digest). Same shape as design — one tier, an attended re-run.
    "build": {
        "build_session": Step("haarpi raster plan", 1.0,
                              "Re-open the build to address the annotations. The session "
                              "continues into `raster build`, then `raster handoff` to re-emit "
                              "the methods digest docx.",
                              resource="human", attended=True),
    },
    # The DECK stage. razzle drafts a venue-specific .pptx the author reviews IN PLACE with
    # PowerPoint comments (no rename to initials — the .pptx is its own markup). Rework re-opens
    # the attended deck session (razzle re-authors the spec addressing the comments, re-renders).
    # Same one-tier shape as design/build.
    "deck": {
        # Unattended, all three: the interview settled every fact a tool must not invent, and the
        # rendered .pptx meets the human at the redline gate — so there is no decision inside an
        # authoring pass for anyone to sit through. GPU, because it is a local-model call like
        # every other working loop in the pipeline.
        "author":  Step("haarpi razzle deck", 1.5,
                        "Author the deck spec from the one-pager's spine plus the real figures "
                        "and numbers, and render it to the branded .pptx.", resource="gpu"),
        # Draws candidate pictures for the spec's PICTORIAL illustration briefs with `imagine`
        # (local Stable Diffusion). Booked on the GPU lane like any model call — that booking is
        # what gets it a card free of Ollama. Nothing it draws reaches a slide until the author
        # picks it at `comment`.
        "illustrate": Step("haarpi razzle illustrate", 0.25,
                           "Draw candidate pictures for the deck's pictorial illustration "
                           "briefs (imagine) into slides/<venue>/illustrations/.", resource="gpu"),
        "comment": Step(None, 0.25,
                        "Review the rendered deck and annotate it. If razzle's comment says "
                        "illustrations are pending, pick one per slide by copying it to "
                        "chosen.png in its folder and leave that comment OPEN — the deck is "
                        "re-rendered with them in place. Resolve it once they are right (or to "
                        "go without).", resource="human"),
        "deck_session": Step("haarpi razzle deck", 1.0,
                             "Re-author the deck spec to address the PowerPoint comments and "
                             "re-render the .pptx.", resource="gpu"),
        # Re-render only — the spec is untouched, the author's picks go in. Queued by the deck's
        # own routing in `run_next`, never by the classifier (it is not a rework tier).
        "place": Step("haarpi razzle render", 0.1,
                      "Re-render the deck with the illustrations the author picked in place.",
                      resource="cpu"),
    },
}

# tier -> ordered step chain, per stage. A "stage:step" element queues into
# ANOTHER stage's registry — cross-stage escalation ("this claim needs
# literature support" on the paper queues a litreview chain; the paper's own
# refresh then arrives via staleness propagation when that gate passes).
STAGE_TIERS: dict[str, dict[str, list[str]]] = {
    # Litreview always plans through `decompose`/`chain_from_tasks` (the per-comment path);
    # this table is the tier-summary shape, kept in step with the chain the decomposition
    # builds — new sources are audited then embedded (`build`) before a `revise` re-draft.
    "litreview": {
        "cosmetic":    ["revise", "comment"],
        "gap_fill":    ["gather", "collect", "audit", "build", "revise", "comment"],
        "redirection": ["gather", "collect", "audit", "build", "report", "comment"],
    },
    "paper": {
        "cosmetic":   ["revise", "comment"],
        "structural": ["outline", "draft", "comment"],
        # The narrative is re-cut and handed straight back for approval: the
        # one-pager is a human gate, so the outline must not be rebuilt from a
        # through-line the author has not signed off on.
        "narrative":  ["recut", "comment"],
        "upstream_literature": ["litreview:gather", "litreview:collect", "litreview:audit",
                                "litreview:build", "litreview:cards-plan"],
    },
    "experiments": {
        "cosmetic": ["process", "comment"],
        "extend":   ["review_session"],
    },
    # Any prereg annotation re-opens the attended design session (one tier — the design is
    # authored interactively, so every rework is "re-run the session").
    "design": {
        "revise": ["design_session"],
    },
    # Any methods annotation re-opens the attended build session (one tier — raster's build is
    # an attended process; every rework is "re-run it and re-emit the digest").
    "build": {
        "revise": ["build_session"],
    },
    # Any unresolved deck comment re-opens the deck session (one tier — every rework is "re-run
    # it and re-render"), then draws any new pictorial briefs and hands the deck back for review.
    "deck": {
        "revise": ["deck_session", "illustrate", "comment"],
    },
}

# what a stage re-runs when an INPUT releases anew while it sits idle with output
STAGE_REFRESH: dict[str, list[str]] = {
    "paper":       ["revise", "comment"],
    "experiments": ["process", "comment"],
}

# ── the paper stage's internal ladder ─────────────────────────────────────────
# The paper stage produces a succession of deliverables (onepager → venue →
# outline → draft), each human-gated. `haarpi next` tells them apart by the
# deliverable word in the markup's chain. A clean markup on one rung mints THAT
# deliverable's release and queues the next rung; only the bare manuscript (no
# deliverable word) mints the stage release and advances downstream stages.

_PAPER_DELIVERABLE_WORDS = ("onepager", "skeleton", "outline", "venue")

# ── the design stage's rungs ─────────────────────────────────────────────────
# The methods review lives INSIDE this stage. The ramus conversation works out which
# methodological families the approach needs, the search runs against that, and a second
# session binds them and plans the study:
#
#   ramus init    -> scope          framework + METHODS_SCOPE.md
#   rabbitHole    -> methodsreview  gather -> collect -> build -> grounding -> claims gate
#   ramus design  -> prereg         binds the methods, plans the study; raster's build target
#
# A stage of its own was tried twice and is wrong both ways round: before `design` nothing
# could spur the search, after it the search had nothing to be scoped by.
_DESIGN_DELIVERABLE_WORDS = ("scope", "methodsreview")
_DESIGN_LADDER = ("scope", "methodsreview", "")

DESIGN_LADDER: dict[str, list[str]] = {
    "scope":         ["methods_gather", "methods_collect", "methods_build", "methods_ground"],
    "methodsreview": ["design_bind", "comment"],
}

# The ORDER the rungs are climbed, which the set above does not carry — "venue" sits after
# "outline" there and before it here. "" is the manuscript itself: the rung with no
# deliverable word, which is why it cannot simply be named.
_PAPER_LADDER = ("onepager", "venue", "skeleton", "outline", "", "package")
_LADDER_NAME = {"": "manuscript"}
# What the rung-less deliverable IS, per stage — for the header line.
_LADDER_FINAL = {"paper": "manuscript", "design": "prereg"}

_DELIVERABLE_LABEL = {
    "":         "full manuscript draft",
    "scope":    "analytical framework + methods scope",
    "methodsreview": "methods review",
    "onepager": "one-pager (the narrative through-line)",
    "venue":    "venue analysis",
    "skeleton": "section skeleton (phase one — headings only)",
    "outline":  "outline",
}

# The next rung after a deliverable's gate passes.
#
#   onepager → venue → outline → draft
#
# The venue analysis is the FORK. Before it there is one narrative and one of everything;
# after it there is an outline and a manuscript PER VENUE the author selected. The one-pager
# used to jump straight to the outline, which quietly assumed a paper is written for nobody
# in particular — but an outline has a length, a column count and an audience, and those
# come from somewhere.
PAPER_LADDER: dict[str, list[str]] = {
    "onepager": ["venue", "comment"],
    "venue":    ["skeleton", "comment"],    # queued once per SELECTED venue
    # The outline is written in two passes with a redline between them. Phase one is
    # headings only, which is enough to compute the whole word plan — each section's share,
    # and therefore how many paragraphs each subsection can afford. Approving THAT is cheap;
    # discovering it after a draft has been written from it costs 4.5 GPU-hours.
    "skeleton": ["outline", "notes", "comment"],
    "outline":  ["draft", "comment"],
}

# tier -> chain, per deliverable; STAGE_TIERS["paper"] covers the manuscript.
# Cosmetic asks are answered in place with tracked changes; anything heavier on
# a one-pager IS a narrative complaint — a structure objection to a five-beat
# narrative means the through-line is wrong — so structural and narrative both
# re-cut it from scratch with the annotations as the brief.
PAPER_DELIVERABLE_TIERS: dict[str, dict[str, list[str]]] = {
    "onepager": {
        "cosmetic":   ["onepager", "comment"],
        "structural": ["recut", "comment"],
        "narrative":  ["recut", "comment"],
        "upstream_literature": ["litreview:gather", "litreview:collect", "litreview:audit",
                                "litreview:build", "litreview:cards-plan"],
    },
    "outline": {
        "cosmetic":   ["outline", "notes", "comment"],
        "structural": ["outline", "notes", "comment"],
        "narrative":  ["recut", "comment"],
        "upstream_literature": ["litreview:gather", "litreview:collect", "litreview:audit",
                                "litreview:build", "litreview:cards-plan"],
    },
}
PAPER_DELIVERABLE_TIERS["venue"] = PAPER_DELIVERABLE_TIERS["outline"]

# The design stage's FINAL rung re-opens the session that wrote it. STAGE_TIERS["design"] sends
# rework to `ramus init`, which is right for the scope rung and wrong here: init renders a SCOPE,
# so an annotated prereg would have sent the design back to the start of its ladder.
PREREG_TIERS: dict[str, list[str]] = {"revise": ["design_bind"]}

# The skeleton is headings only, so every structural ask is answered by re-running phase
# one against the annotations — cheap, and the whole reason the rung exists. Without an
# entry here it fell through to STAGE_TIERS["paper"], whose "cosmetic" tier is `revise`
# (the manuscript drafter): a comment on a heading would have queued a full draft against
# a structure the author had just objected to.
PAPER_DELIVERABLE_TIERS["skeleton"] = {
    "cosmetic":   ["skeleton", "comment"],
    "structural": ["skeleton", "comment"],
    # A narrative complaint about the structure is a complaint about the through-line, and
    # the through-line is the one-pager's.
    "narrative":  ["recut", "comment"],
    "upstream_literature": ["litreview:gather", "litreview:collect", "litreview:audit",
                            "litreview:build", "litreview:cards-plan"],
}


def _selected_venues(root: Path) -> list[str]:
    """The venues the AUTHOR chose, read from raconteur's config.

    Selecting a venue is the author's act, made on the slate in the venue analysis — the
    tool proposes candidates and never promotes one. So the ladder does not fork until the
    author has said where this paper is going.
    """
    try:
        from raconteur.config import ProjectConfig
    except ImportError:                       # raconteur not installed in this stack
        return []
    if not ProjectConfig.exists(root):
        return []
    try:
        return ProjectConfig.load(root).selected_venues()
    except Exception as e:                    # noqa: BLE001 — a broken yaml must not wedge the gate
        print(f"  [note] could not read the venue slate ({e})")
        return []


def _selected_venue_configs(root: Path) -> dict:
    """The selected venues as raconteur VenueConfig records (slug -> record).

    Richer than _selected_venues (which returns bare slugs): the template task and
    its email brief need each venue's name, CFP url, detected template link, and
    double-blind flag. Empty when raconteur or its config is absent."""
    try:
        from raconteur.config import ProjectConfig
    except ImportError:                       # raconteur not installed in this stack
        return {}
    if not ProjectConfig.exists(root):
        return {}
    try:
        cfg = ProjectConfig.load(root)
    except Exception as e:                    # noqa: BLE001 — a broken yaml must not wedge the fork
        print(f"  [note] could not read the venue slate ({e})")
        return {}
    return {s: cfg.venues[s] for s in cfg.selected_venues() if s in cfg.venues}


def _queue_template_task(root: Path, m, client, tr_cfg: dict, slug: str, vcfg,
                         cycle: int) -> str:
    """Scaffold a drop-slot and queue the human task that fills it.

    Locating a venue's submission template is the one step the machine cannot do
    reliably (see raconteur.slate.template_brief), so it is a human task — but a
    well-scaffolded one: a labelled folder already waits, and the brief pre-fills
    everything the CFP yielded. Runs in PARALLEL with the outline/draft chain (off
    the critical path); the future packaging rung is what will depend on it."""
    from raconteur import slate
    tdir = m.stage_dir(root, "paper") / "templates" / slug
    tdir.mkdir(parents=True, exist_ok=True)
    target_rel = tdir.relative_to(root).as_posix()
    brief = slate.template_brief(vcfg, target_rel)
    readme = tdir / "README.md"
    if not readme.exists():                   # never clobber a human's notes
        readme.write_text(f"# Submission template — {vcfg.name or slug}\n\n{brief}\n",
                          encoding="utf-8")
    client.create_task(
        _title("paper", "template", slug, cycle), m.trundlr_project_id, description=brief,
        resource_id=_resource_id(tr_cfg, "human"), duration=0.5)
    return brief


def _queue_next_rung(root: Path, m, client, tr_cfg: dict, deliverable: str,
                     venue: str, dst: Path, stage: str = "paper") -> str:
    """Queue what comes after a deliverable's gate — once per venue where that applies.

    The venue analysis is the FORK in the paper's ladder. Before it, there is one narrative and
    one of everything. After it, there is one outline and one manuscript PER SELECTED VENUE,
    and those chains are independent: they share the one-pager, not the paper.

    The design stage climbs rungs too, and has no fork: scope -> methods review -> prereg.
    """
    steps = _LADDERS[stage][deliverable]
    if stage == "design" and deliverable == "scope":
        # The chain this queues opens with `rabbithole gather methods`, which needs a methods
        # config to read. Seeding lived only where the methods review opened as a STAGE, which
        # it no longer is, so DigiPros' first gather died on "No litrev.yaml in methodsReview".
        _seed_methods_config(root, m)
    if deliverable != "venue":
        queued = queue_chain(client, m.trundlr_project_id, stage, steps, tr_cfg,
                             description=f"{deliverable} gate passed: {dst.name}.",
                             venue=venue)
        return (f"; queued cycle {queued['cycle']} "
                f"({' -> '.join(with_ledger(steps))} -> next)"
                + (f" for {venue}" if venue else ""))

    records = _selected_venue_configs(root)
    if not records:
        return ("; NO VENUE SELECTED — nothing queued. Set a venue's status to "
                "'selected' on the slate in the venue analysis, then re-run `haarpi next`. "
                "An outline is written FOR somewhere, and only you can say where.")
    notes, briefs = [], []
    for slug, vcfg in records.items():
        queued = queue_chain(client, m.trundlr_project_id, "paper", steps, tr_cfg,
                             description=f"venue gate passed ({dst.name}): "
                                         f"write the {slug} paper.",
                             venue=slug)
        notes.append(f"{slug} (cycle {queued['cycle']})")
        try:
            briefs.append(_queue_template_task(root, m, client, tr_cfg, slug, vcfg,
                                               queued["cycle"]))
        except Exception as e:                # noqa: BLE001 — a template task must not wedge the fork
            print(f"  [note] could not queue the {slug} template task ({e})")
    note = f"; queued an outline chain for each selected venue: {', '.join(notes)}"
    if briefs:
        note += "\n\n  ── Submission templates to fetch (queued as human tasks) ──\n" \
                + "\n\n".join(briefs)
    return note


def _template_task_id(client, m, venue: str) -> int | None:
    """The venue's template-fetch task, so packaging waits until the template is in the
    slot. None when there is none (the template was placed by hand, no task) — packaging
    then simply runs, and `raconteur package` degrades if the slot is still empty."""
    ids = [t.get("id") for t in client.tasks_for_project(m.trundlr_project_id)
           if (p := _parse_title(t.get("title") or "")) and p[3] is not None
           and p[0] == "paper" and p[1] == "template" and (p[2] or "") == venue]
    return ids[-1] if ids else None


def _queue_packaging(root: Path, m, client, tr_cfg: dict, venue: str, release: Path) -> str:
    """After a venue's manuscript is approved, assemble + compile its submission and hand
    the author the PDF to finish.

    Terminal rung: the author edits the .tex and submits, so no planner call follows. The
    package RUNNER waits on the template task (the artefact must be in the slot); the human
    review that follows is where the author reads the PDF and fills the venue-specific
    blocks. `raconteur package` no-ops gracefully when a venue has no template."""
    titles = [t.get("title", "") for t in client.tasks_for_project(m.trundlr_project_id)]
    cycle = next_cycle(titles, "paper", venue)
    pkg = client.create_task(
        _title("paper", "package", venue, cycle), m.trundlr_project_id,
        command=_venued("haarpi raconteur package", venue),
        description=f"Assemble + compile the {venue} submission from {release.name}.",
        resource_id=_resource_id(tr_cfg, "cpu"),
        duration=estimate_hours(client.all_tasks(), "paper", "package", 0.3),
        depends_on_ids=[t for t in [_template_task_id(client, m, venue)] if t])
    client.create_task(
        _title("paper", "submission", venue, cycle), m.trundlr_project_id,
        description=(f"Read paper/submission/{venue}/submission.pdf, finish submission.tex "
                     "(author, affiliations, abstract, keywords), and submit."),
        resource_id=_resource_id(tr_cfg, "human"), duration=1.0,
        depends_on_ids=[pkg["id"]])
    return f"; queued packaging for {venue} (cycle {cycle}: package -> submission)"


# Which stages climb rungs, and the deliverable words each rung is named by. A stage not
# listed here has one deliverable and mints on its first clean markup.
_LADDER_WORDS = {"paper": _PAPER_DELIVERABLE_WORDS, "design": _DESIGN_DELIVERABLE_WORDS}
_LADDERS = {"paper": PAPER_LADDER, "design": DESIGN_LADDER}


def has_rungs(stage: str) -> bool:
    return stage in _LADDER_WORDS


def _deliverable_of(markup: Path, short_title: str, stage: str = "paper") -> str:
    """The rung a markup belongs to; '' = the stage's final deliverable.

    '' is the manuscript for `paper` and the prereg for `design` — in both cases the document
    with no rung word in its chain, which is why it cannot simply be named.
    """
    parsed = naming.parse(markup, short_title)
    if not parsed:
        return ""
    chain = [c.lower() for c in parsed[1]]
    for w in _LADDER_WORDS.get(stage, ()):
        if w in chain:
            return w
    return ""

_SYS = ("You are a research-pipeline planner. You read a reviewer's unresolved "
        "annotations on a draft and decide what work is needed next. Respond "
        "with a single JSON object and nothing else.")

# The litreview rules are rabbitHole parseNplan's, earned from real
# misclassifications. The others are initial.
STAGE_PROMPTS: dict[str, str] = {
    "litreview": """\
A reviewer left unresolved annotations on a literature-review draft:
{annotations}

Pick the ONE tier matching the MOST substantive work ANY annotation asks for — a single
request for more research outranks a pile of wording notes, because a lighter pipeline
cannot perform the heavier work.

- "cosmetic": EVERY annotation can be satisfied by editing what is already written —
  rewording, restructuring, clarifying, or cutting. No new sources needed.
- "gap_fill": at least one annotation asks for MORE substance on some topic ("more on X",
  "go deeper", "what about Y"). This holds EVEN IF the topic is already in the corpus —
  presence is not sufficiency. Do NOT downgrade to cosmetic because X already has sources.
- "redirection": the review is aimed wrong or needs a fundamentally different scope.
  Only for a genuine change of direction, not "add more".

Respond: {{"tier": "...", "assessment": "<one sentence>", "gather_topics": ["..."]}}
(gather_topics only for gap_fill/redirection: specific, searchable topics.)""",
    "paper": """\
A reviewer left unresolved annotations on a paper-stage deliverable — specifically
the {deliverable}:
{annotations}

Pick the ONE tier matching the MOST substantive work ANY annotation asks for. The
tiers below run from lightest to heaviest; a single heavier request outranks a pile
of lighter ones, because a lighter pipeline cannot perform the heavier work.

- "cosmetic": every annotation is satisfiable by rewriting the flagged passages in place —
  wording, clarity, tone, transitions, small factual fixes from existing material ("reword
  this", "unclear").
- "structural": at least one annotation demands reorganization — sections added, removed,
  merged, or reordered ("merge these sections", "this belongs in Methods"); the argument
  restructured. The outline must change, but the story
  the paper tells is still the right one.
- "narrative": at least one annotation rejects the through-line itself — the motivation,
  the framing, what the paper claims to contribute, or which results carry it. Not "move
  this section" but "this is not the argument". The one-pager must be re-cut and re-approved
  before any outline or draft is rebuilt on top of it. Annotations ON a one-pager are
  usually this tier or cosmetic; they are never "structural".
- "upstream_literature": at least one annotation needs NEW SOURCES — a claim requiring
  citation support the corpus lacks, "cite more recent work on X", a missing related-work
  thread. The paper cannot satisfy it; the literature review must gather first.

Respond: {{"tier": "...", "assessment": "<one sentence>", "gather_topics": ["..."]}}
(gather_topics only for upstream_literature: specific, searchable topics.)""",
    "experiments": """\
A reviewer left unresolved annotations on an experiment results write-up:
{annotations}

- "cosmetic": every annotation is about presentation — figure choices, table layout,
  narration of the preregistered findings. The data already answers them.
- "extend": at least one annotation demands NEW DATA — more cells, more seeds, a wider
  sweep, or a new experiment. Presentation cannot satisfy it.

Respond: {{"tier": "...", "assessment": "<one sentence>"}}""",
    "design": """\
A reviewer left unresolved annotations on an experiment PREREGISTRATION (the design of the
experiments, before any data exists):
{annotations}

Any unresolved annotation re-opens the attended design session — rayleigh re-authors the
preregistration (experiments.yaml + the prereg docx) to address them. There is one tier.

- "revise": address the annotations by revising the preregistered design.

Respond: {{"tier": "revise", "assessment": "<one sentence>"}}""",
    "build": """\
A reviewer left unresolved annotations on the METHODS DIGEST (raster's account of what the
build did — the model, its contracts, the frozen test suite):
{annotations}

Any unresolved annotation re-opens the attended build session — raster re-plans/re-builds to
address them and re-emits the digest. There is one tier.

- "revise": address the annotations by revising the build and re-emitting the methods digest.

Respond: {{"tier": "revise", "assessment": "<one sentence>"}}""",
    "deck": """\
A reviewer left unresolved comments on a presentation DECK (a venue-specific .pptx built from the
paper — slides, figures, speaker notes):
{annotations}

Any unresolved comment re-opens the attended deck session — razzle re-authors the deck spec to
address them and re-renders the .pptx. There is one tier.

- "revise": address the comments by revising the deck spec and re-rendering.

Respond: {{"tier": "revise", "assessment": "<one sentence>"}}""",
}


# ── config + estimates ───────────────────────────────────────────────────────

def pipeline_config() -> dict:
    return hconfig.merged_config("haarpi", {})


def _resource_id(tr_cfg: dict, kind: str) -> int | None:
    """The trundlr resource id for a step's declared kind. No fallbacks: a step names a
    resource that exists, or the misconfiguration is visible rather than absorbed."""
    key = {"human": "human_resource", "gpu": "gpu_resource", "gpus": "gpus_resource",
           "cpu": "cpu_resource", "claude": "claude_resource"}[kind]
    return int(tr_cfg.get(key) or 0) or None


_ESTIMATE_WINDOW = 5


# The June->July title rename ("lit review write 4" -> "litreview report 1") orphaned
# every new-style step from its realised history: the estimator matched nothing, fell
# back to the cold-start constant, and budgeted a ~26-hour synthesis at 3 (task 591,
# 2026-07-16) — throwing every downstream start time in the queue.
_STEP_SYNONYMS: dict[tuple[str, str], tuple[str, str]] = {
    ("litreview", "write"): ("litreview", "report"),
}

# A task title NAMES ITS TOOL, not its stage: "raconteur outline css2026 9", not "paper
# css2026 outline 9". The stage is an internal word ("paper") and the tool is the one the
# author actually runs ("raconteur"), so the board reads as the work does. The venue sits
# AFTER the step — "<tool> <step> <venue?> <cycle>" — so a glance down the column lines the
# steps up regardless of which venue each belongs to.
# The two literature stages run the same verbs on different configs, so they share a step
# registry and the same rework tiers. What differs is the anchor each is gathered against, the
# corpus each ingests (the ledger scopes that), and who consumes the review it mints.
LITERATURE_STAGES = ("litreview", "methodsreview")
STAGE_STEPS["methodsreview"] = STAGE_STEPS["litreview"]
STAGE_TIERS["methodsreview"] = STAGE_TIERS["litreview"]

# The REVIEW KIND rides in the venue slot, so a board carries "rabbithole gather literature 1"
# beside "rabbithole gather methods 1" and each chain counts its own cycles. The same token is
# the command's last word, so the title and the command say the same thing.
STAGE_VENUE = {"litreview": "literature", "methodsreview": "methods"}
STAGE_REVIEW = {"litreview": "literature", "methodsreview": "methods"}


_STAGE_TOOL = {s: spec["tool"] for s, spec in project.DEFAULT_STAGES.items()}
_TOOL_STAGE = {t: s for s, t in _STAGE_TOOL.items()}
# A tool that owns more than one stage cannot be mapped to a single stage by name — the STEP
# disambiguates it (a `design_session` title is design work, a `process`/`review_session`
# title is experiments). Keyed tool -> its stages in order.
_MULTISTAGE_TOOLS: dict[str, list[str]] = {}
for _s, _t in _STAGE_TOOL.items():
    _MULTISTAGE_TOOLS.setdefault(_t, []).append(_s)
_MULTISTAGE_TOOLS = {t: ss for t, ss in _MULTISTAGE_TOOLS.items() if len(ss) > 1}
# PERMANENT, not a migration shim. rayleigh owned both stages until the ramus split, and the
# board still carries titles saying so — "rayleigh design_session 2". Those are history, and
# history does not age out: the planner reads them for realised-duration estimates, so without
# this entry every pre-split design session silently pools into `experiments` instead. There is
# no date after which deleting this becomes safe.
_MULTISTAGE_TOOLS.setdefault("rayleigh", ["design", "experiments"])

# The methods review is a rung of design, not a stage, but its grounding runs rabbitHole's
# literature verbs under the review's own name: "rabbithole cards-options methods 6". Its titles
# read back as literature work with the venue "methods", which is how each chain counts cycles.
_STAGE_TOOL["methodsreview"] = "rabbithole"

# Every word that can stand where the step stands — the chain steps plus the verbs the
# one-off tasks use. Parsing is vocabulary-driven, not positional, because the venue now
# sits between the step and the cycle: the step is the token we RECOGNISE, and the venue is
# whatever is left over. That one rule reads both the new order and the old
# "<stage> <venue> <step> <cycle>", so realised-duration history survives the rename.
_STEP_VOCAB = ({step for d in STAGE_STEPS.values() for step in d}
               | {"template", "package", "submission", "approve", "next"})


def _title(stage: str, step: str, venue: str, cycle) -> str:
    """A task title in the one form this module writes: <tool> <step> <venue?> <cycle>."""
    tool = _STAGE_TOOL.get(stage, stage)
    parts = [tool, step] + ([venue] if venue else []) + [str(cycle)]
    return " ".join(parts)


def _parse_title(title: str) -> tuple[str, str, str, int | None] | None:
    """(stage, step, venue, cycle) from a title of any era, or None if it is not one.

    New order is "<tool> <step> <venue?> <cycle>"; the pre-rename order was
    "<stage> <venue?> <step> <cycle>". Both are read by the same rule: the first token
    names the tool (or, on an old title, the stage); the step is whichever remaining token
    is a known step; the venue is the leftover. cycle is None for an unnumbered title (a
    design session), which the callers that need a number then skip."""
    toks = (title or "").strip().split()
    if not toks:
        return None
    cycle = None
    if toks[-1].isdigit():
        cycle, toks = int(toks[-1]), toks[:-1]
    if not toks:
        return None
    head = re.sub(r"\s+", "", toks[0].lower())
    stage = _TOOL_STAGE.get(head, head)                       # tool -> stage, else as-is
    stage = next((s for s in project.DEFAULT_STAGES
                  if stage == s or stage.startswith(s)), stage)
    rest = [t.lower() for t in toks[1:]]
    step = next((t for t in rest if t in _STEP_VOCAB), rest[-1] if rest else "")
    # A tool with >1 stage: pick the stage whose registry owns this step (else leave the
    # by-name default — an uncycled opening title like "rayleigh design session" has no
    # step to resolve, and _canonical/next_cycle ignore it anyway).
    for _s in _MULTISTAGE_TOOLS.get(head, ()):
        if step in STAGE_STEPS.get(_s, {}):
            stage = _s
            break
    venue = " ".join(t for t in rest if t != step)
    stage, step = _STEP_SYNONYMS.get((stage, step), (stage, step))
    return stage, step, venue, cycle


def _canonical(title: str) -> tuple[str, str] | None:
    """Reduce a task title to its (stage, step) identity across naming eras.

    The tool name folds to its stage ("raconteur" is paper work), the venue folds away
    ("raconteur outline ismir 3" is paper/outline work), and renamed verbs map forward
    through _STEP_SYNONYMS. None for a title that carries no cycle — a design session is
    not a step with a history to pool."""
    p = _parse_title(title)
    if p is None or p[3] is None:
        return None
    stage, step, _venue, _cycle = p
    return stage, step


# A stage whose titles parse as another's (see _STAGE_TOOL["methodsreview"]).
_AS_PARSED = {"methodsreview": "litreview"}


def estimate_hours(tasks: list[dict], stage: str, step: str, fallback: float) -> float:
    """Budget a step from the realised durations of its recent completed history,
    pooled across projects and across title eras (see _canonical).

    The number is a BUDGET, not a forecast. The loss is asymmetric: a task that
    finishes under budget releases its dependents immediately (deps fire on
    completion, not on schedule), but one that overruns drags every downstream
    start time with it. So take the high end of the recent window — the
    second-highest realised duration (~p80, immune to a single freak outlier) —
    rather than the median, which undershoots exactly when dispersion is worst."""
    want = (_AS_PARSED.get(stage, stage).lower(), step.lower())
    done = [t for t in tasks
            if t.get("status") == "done"
            and _canonical(t.get("title") or "") == want
            and isinstance(t.get("duration"), (int, float)) and t["duration"] > 0]
    if not done:
        return fallback
    done.sort(key=lambda t: (t.get("end_date") or "", t.get("id") or 0))
    recent = sorted(float(t["duration"]) for t in done[-_ESTIMATE_WINDOW:])
    budget = recent[-2] if len(recent) >= 3 else recent[-1]
    return round(budget, 3)


def next_cycle(titles: list[str], stage: str, venue: str = "") -> int:
    """One shared number for every step a planning run queues, so a cycle reads
    as one unit; one past the highest `<stage> [venue] <step> N` already present.

    Cycles count PER VENUE: the JASSS paper's first outline is its cycle 1, however many
    rounds the ISMIR paper has already been through."""
    nums = []
    stage = _AS_PARSED.get(stage, stage)
    for t in titles:
        p = _parse_title(t)
        if p and p[3] is not None and p[0] == stage and (p[2] or "") == (venue or ""):
            nums.append(p[3])
    return max(nums, default=0) + 1


# ── queueing ─────────────────────────────────────────────────────────────────

# A verb that writes for one venue gets told which — raconteur for a manuscript, razzle for the
# deck that presents it. A deck lives in `slides/<venue>/` for the same reason a manuscript lives
# in `paper/<venue>/`: the venue is what the work is FOR, and the presentation format is a property
# of the talk rather than a way to find it.
_VENUE_AWARE = re.compile(r"(raconteur (outline|notes|draft|paper|package)|razzle (deck|render|illustrate))\b")


def _venued(command: str | None, venue: str) -> str | None:
    """Give a venue-aware verb its venue, explicitly.

    A queued command that names the venue it is writing for is a provenance feature: read
    back off the trundlr board a month later, `haarpi raconteur draft --venue jasss` says
    which paper it wrote, and a bare `draft` would not.
    """
    if not command or not venue or not _VENUE_AWARE.search(command):
        return command
    return f"{command} --venue {venue}"


def _scoped(command: str | None, stage: str) -> str | None:
    """Name the review a literature verb works on: `haarpi rabbithole gather methods`.

    Both literature stages run the same verbs, so the command has to say which review — and
    it says it the way the board does, WHO does WHAT to WHICH, matching the task title
    ("rabbithole gather methods 1"). A directory would leak layout into a slot that means a
    review, and would not line up with the title at all.

    The default review needs no token: rabbitHole resolves a bare project root to litReview/,
    which is what every existing chain relies on.
    """
    if not command or stage == "litreview":
        return command
    kind = STAGE_REVIEW.get(stage)
    if not kind or " rabbithole " not in f" {command} ":
        return command
    return f"{command} {kind}"


# The step that codes a collect into the corpus ledger, keyed by the collect it follows.
_COLLECT_LEDGER = {"collect": "ledger", "methods_collect": "methods_ledger"}


def with_ledger(steps: list[str]) -> list[str]:
    """The chain as queued: every collect followed by the runner coding it into the ledger,
    whichever ladder or rework route asked for the collect, so no chain reaches a build
    without it. A chain that already names the ledger step is left as it is."""
    out: list[str] = []
    names = {s.rpartition(":")[2] for s in steps}
    for name in steps:
        out.append(name)
        st, colon, sname = name.rpartition(":")
        follow = _COLLECT_LEDGER.get(sname)
        if follow and follow not in names:
            out.append(f"{st}{colon}{follow}")
    return out


def _batched(client):
    """The client's batch() (one re-flow for many writes), or nothing for a client without one."""
    import contextlib
    b = getattr(client, "batch", None)
    return b() if callable(b) else contextlib.nullcontext()


# The steps that queue the rest of their chain themselves: the grounding, its gate and the
# `haarpi next` behind the gate.
_HANDS_ON = ("cards-plan", "methods_ground")


def queue_chain(client: trundlr.TrundlrClient, project_id: int, stage: str,
                steps: list[str], tr_cfg: dict, description: str = "",
                approval: bool = False, venue: str = "") -> dict:
    """Queue the steps as a dependency chain, always appending the next planner
    invocation as a runner task — the loop feeds itself.

    A step may be "otherstage:step" (cross-stage escalation; it queues into
    that stage's registry under that stage's title). approval=True prepends a
    command-less human task that gates the whole chain (confirm_tiers).

    ``venue`` scopes a paper-stage chain to one venue: it names the chain ("paper ismir
    outline 1"), and every venue-aware command in it carries `--venue`. Two venues' chains
    are independent and run in parallel — they share the narrative, not the paper."""
    history = client.all_tasks()
    cycle = next_cycle([t.get("title", "") for t in client.tasks_for_project(project_id)],
                       stage, venue)

    plan_steps: list[tuple[str, str, Step]] = []
    if approval:
        plan_steps.append((stage, "approve",
                           Step(None, 0.1, "Approve this plan — marking done releases "
                                           "the chain (confirm_tiers).",
                                resource="human")))
    for name in with_ledger(steps):
        st, _, sname = name.rpartition(":")
        st = st or stage
        plan_steps.append((st, sname, _step_of(stage, name)))
    # A chain ending in `cards-plan` hands on: that step queues the grounding, its gate and the
    # `haarpi next` behind the gate. A `next` here would fire before the gate existed.
    if not (steps and steps[-1].rpartition(":")[2] in _HANDS_ON):
        plan_steps.append((stage, "next",
                           Step("haarpi next", 0.1,
                                "Read the finished markup; mint a release or queue rework.",
                                resource="gpu")))
    prev_id = None
    queued = []
    first = True
    # one re-flow for the whole chain, not one per task
    with _batched(client):
        for st, name, step in plan_steps:
            rids = [i for i in (_resource_id(tr_cfg, k) for k in step.resources) if i]
            # the venue belongs to the paper stage; an escalation into litreview is shared work
            v = venue if (venue and st == stage) else ""
            title = _title(st, name, v, cycle)
            command = _scoped(_venued(step.command, v), st)
            desc = step.desc
            if first and description:
                desc = f"{description} — {step.desc}"    # the plan + the instructions
            task = client.create_task(
                title, project_id,
                command=command,
                depends_on_ids=[prev_id] if prev_id else [],
                description=desc,
                resource_ids=rids,
                duration=estimate_hours(history, st, name, step.hours),
            )
            prev_id = task["id"]
            first = False
            queued.append({"title": title, "id": task["id"], "command": command})
    return {"cycle": cycle, "tasks": queued, "venue": venue}


# ── classification ───────────────────────────────────────────────────────────

# Another stage's gate, as a chain element ("litreview:next"): a cross-stage detour that has
# to come back through that stage's human gate before the chain carries on (a paper dispute
# whose source the litreview re-reads, and you re-release).
_GATE_STEP = Step("haarpi next", 0.1, "Read the finished markup; mint a release or queue "
                  "rework.", resource="gpu")


def _step_of(stage: str, name: str) -> Step:
    """Resolve a chain element, honouring the 'otherstage:step' form."""
    st, _, sname = name.rpartition(":")
    if sname == "next" and st:
        return _GATE_STEP
    return STAGE_STEPS[st or stage][sname]


def _parse_json_obj(raw: str) -> dict:
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        raise ValueError(f"planner reply had no JSON object: {raw[:200]}")
    return json.loads(m.group(0))


def classify(stage: str, check: dict, cfg: dict,
             tiers: dict[str, list[str]] | None = None,
             deliverable: str = "") -> dict:
    """Local-brain tier classification of the unresolved asks.

    `tiers` overrides the stage's registry (a paper deliverable's own tier
    table); `deliverable` names what was annotated, for the prompt."""
    from .brain import Brain, ollama_url
    o = cfg.get("ollama", {})
    b = Brain(ollama_url(o),
              o.get("coordinator", "qwen3.6:27b-16k"),
              o.get("worker", "llama3.1:8b"), tool="haarpi")
    lines = [f'- ({c["author"]}) {c["text"]}' for c in check["unresolved"]]
    if check["reviewer_changes"]:
        lines.append(f"- ({check['reviewer_changes']} direct tracked-change edits by the reviewer)")
    prompt = STAGE_PROMPTS[stage].format(
        annotations="\n".join(lines),
        deliverable=_DELIVERABLE_LABEL.get(deliverable, deliverable or "draft"),
    )
    plan = _parse_json_obj(b.coordinator(prompt, _SYS, think=False))
    tiers = tiers or STAGE_TIERS[stage]
    if plan.get("tier") not in tiers:
        plan["escalate"] = plan.get("tier")
        # unknown/escalate tier -> the heaviest chain this stage has
        plan["tier"] = list(tiers)[-1]
    return plan


# ── the general solution: decompose → sequence → instruct (litreview) ─────────
# Instead of collapsing the whole annotation set into ONE tier and running that tier's
# fixed template chain, `haarpi next` (for litreview) enumerates a per-comment TASK LIST,
# derives the chain the tasks require, and steers each verb with what its tasks actually
# need. Open-loop by design: the human is the verification loop — each cycle is a fresh
# decomposition of the current annotations. See DESIGN_next_orchestration.md.

# The verb-need vocabulary. Every unresolved comment maps to exactly one.
_LITREVIEW_NEEDS = ("edit", "sources", "section", "ingest", "cite", "redirect", "correct")

# The classifier prompt is GENERATED from the comment-kind table, the same table the
# deliverable's release guide is rendered from, so the phrasings a reviewer is told to use are
# the phrasings the classifier is told to recognise. See haarpi/comment_kinds.py.
_DECOMPOSE_PROMPT = comment_kinds.decompose_prompt(comment_kinds.LITREVIEW_NARRATIVE)


def decompose(comments: list[dict], cfg: dict) -> list[dict]:
    """Per-comment task list for a litreview annotation set (the 'list all the tasks' step).

    Returns ``[{comments: [texts], need: <one of _LITREVIEW_NEEDS>, query: str}]``. Falls back
    to a single ``edit`` task over everything if the brain returns nothing usable — a bad parse
    must degrade to the safe, in-place chain, never crash the gate.
    """
    from .brain import Brain, ollama_url
    texts = [c["text"] for c in comments]
    if not texts:
        return []
    o = cfg.get("ollama", {})
    b = Brain(ollama_url(o),
              o.get("coordinator", "qwen3.6:27b-16k"),
              o.get("worker", "llama3.1:8b"), tool="haarpi")
    numbered = "\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1))
    prompt = _DECOMPOSE_PROMPT.format(annotations=numbered)
    try:
        raw = _parse_json_obj(b.coordinator(prompt, _SYS, think=False))
        parsed = raw.get("tasks") or []
    except (ValueError, json.JSONDecodeError):
        parsed = []
    return _normalise_tasks(parsed, texts)


def _normalise_tasks(parsed: list[dict], texts: list[str]) -> list[dict]:
    """Coerce the model's task list into the contract, and guarantee total coverage.

    Every comment lands in exactly one task: unknown needs become ``edit``, a comment named
    twice keeps its first task, and any comment the model forgot is swept into a trailing
    ``edit`` task. The result is never empty when there are comments — the chain always has
    something to do, and it is always the safe thing when the model is unsure.
    """
    n = len(texts)
    claimed: set[int] = set()
    tasks: list[dict] = []
    allowed = _LITREVIEW_NEEDS
    for t in parsed:
        need = t.get("need") if isinstance(t, dict) else None
        if need not in allowed:
            need = "edit"
        idxs = []
        for c in (t.get("comments") or []):
            try:
                i = int(c)
            except (TypeError, ValueError):
                continue
            if 1 <= i <= n and i not in claimed:
                claimed.add(i)
                idxs.append(i)
        if not idxs:
            continue
        query = (t.get("query") or "").strip() if isinstance(t, dict) else ""
        task = {"comments": [texts[i - 1] for i in idxs], "need": need, "query": query}
        if need == "topic":
            task["serves"] = sorted({int(x) for x in (t.get("serves") or [])
                                     if str(x).strip().isdigit()})
        if need == "topic_scope":
            num = str(t.get("topic") or "").strip().lstrip("Tt")
            task["topic"] = int(num) if num.isdigit() else None
        if need == "correct":
            task["wrong"] = (t.get("wrong") or "").strip()
            task["right"] = (t.get("right") or "").strip()
            # A correction the model could not pin down to a term pair is not actionable as a
            # substitution. Degrade to `edit` rather than queueing a no-op step.
            #
            # Including the pair that is the SAME term twice. A reviewer usually writes only
            # the right name — "Do you mean the Dystopian Schumpeter-meeting-Keynes (DSK)
            # model? better get the name correct" never says what the document actually has —
            # so the model fills both fields with the correct term and the substitution runs,
            # matches itself, and reports success. That is how a wrong model name survived a
            # cycle whose plan record showed a correction applied.
            if task["right"] and _same_term(task["wrong"], task["right"]):
                task["wrong"] = ""       # resolved against the draft in `next`, not guessed here
            if not task["right"]:
                task["need"] = "edit"
                task.pop("wrong", None)
                task.pop("right", None)
        tasks.append(task)
    missed = [i for i in range(1, n + 1) if i not in claimed]
    if missed:
        tasks.append({"comments": [texts[i - 1] for i in missed],
                      "need": "edit", "query": ""})
    return _promote_explicit_cites(_promote_explicit_sections(tasks))


# A reviewer who writes "a section on X" is asking for STRUCTURE, and an in-place reviser
# structurally cannot add one — it only rewrites the paragraph a comment sits on. The 8B
# coordinator has been seen to file such asks under "sources" (gather more literature), which
# routes to `revise`, which then declines. This is the deterministic floor under the prompt:
# an unambiguous new-section request is a section task no matter what the model called it, so
# the chain re-plans (`report`) instead of sending a reviser at a job it cannot do. Kept tight
# on purpose — an indefinite/new determiner before "section", so "this section is unclear"
# (an edit of existing structure) never trips it.
_SECTION_UNIT = r"(?:section|theme|strand|sub-?topic)"
_SECTION_ASK = re.compile(
    # A determiner, then up to two words of adjective, then the unit. Requiring the determiner
    # IMMEDIATELY before it missed "add an entire section on X" and "another important section"
    # -- ordinary phrasings a reviewer has no reason to avoid. The unit list matches the words
    # _DECOMPOSE_PROMPT already invites ("a new section, theme, strand, or sub-topic"): the
    # deterministic floor was narrower than the vocabulary the prompt asks for, so a reviewer
    # writing "an entire theme" fell through to the 8B model, which flattened it to an edit.
    rf"\b(?:a|an|another|new|separate|dedicated|standalone|whole|entire)\s+"
    rf"(?:\w+\s+){{0,2}}{_SECTION_UNIT}\b"
    rf"|\bits own\s+(?:\w+\s+){{0,1}}{_SECTION_UNIT}\b"
    rf"|\badd a\s+(?:\w+\s+){{0,2}}{_SECTION_UNIT}\b",
    re.IGNORECASE)


def _promote_explicit_sections(tasks: list[dict], keep: tuple = ()) -> list[dict]:
    """Move any comment that unambiguously asks for a new section into a ``section`` task.

    Coverage is preserved: a promoted comment leaves its old task and joins the section task,
    a task emptied by promotion is dropped, and a comment's own words become the section's
    ``query`` (the exact focus the report/gather is steered by)."""
    promoted: list[str] = []
    kept: list[dict] = []
    for t in tasks:
        if t["need"] in keep:          # a kind the floor must not second-guess
            kept.append(t)
            continue
        if t["need"] == "section":
            # SPLIT it. A task already typed `section` used to pass straight through, so when
            # the model got the classification right and grouped three section asks into one
            # task, they stayed fused — one query, one planned section, and two of the three
            # requests answered by whatever the first one produced. Each comment that asks for
            # a section is its own section, whoever grouped them.
            solo = [c for c in t["comments"] if _SECTION_ASK.search(c)]
            rest = [c for c in t["comments"] if not _SECTION_ASK.search(c)]
            promoted += solo
            if rest:
                # Grouped under `section` but not itself a section ask: keep them together as
                # the task the model made, minus the ones now standing on their own.
                kept.append({**t, "comments": rest})
            continue
        stay = [c for c in t["comments"] if not _SECTION_ASK.search(c)]
        promoted += [c for c in t["comments"] if _SECTION_ASK.search(c)]
        if stay:
            kept.append({**t, "comments": stay})
    for c in promoted:
        kept.append({"comments": [c], "need": "section", "query": c.strip()})
    return kept


# A reviewer who says the papers are ALREADY in Zotero and asks to cite them wants embed-and-cite
# (`build → revise`), NOT a fetch (`ingest`). The 8B coordinator files this under `ingest` even
# when the wording is unambiguous — it sees "cite <author> <year>" and stops there — which is
# exactly the DRvehicle misroute. This is the deterministic floor under the `cite` rule: an
# explicit "already in Zotero / in the collection / in the library" membership assertion is a
# `cite` task no matter what the model called it. Kept tight — it requires naming zotero / the
# collection / the library, so a genuine ingest ("cite Smith 2020", "add @key", "these
# references:") never trips it and gets wrongly routed away from the fetch it needs.
_CITE_ASK = re.compile(
    r"\b(?:added?|already|now|have|has|it'?s|they'?re|these are|are)\b[^.!?]*"
    r"\b(?:zotero|the collection|the library)\b",
    re.IGNORECASE)


def _promote_explicit_cites(tasks: list[dict], keep: tuple = ()) -> list[dict]:
    """Move any comment asserting its papers are ALREADY in Zotero into a ``cite`` task.

    The deterministic floor under decompose rule ``cite``: an explicit "already in Zotero / the
    collection / the library" assertion routes embed-and-cite (``build → revise``), never a fetch
    (``ingest``). ``section``/``redirect`` asks outrank it — they re-plan the review, and run
    first, so their tasks are left intact; only edit/sources/ingest comments are demoted here.
    Coverage is preserved exactly as in :func:`_promote_explicit_sections`."""
    promoted: list[str] = []
    kept: list[dict] = []
    for t in tasks:
        if t["need"] in ("section", "redirect", "cite") + tuple(keep):
            kept.append(t)
            continue
        stay = [c for c in t["comments"] if not _CITE_ASK.search(c)]
        promoted += [c for c in t["comments"] if _CITE_ASK.search(c)]
        if stay:
            kept.append({**t, "comments": stay})
    for c in promoted:
        kept.append({"comments": [c], "need": "cite", "query": ""})
    return kept


def carried_declines(root) -> list[dict]:
    """Sections a previous `revise` could not draft, waiting to be searched for and re-drafted.

    `revise` records a `needs_gather` entry when the corpus cannot carry a planned section. The
    entry already holds a formed search brief — "Evidence linking household consumption
    smoothing behavior to a reduction in firm-level investment" — which used to be written into
    a docx reply and left for a person to retype. Without this the reviewer's comment stayed
    unresolved, the next gate re-planned the identical ask, and `revise` declined it again: a
    loop whose only exit was somebody noticing.

    Entries are consumed once, marked by a `needs_gather_consumed` watermark, so a section that
    has been re-queued is not re-queued forever.
    """
    plans = project.list_plans(root)
    seen = max((int(e.get("upto") or 0) for e in plans
                if (e or {}).get("type") == "needs_gather_consumed"), default=0)
    out = []
    for e in plans:
        if (e or {}).get("type") != "needs_gather" or int(e.get("seq") or 0) <= seen:
            continue
        for sec in (e.get("sections") or []):
            if sec.get("heading") and sec.get("missing"):
                out.append(sec)
    return out


def consume_declines(root) -> None:
    """Mark every `needs_gather` entry recorded so far as queued."""
    plans = project.list_plans(root)
    top = max((int(e.get("seq") or 0) for e in plans
               if (e or {}).get("type") == "needs_gather"), default=0)
    if top:
        project.record_plan(root, {"type": "needs_gather_consumed", "upto": top})


def chain_from_tasks(tasks: list[dict]) -> dict:
    """Derive the litreview rework chain, its instructions, and a summary tier FROM the tasks.

    The chain is BUILT, not looked up. Sources reach the corpus by two routes that end the
    same way — a word-sense ``audit`` of what changed, then (for a ``revise`` re-draft) a
    ``build`` that embeds it, because ``revise`` loads a cached corpus and no longer embeds:

      * ``sources``/``section``/``redirect`` fetch new literature: ``gather → collect → audit``.
      * ``ingest`` pulls reviewer-supplied references not yet in Zotero: ``ingest → collect →
        audit`` (collect lets the human add any the fetch missed).
      * ``cite`` names papers the reviewer already put in Zotero: no fetch, no audit (deference
        forbids quarantining sources the reviewer named) — only a ``build`` to embed them.

    The redraft verb is ``report`` ONLY for a ``redirect`` (it re-plans every section and embeds
    inline, so it needs no separate ``build``); every other set redrafts with ``revise``, which
    walks the comments and answers each one in kind — a sentence rewrite for a prose comment, a
    drafted section spliced in at the anchor for a ``section`` ask. ``gather_topics`` and
    ``section_focus`` are the exact queries of the tasks that need them — the specific comments
    deterministically steer the gather.

    ``tier`` is emergent (redirection > gap_fill > cosmetic), so the confirm-gate and notify that
    key on it keep working as a SUMMARY of the decomposition rather than its driver.
    """
    needs = {t["need"] for t in tasks}
    gather_topics = [t["query"] for t in tasks
                     if t["need"] in ("sources", "section", "redirect") and t["query"]]
    section_focus = [t["query"] for t in tasks
                     if t["need"] in ("section", "redirect") and t["query"]]
    corrections = [{"wrong": t["wrong"], "right": t["right"]} for t in tasks
                   if t["need"] == "correct" and t.get("wrong") and t.get("right")]
    needs_sources = bool(needs & {"sources", "section", "redirect"})
    needs_redirect = bool(needs & {"redirect"})
    needs_report = needs_redirect

    steps: list[str] = []
    # A correction is NOT a queued step. It is a deterministic substitution across the brief, the
    # litrev config and the current draft, applied by the planner before the chain is queued, so
    # everything downstream reads the corrected term. Queueing it would make a one-right-answer
    # edit depend on a task running, which is the failure it exists to fix.
    if "ingest" in needs:
        steps.append("ingest")
    if needs_sources:
        steps += ["gather", "collect"]
    elif "ingest" in needs:
        # ingest matches what it can in Zotero and lists the rest; the human finalises those at
        # a collect step before the re-draft.
        steps.append("collect")
    # A changed corpus is word-sense audited before any re-draft reads it.
    if "collect" in steps:
        steps.append("audit")
    # `report` regenerates every section, so it is reachable ONLY from a redirect — a genuine
    # change of direction, where a second full read is the honest price.
    #
    # Everything else redrafts with `revise`, which answers the comments one at a time and
    # matches the response to the ask: a prose comment gets a tracked sentence rewrite, a
    # section ask gets a drafted section spliced in at the comment that asked for it. The verb
    # used to be chosen by the HEAVIEST need in the set, so a single section ask sent the whole
    # annotation set to a verb that could not carry in-place edits and the edits beside it were
    # dropped without a word. Rework is now scaled to each ask rather than to the set.
    redraft = "report" if needs_redirect else "revise"
    # `revise` loads a cached corpus, so a corpus that CHANGED (collect present) or papers the
    # reviewer added straight to Zotero for citing (`cite`) must be EMBEDDED first: `build` runs
    # immediately before revise. A `report` re-draft embeds inline, so it never gets a build.
    if redraft == "revise" and ("collect" in steps or "cite" in needs):
        steps.append("build")
    # A chain whose ONLY work is a correction needs no re-draft: the substitution is
    # deterministic and total, and a reviser adds nothing but the chance of missing an
    # occurrence. It still re-renders so the reviewer gets the corrected document back.
    if not (corrections and needs == {"correct"}):
        steps.append(redraft)
    steps.append("mindmap")     # per-draft diagnostic: regenerate the contribution map beside the draft
    steps.append("comment")

    tier = ("redirection" if "redirect" in needs
            else "gap_fill" if needs_sources else "cosmetic")
    return {"steps": steps, "tier": tier, "corrections": corrections,
            "gather_topics": gather_topics, "section_focus": section_focus}




def opening_chain(directory) -> list[str]:
    """The litreview's first cycle. A fact base settles its questions and topics with the person
    first — before gather, so the hour of searching and the collect sitting come after the scope
    is agreed — and its `report` draws and links its own map."""
    return ["topics", "topics-review", "topics-apply", "gather", "collect", "audit", "build",
            "cards-plan"]












# ── a disputed claim in the paper ─────────────────────────────────────────────
# A reviewer who writes "this isn't what the source says" on a manuscript sentence is disputing
# either the PAPER (the sentence misstates the fact it was drawn from) or the FACT (the sentence
# says what the fact says, so the fact misreads its source). The first is a paper revise with
# the fact in hand; the second is the litreview's `fact` rework, and only `haarpi next` may
# reach across that stage boundary (DESIGN_redline_engine.md, the aggregate() boundary law).

DISPUTES_FILE = "disputes.json"            # beside the paper markup; read by raconteur revise

_DISPUTE_FLOOR = re.compile(
    r"\b(?:is ?n'?o?t what|not what (?:the |it |they )?|does ?n'?o?t say|does not say|"
    r"wrong (?:number|figure|value|year|date)|misstat|misquot|misrepresent|"
    r"check (?:this|that|it) against|says the opposite|not in the (?:source|paper)|"
    r"the (?:source|paper|study|authors?) (?:actually )?(?:says?|found|reports?))",
    re.IGNORECASE)

_DISPUTE_PROMPT = """\
A reviewer commented on a sentence of a paper draft. The sentence cites a source, and was drawn
from a fact extracted from that source (with the passage quoted verbatim from its page).

Reviewer's comment: {comment}
Sentence: {sentence}
Fact (from [@{citekey}], p.{page}): {fact}
Quoted passage: {quote}

Answer two separate questions.
1. "dispute": is the reviewer disputing that the sentence is true to its source — its claim,
   number, or direction — rather than asking for wording, structure, or more sources?
2. "faithful": compare ONLY the sentence with the fact, ignoring the comment. Does the sentence
   say what the fact says — the same claim, the same direction, the same numbers? Paraphrase,
   shortening and leaving details out are faithful. Answer false only if the sentence adds,
   reverses, swaps or changes something the fact says.

Respond ONLY with JSON: {{"dispute": true|false, "faithful": true|false}}"""

# Below this share of the sentence's content words found in its fact, the sentence plainly says
# something else: the paper's error, no model needed. There is no floor the other way — word
# overlap cannot see a swapped role ("narrative aims at abstract truths" shares 92% of its words
# with the fact that says the opposite), so a faithful-looking sentence is always asked about.
_MISSTATED_BELOW = 0.5
_STOPWORDS = frozenset("the and for with that this these those from its their there which who "
                       "whom been than then not are was were has have had into over".split())


def _overlap(sentence: str, fact: str) -> float:
    """Share of the sentence's content words (crudely stemmed) that its fact also uses."""
    def words(t):
        t = re.sub(r"\[@[^\]]+\]", "", (t or "").lower())
        return {re.sub(r"(ies|es|s|ed|ing|ly)$", "", w)
                for w in re.findall(r"[a-z][a-z-]{2,}", t) if w not in _STOPWORDS}
    sw = words(sentence)
    return len(sw & words(fact)) / len(sw) if sw else 0.0


def _dispute_verdict(comment: str, sentence: str, f, cfg: dict) -> str | None:
    """"paper", "source", or None (not a dispute).

    Asking the model "where is the error?" sent every case to the paper — on the 2026-10-15
    bake-off, qwen3.6 blamed the sentence in all 5 cases where it was faithful to a disputed
    fact, so the litreview was never asked to re-read a source. So the model now answers the
    checkable question — does the sentence say what the fact says? — and the route is derived:
    faithful means the fact is what is disputed. Changed numbers, or a sentence sharing under
    half its words with its fact, are the paper's error without asking."""
    from raconteur import factbase
    floor = bool(_DISPUTE_FLOOR.search(comment))
    if floor and (factbase.numbers(sentence) - factbase.numbers(f.text)
                  or _overlap(sentence, f.text) < _MISSTATED_BELOW):
        return "paper"
    from .brain import Brain, ollama_url
    o = cfg.get("ollama", {})
    b = Brain(ollama_url(o), o.get("coordinator", "qwen3.6:27b-16k"),
              o.get("worker", "llama3.1:8b"), tool="haarpi")
    try:
        got = _parse_json_obj(b.coordinator(_DISPUTE_PROMPT.format(
            comment=comment, sentence=sentence, citekey=f.citekey, page=f.page or "?",
            fact=f.text, quote=getattr(f, "quote", "") or "(none)"), _SYS, think=False))
    except Exception:                         # noqa: BLE001 — undecided is not a dispute
        return "paper" if floor else None
    if not got.get("dispute") and not floor:
        return None
    return "source" if got.get("faithful") is True else "paper"


def _paper_disputes(root: Path, m, markup: Path, check: dict, cfg: dict) -> list[dict]:
    """The comments that dispute a claim traced to a fact, each with its verdict."""
    try:
        from raconteur import factbase
    except ImportError:
        return []
    lit_dir = (m.stages.get("litreview") or {}).get("dir") or "litReview"
    fb = factbase.load(Path(root), lit_dir)
    if fb is None:
        return []
    anchors = redline.comment_anchors(markup)
    facts = list(fb.facts.values())
    already = {(d.get("comment"), d.get("citekey")) for e in project.list_plans(root)
               for d in (e.get("disputes") or []) if d.get("where") == "source"}
    out = []
    for c in check["unresolved"]:
        if redline.is_tool_author(c["author"]) or c["id"] not in anchors:
            continue
        rows = [r for r in factbase.trace(anchors[c["id"]]["text"], facts) if r["fact"]]
        if not rows:
            continue
        r = max(rows, key=lambda r: r["overlap"])
        f = r["fact"]
        where = _dispute_verdict(c["text"], r["sentence"], f, cfg)
        if where is None:
            continue
        note = ""
        if where == "source" and (c["text"], f.citekey) in already:
            # Re-read once already for this very comment: a second re-extraction would answer
            # it the same way. The paper is told the source stands, and rewrites or removes.
            where, note = "paper", "the source was already re-read for this comment"
        out.append({"id": c["id"], "comment": c["text"], "sentence": r["sentence"],
                    "citekey": f.citekey, "fact_id": f.id, "fact": f.text, "page": f.page,
                    "quote": getattr(f, "quote", ""), "link": f.link, "where": where,
                    "note": note})
    return out


def _apply_disputes(root: Path, m, markup: Path, disputes: list[dict]) -> list[str]:
    """Write the disputes for raconteur's revise. A dispute at the SOURCE (the claim misreads
    its paper) used to send the fact back through the fact base's rework; that route was retired
    with the fact base (2026-11-13) and nothing replaces it yet: the revise still rewrites or
    removes the sentence, and the plan names each claim disputed at its source, but the claim
    itself is not re-checked."""
    lines = []
    (Path(markup).parent / DISPUTES_FILE).write_text(json.dumps(
        {"markup": Path(markup).name, "disputes": disputes}, indent=2, ensure_ascii=False),
        encoding="utf-8")
    lines.append(f"  disputes written for the revise: {DISPUTES_FILE}")
    for d in disputes:
        if d["where"] == "source":
            lines.append(f"  disputed at the source: {d['fact_id']} — the revise rewrites it; "
                         "the claim is not re-checked")
    return lines


def _tasks_assessment(tasks: list[dict]) -> str:
    """One-line human summary of the task breakdown, for the plan record and the log."""
    from collections import Counter
    counts = Counter(t["need"] for t in tasks)
    order = list(_LITREVIEW_NEEDS)
    return ", ".join(f"{counts[n]}×{n}" for n in order if counts[n])


def _apply_corrections(root: Path, m: project.Manifest, directory: str,
                       corrections: list[dict]) -> dict[str, int]:
    """Substitute a corrected term everywhere the project states it about ITSELF.

    The brief in haarpi.yaml is haarpi's; the litrev config's topic/focus/research_prompt are
    rabbitHole's, reached through the same soft-import as the gather steering. Both must move
    together — the brief seeds a re-init and the config drives every gather, so correcting one
    and not the other leaves the error live in the half that was missed.

    Returns ``{target: substitutions}``, which the caller records on the plan and reports. A
    correction that changes NOTHING is reported as such: it means the term the reviewer named
    is not the term the project holds, and quietly succeeding would hide that.
    """
    counts: dict[str, int] = {}
    for c in corrections:
        wrong, right = c.get("wrong", ""), c.get("right", "")
        if not (wrong and right):
            continue
        try:
            from rabbithole import steering as _rhsteer
        except ImportError:
            _rhsteer = None
        if _rhsteer is not None:
            try:
                for k, v in _rhsteer.apply_correction(directory, wrong, right).items():
                    counts[k] = counts.get(k, 0) + v
            except Exception as e:  # noqa: BLE001 — never crash the gate on a steering write
                print(f"  [warn] could not correct the litrev config ({e})")
        try:
            from rabbithole.steering import _sub_term
            new_brief, n = _sub_term(m.brief, wrong, right)
        except ImportError:
            new_brief, n = m.brief, 0
        if n:
            m.brief = new_brief
            project.save_manifest(m, root)
            counts[project.MANIFEST] = counts.get(project.MANIFEST, 0) + n
    return counts


def _same_term(a: str, b: str) -> bool:
    """Whether two terms are the same string for correction purposes (case/punctuation-loose)."""
    norm = lambda s: " ".join(re.sub(r"[^\w\s]", " ", (s or "").lower()).split())  # noqa: E731
    return bool(norm(a)) and norm(a) == norm(b)


# A term the review uses that looks like a proper name. ONE alternative, not two competing
# ones: a capitalised word, each optionally carrying hyphenated continuations whose parts may
# be lowercase ("Schumpeter-meeting-Keynes"), repeated across spaces. Two branches raced here
# and fragmented the very name this exists to find — "The Dosi-Stiglitz-Keynes" came back as
# "The Dosi" plus "Stiglitz-Keynes", because the word-sequence branch won at "The" and the
# hyphen branch got the remainder.
_NAME_WORD = r"[A-Z][\w’']*(?:[-–][A-Za-z][\w’']*)*"
_NAMEY = re.compile(rf"\b{_NAME_WORD}(?:\s+{_NAME_WORD})*")
# Sentences start with a capital; an article carried into a name makes it a different string
# from the one the reviewer means, and a substitution keyed on it would corrupt correct text.
_LEADING_ARTICLE = re.compile(r"^(?:The|A|An|This|These|Those|Its|Their|Our)\s+")


def _significant(term: str) -> set[str]:
    """Content words of a term, for deciding whether one name says anything another does not."""
    return {w for w in re.sub(r"[^\w\s]", " ", (term or "").lower()).split()
            if w not in {"the", "a", "an", "of", "and", "model", "models", "framework",
                         "frameworks", "approach", "family"}}


def _recover_wrong_term(markup, right: str, comment: str, cfg: dict) -> str:
    """Find the term the draft uses where the reviewer says it should say ``right``.

    A reviewer almost never states the wrong name. They write "Do you mean the Dystopian
    Schumpeter-meeting-Keynes (DSK) model? better get the name correct" — the correct name and
    nothing else, because the wrong one is in front of them on the page. Asked for a pair, the
    model then fills BOTH fields with the correct term; the substitution runs, matches itself,
    reports one hit, and the wrong name survives another cycle under a plan record that says a
    correction was applied.

    So the wrong term is looked up where it actually lives: in the draft. Returns "" when it
    cannot be identified, which leaves the ask to the reviser as an ordinary edit rather than
    queueing a substitution that would rewrite the wrong thing.
    """
    try:
        from docx import Document
        from . import redline
        body = []
        for p in Document(str(markup)).paragraphs:
            t = redline.flatten_paragraph(p._p).strip()
            if t.lower().startswith("annotated bibliography"):
                break                       # quotations below here are verbatim by design
            body.append(t)
        text = "\n".join(body)
        right_words = _significant(right)
        seen = {}
        for m in _NAMEY.findall(text):
            m = _LEADING_ARTICLE.sub("", m).strip(" .,;:")
            words = _significant(m)
            # A wrong name is wrong because it SAYS something the right one does not. A
            # candidate whose content words all appear in the correct term is a variant or a
            # fragment of it — "Dystopian Schumpeter" against "Dystopian Schumpeter-meeting-
            # Keynes (DSK) model" — and substituting on it would rewrite text that is already
            # correct, duplicating the tail of the name it matched a prefix of.
            if not words or words <= right_words:
                continue
            # One bare capitalised word is a sentence opener far more often than a model name.
            if len(words) < 2 and "-" not in m and "–" not in m:
                continue
            seen[m] = seen.get(m, 0) + 1
        # Frequent names first: a term the review leans on is likelier the one being corrected
        # than a one-off proper noun, and it bounds the prompt.
        cands = [w for w, _n in sorted(seen.items(), key=lambda kv: -kv[1])[:40]]
        if not cands:
            return ""
        # THE DETERMINISTIC FLOOR. A corrupted name keeps part of the original — that is what
        # makes it a corruption rather than an unrelated phrase. "Dosi-Stiglitz-Keynes" holds
        # onto "Keynes" from "Dystopian Schumpeter-meeting-Keynes"; nothing else in the review
        # shares a word with it. On the real draft that singled it out 1-in-20, while the 27B
        # coordinator, handed the same clean list, answered NONE and the correction was lost.
        # A judgement call the evidence already answers should not be put to a model.
        overlapping = [c for c in cands if _significant(c) & right_words]
        if len(overlapping) == 1:
            print(f"  correction: {overlapping[0]!r} is the only name in the draft sharing "
                  f"wording with {right!r}")
            return overlapping[0]
        # Several near-misses, or none: now it is a real judgement, so ask — narrowed to the
        # overlapping ones when there are any.
        cands = overlapping or cands
        o = cfg.get("ollama", {})
        from .brain import Brain, ollama_url
        b = Brain(ollama_url(o),
                  o.get("coordinator", "qwen3.6:27b-16k"),
                  o.get("worker", "llama3.1:8b"), tool="haarpi")
        raw = b.coordinator(
            f"A reviewer left this note on a literature review:\n{comment}\n\n"
            f"They are saying the correct name is: {right}\n\n"
            f"Names the review currently uses:\n"
            + "\n".join(f"  - {c}" for c in cands)
            + "\n\nWhich ONE of those names is the reviewer saying is wrong — the name being "
              "used where it should say the correct name above? Answer with that name exactly "
              'as listed, or NONE if none of them is it. Respond with ONLY a JSON object: '
              '{"wrong": "..."}',
            "You identify which term a reviewer is correcting. Respond with ONLY a JSON object.",
            think=False)
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        got = (json.loads(m.group(0)).get("wrong") or "").strip() if m else ""
        # Only accept a term the review actually uses: a hallucinated pair would substitute
        # across the whole document, which is the one edit with no local blast radius.
        return got if got in seen else ""
    except Exception as e:  # noqa: BLE001
        print(f"  [warn] could not identify the term to correct ({e}); left as an edit")
        return ""


def _narrative_occurrences(markup, term: str) -> int:
    """How many times the narrative says ``term``. Bounded at the annotated bibliography,
    whose claims are quotations `revise` will not rewrite — counting them would promise a
    correction that is deliberately never made there."""
    if not term:
        return 0
    try:
        from docx import Document
        from rabbithole.steering import _sub_term
        from . import redline
        n = 0
        for p in Document(str(markup)).paragraphs:
            t = redline.flatten_paragraph(p._p)
            if t.strip().lower().startswith("annotated bibliography"):
                break
            n += _sub_term(t, term, "x")[1]
        return n
    except Exception:  # noqa: BLE001 — a count is not worth failing the gate over
        return 0


def _plan_sections(directory: str, markup, cfg: dict, section_focus: list[str]) -> list[dict]:
    """Turn each "add a section on X" ask into the heading and claim it will become, HERE —
    before the gather that has to find the literature for it.

    The ordering used to be the other way round: gather searched the reviewer's raw prose, and
    the section was planned hours later inside `revise`, from whatever the search had returned.
    So the good query — a six-word heading and a one-sentence claim — was produced only after
    the one chance to use it had passed, and the search ran on wording like "nation-level drives
    to reduce supply chain dependencies ... (exactly the elephant in the room)", asides and all.

    Planning first buys three things: the gather searches the section rather than the request,
    the plan record shows the author what is about to be written and looked for before a long
    chain is committed, and `revise` drafts the section the corpus was actually filled for
    instead of re-planning against a corpus it never asked to be built.

    Returns ``[{"ask", "heading", "claim"}]``; an empty list on any failure, which simply leaves
    the chain steering on the raw asks as before.
    """
    if not section_focus:
        return []
    try:
        from rabbithole import config as rhconfig, graft as _rhgraft
        from rabbithole.summarize import Section
        from .brain import Brain, ollama_url
    except ImportError:
        return []
    try:
        rcfg = rhconfig.load_project(directory)
        existing = [Section(heading=h, claim="") for h in _existing_headings(markup)]
        o = cfg.get("ollama", {})
        b = Brain(ollama_url(o),
                  o.get("coordinator", "qwen3.6:27b-16k"),
                  o.get("worker", "llama3.1:8b"), tool="haarpi")
        out: list[dict] = []
        for ask in section_focus:
            # One ask at a time: fusing them is how three separate requests became one section
            # with three identical replies, and a planner that fuses them re-creates that here.
            for sec in _rhgraft._plan_new_sections(b, rcfg, existing, [ask], max_new=2):
                out.append({"ask": ask, "heading": sec.heading, "claim": sec.claim})
                existing.append(sec)     # so the next ask cannot re-plan the same section
        return out
    except Exception as e:  # noqa: BLE001 — planning is an improvement to the steering, not a gate
        print(f"  [warn] could not pre-plan the requested section(s) ({e}); "
              f"steering the gather on the asks as written")
        return []


def _existing_headings(markup) -> list[str]:
    """The draft's current section headings, so a planned section cannot duplicate one."""
    from docx import Document
    from . import redline
    out = []
    for p in Document(str(markup)).paragraphs:
        if redline.is_heading_style(p.style.name if p.style is not None else ""):
            t = redline.flatten_paragraph(p._p).strip()
            if t:
                out.append(t)
    return out


def _write_litreview_steering(directory: str, built: dict) -> str | None:
    """INSTRUCT the gather/report: write a new numbered litrev config carrying the tasks' queries.

    This is the channel the current classify path never wrote — its gather_topics went only into
    a task description and steered nothing. The config helpers live in rabbitHole (litreview's
    own config format); haarpi soft-imports them, exactly as it soft-imports raconteur for the
    paper ladder, so there is no hard dependency and a stack without rabbitHole degrades quietly.
    """
    if not (built["gather_topics"] or built["section_focus"]):
        return None
    try:
        from rabbithole import steering as _rhsteer
    except ImportError:
        return None
    extra_focus = "; ".join(built["section_focus"])
    try:
        if "gather" in built["steps"]:
            fp = _rhsteer._write_gap_config(
                directory, {"gather_topics": built["gather_topics"]}, extra_focus)
        elif extra_focus:
            fp = _rhsteer._write_section_config(directory, extra_focus)
        else:
            return None
    except Exception as e:  # noqa: BLE001 — a steering-config failure must not crash the gate;
        print(f"  [warn] could not write gather-steering config ({e}) — "
              f"the chain will run unsteered")   # the chain still runs, just from the base config
        return None
    return getattr(fp, "name", str(fp))


def _print_authors(m: project.Manifest) -> None:
    people = project.authors(m)
    if not people:
        print("  (none recorded)")
        return
    corr = project.corresponding_authors(m)
    for i, a in enumerate(people, 1):
        tags = []
        if a.get("initials"):
            tags.append(f"[{a['initials']}]")
        if a.get("corresponding"):
            tags.append("✉ co-corresponding" if len(corr) > 1 else "✉ corresponding")
        print(f"  {i}. {a['name']}" + (f"  {' '.join(tags)}" if tags else ""))
        for aff in a.get("affiliations", []):
            print(f"       affiliation: {aff}")
        if a.get("orcid"):
            print(f"       orcid: {a['orcid']}")
        # An email is printed only where it will be published — for a non-corresponding
        # author it is recorded but not rendered, and showing it here implies otherwise.
        if a.get("email"):
            shown = "published" if a.get("corresponding") else "not published"
            print(f"       email: {a['email']} ({shown})")


def _ask_affiliations(current: list[str] | None = None) -> list[str]:
    """Affiliations, one per prompt until a blank line.

    Asked as a list rather than a field because a joint appointment is ordinary and an
    author mid-move between institutions needs both. Offering only one, then asking the
    author to jam two into a string, records something no renderer can number.
    """
    out: list[str] = []
    for i, existing in enumerate(list(current or []) + [""], start=1):
        got = _ask(f"affiliation {i} (blank to finish)", existing)
        if not got:
            break
        out.append(got)
    while True:
        got = _ask(f"affiliation {len(out) + 1} (blank to finish)")
        if not got:
            return out
        out.append(got)


def _author_wizard(root: Path, m: project.Manifest) -> int:
    """Edit the author list by conversation rather than by flag.

    Authorship changes at moments that are ABOUT the change — a collaborator joins, an
    affiliation moves, correspondence passes to someone else. At that moment the person
    editing does not know this tool's flag names, and a half-remembered flag silently
    records a half-right author. The wizard shows the list, asks, and shows it again.
    """
    print(f"authors of {m.short_title or m.name} (in authorship order):")
    _print_authors(m)
    while True:
        print()
        choice = _ask("[a]dd, [e]dit, [r]emove, [m]ove, [d]one", "d").lower()[:1]
        if choice in ("d", "q", ""):
            return 0
        people = project.authors(m)
        if choice == "a":
            name = _ask("name")
            if not name:
                print("  no name — nothing added.")
                continue
            entry = {"name": name,
                     "initials": _ask("initials (their chain suffix, e.g. JR)"),
                     "affiliations": _ask_affiliations(),
                     "orcid": _ask("ORCID")}
            entry["email"] = _ask("email")
            entry["corresponding"] = _ask("corresponding author? [y/N]", "n")\
                .lower().startswith("y")
            if entry["corresponding"] and not entry["email"]:
                # The flag's whole effect is to publish the address. Recording one without
                # the other produces a corresponding author a reader cannot correspond with.
                print("  note: corresponding authors are published with an email, and this "
                      "one has none.")
            people.append(project.normalize_author(entry))
        elif choice in ("e", "r", "m"):
            if not people:
                print("  no authors yet.")
                continue
            who = _ask("which (number or name)")
            target = _match_author(people, who)
            if target is None:
                print(f"  no author matching '{who}'.")
                continue
            if choice == "r":
                people = [a for a in people if a is not target]
            elif choice == "m":
                pos = _ask(f"new position 1..{len(people)}")
                if not pos.isdigit():
                    print("  not a position — unchanged.")
                    continue
                people = [a for a in people if a is not target]
                people.insert(max(0, min(len(people), int(pos) - 1)), target)
            else:
                for key, label in (("name", "name"), ("initials", "initials")):
                    got = _ask(label, target.get(key, ""))
                    if got:
                        target[key] = got
                    else:
                        target.pop(key, None)
                target["affiliations"] = _ask_affiliations(target.get("affiliations"))
                for key, label in (("orcid", "ORCID"), ("email", "email")):
                    got = _ask(label, target.get(key, ""))
                    if got:
                        target[key] = got
                    else:
                        target.pop(key, None)
                was = "y" if target.get("corresponding") else "n"
                if _ask("corresponding author? [y/N]", was).lower().startswith("y"):
                    target["corresponding"] = True
                else:
                    target.pop("corresponding", None)
        else:
            print("  didn't catch that.")
            continue
        m.authors = [project.normalize_author(a) for a in people]
        project.save_manifest(m, root)
        print(f"\nauthors of {m.short_title or m.name} (in authorship order):")
        _print_authors(m)


def _match_author(people: list[dict], who: str) -> dict | None:
    """By 1-based position, initials, or name — whichever the human typed."""
    who = (who or "").strip()
    if not who:
        return None
    if who.isdigit() and 1 <= int(who) <= len(people):
        return people[int(who) - 1]
    for a in people:
        if a.get("initials", "").lower() == who.lower():
            return a
    for a in people:
        if a["name"].lower() == who.lower() or who.lower() in a["name"].lower():
            return a
    return None


def run_authors(root: Path, action: str = "", name: str = "", initials: str = "",
                affiliation: str | list[str] = "", email: str = "", orcid: str = "",
                position: int | None = None, corresponding: bool | None = None,
                interactive: bool | None = None) -> int:
    """Read and edit the project's author list.

    Authorship changes mid-project — a collaborator joins after the one-pager circulates —
    and when it does it must change in ONE place and be picked up by every document
    generated afterwards. Typing a name into a draft makes it prose, and prose is lost on
    the next major revision; this writes it to the manifest, above every stage.

    The tool records what it is told and nothing more. It does not infer an affiliation
    from a name, order the list, or assign CRediT roles — those are the author's calls.
    """
    m = project.load_manifest(root)
    current = project.authors(m)

    if not action:
        # Bare `haarpi authors` is the wizard — but only where someone is there to answer.
        # A queued task inheriting a non-tty must print and exit, never block the runner
        # on input() nobody will type.
        if interactive if interactive is not None else sys.stdin.isatty():
            return _author_wizard(root, m)
        action = "list"

    if action == "list":
        if not current:
            print("haarpi authors: none recorded — run `haarpi authors` to add them.")
            return 0
        print(f"authors of {m.short_title or m.name} (in authorship order):")
        _print_authors(m)
        if m.initials and m.initials not in [a.get("initials") for a in current]:
            print(f"\nnote: this project's chain suffix is _{m.initials}, which is not "
                  f"any listed author's initials.")
        return 0

    if action == "add":
        if not name.strip():
            print("haarpi authors add: --name is required.", file=sys.stderr)
            return 2
        if any(a["name"].lower() == name.strip().lower() for a in current):
            print(f"haarpi authors: '{name}' is already listed — use `set` to edit them.",
                  file=sys.stderr)
            return 2
        entry = project.normalize_author(
            {"name": name, "initials": initials, "affiliations": affiliation,
             "email": email, "orcid": orcid, "corresponding": bool(corresponding)})
        # position is 1-based authorship order; absent means append.
        if position is None or position > len(current):
            current.append(entry)
        else:
            current.insert(max(0, position - 1), entry)
        m.authors = current
        project.save_manifest(m, root)
        print(f"haarpi authors: added {entry['name']} "
              f"({len(current)} author(s) on {m.short_title or m.name})")
        return 0

    if action in ("set", "remove"):
        match = [a for a in current if a["name"].lower() == name.strip().lower()
                 or (initials and a.get("initials", "").lower() == initials.lower())]
        if not match:
            print(f"haarpi authors: no author matching '{name or initials}'.",
                  file=sys.stderr)
            return 2
        target = match[0]
        if action == "remove":
            current = [a for a in current if a is not target]
            m.authors = current
            project.save_manifest(m, root)
            print(f"haarpi authors: removed {target['name']}")
            return 0
        for k, v in (("name", name), ("initials", initials),
                     ("email", email), ("orcid", orcid)):
            if v:
                target[k] = v.strip()
        if affiliation:
            # Replaces the whole list: `set --affiliation A --affiliation B` states what
            # the affiliations ARE, so a correction cannot silently leave a stale one behind.
            target["affiliations"] = project.author_affiliations(
                {"affiliations": affiliation})
        if corresponding is not None:
            # Explicit False must be able to REMOVE the flag; `if corresponding:` would
            # make --no-corresponding silently do nothing.
            if corresponding:
                target["corresponding"] = True
            else:
                target.pop("corresponding", None)
        m.authors = current
        project.save_manifest(m, root)
        print(f"haarpi authors: updated {target['name']}")
        return 0

    print(f"haarpi authors: unknown action '{action}'.", file=sys.stderr)
    return 2


# ── the verb ─────────────────────────────────────────────────────────────────

# Directories that hold spent or reference copies rather than live work. `old/` is where a
# discard goes (moved, never deleted), and a file there must never read as this turn's markup.
_NOT_LIVE = {"old", "templates", "figures"}


def _markup_dirs(root: Path, m: project.Manifest, stage: str) -> list[Path]:
    """Every directory under a stage that may hold live markup.

    raconteur gives each deliverable its own folder — paper/onepager/,
    paper/css2026/outline/, paper/css2026/manuscript/ — so a scan of the stage root and its
    output/ no longer sees the work. Walks instead, skipping the archive: the alternative
    is a planner that reports "nothing to do" for a stage full of finished markup, which is
    the exact silent success this function was fixed for once already.
    """
    base = m.stage_dir(root, stage)
    return project.live_dirs(base) if base.is_dir() else []


def find_finished_markup(root: Path, m: project.Manifest) -> tuple[str, Path] | None:
    """Newest in-flight file a HUMAN touched last — the markup whose gate task was just
    marked done.

    "A human is done" is: the chain ends in a token that is not the tool's, and the file is
    not a release. It is deliberately NOT "the chain ends in `m.initials`". That test asked
    whether ONE named person went last, so a co-author with the final pass
    (`…_ra_DCR_JR.docx`) left a fully annotated document that this function could not see —
    `haarpi next` printed "nothing to do", exited 0, and the ladder stalled with the work
    sitting in the directory. ``naming.find_user_revision`` already defined it this way; the
    two definitions are now one.

    Scans the stage root alongside output/: raconteur's working chain lives at
    paper/ root (same convention latest_release's root-scan tier serves)."""
    best: tuple[float, str, Path] | None = None
    for stage in m.stages:
        for d in _markup_dirs(root, m, stage):
            for p in d.glob("*.docx"):
                parsed = naming.parse(p, m.short_title)
                # The literature review is gated on its claims page, not a redline (2026-11-13):
                # an old litreview draft left marked up is history, not work to plan.
                if not parsed or stage == "litreview":
                    continue
                _, chain, _ = parsed
                # A release's last token is a deliverable word ("…_litreview.docx") — not
                # the tool's, and emphatically not a reviewer's; without this it reads as
                # markup on itself.
                # ...or the tool's own draft, signed off by the author in the terminal as an
                # interview ended (`haarpi.signoff`): reviewed in session, so finished markup.
                if chain and not naming.is_release(chain) and (
                        chain[-1].lower() != "ra" or signoff.signed_off(root, p)):
                    t = p.stat().st_mtime
                    if best is None or t > best[0]:
                        best = (t, stage, p)
            # A deck (.pptx) is reviewed IN PLACE — PowerPoint comments live in the same file the
            # tool drafted (`…_deck_ra.pptx`); there is no rename to a reviewer's initials. So the
            # "a human went last" signal is a HUMAN's comment, not the chain tail. razzle's own
            # illustration note is a tool's comment and says nothing about the author — unless the
            # author resolved it, which is theirs. Choosing an illustration is theirs too. A draft
            # nobody has touched is not finished markup; a release (bare chain) is never markup.
            for p in d.glob("*.pptx"):
                parsed = naming.parse(p, m.short_title)
                if not parsed or naming.is_release(parsed[1]):
                    continue
                touched = any(not redline.is_tool_author(c["author"]) or c["resolved"]
                              for c in redline.pptx_comment_threads(p))
                to_place, picked_at = _deck_picks(p.parent)
                if touched or to_place:
                    t = max(p.stat().st_mtime, picked_at)
                    if best is None or t > best[0]:
                        best = (t, stage, p)
            # The claims gate (2026-11-13): the person's saved answers ARE the markup —
            # `…_litreview_gate_ra_DCR.json`, its chain ending in their initials.
            if stage == "litreview":
                got = _gate_answers(d, m)
                if got and (best is None or got[0] > best[0]):
                    best = (got[0], stage, got[1])
    # A methods review's gate (2026-11-23) is design-stage markup: the review is a rung of
    # design, and its folder sits beside the stage's, not under it.
    if "design" in m.stages and project.has_methods_review(root, m):
        got = _gate_answers(_methods_dir(root) / "output", m)
        if got and (best is None or got[0] > best[0]):
            best = (got[0], "design", got[1])
    return (best[1], best[2]) if best else None


def _gate_answers(d: Path, m: project.Manifest) -> tuple[float, Path] | None:
    """The newest saved gate answers in `d` (`…_gate_ra_DCR.json`), with its time."""
    best = None
    if not d.is_dir():
        return None
    for p in d.glob("*.json"):
        parsed = naming.parse(p, m.short_title)
        if not parsed or "gate" not in parsed[1] or naming.is_release(parsed[1]) \
                or parsed[1][-1].lower() == "ra":
            continue
        t = p.stat().st_mtime
        if best is None or t > best[0]:
            best = (t, p)
    return best


def _methods_dir(root: Path) -> Path:
    from rabbithole import config as rh
    return root / rh.REVIEW_KINDS["methods"].dir



# ── the claims gate ───────────────────────────────────────────────────────────
# A literature review grounded claim by claim (rabbithole.ground, adopted 2026-11-13) is gated
# on one page, not a redline: the person judges a sample of confirmed claims and says what is
# missing, and saves their answers. This reads those answers. Nothing needs a model, because
# every answer is already one of a few kinds, so the rework is read off them directly:
#
#   pass, nothing missing    release the claims (minus any judged wrong), advance downstream
#   pass, ideas missing      no release yet: search for them, card what comes in, a new gate
#   no confidence            no release: Cale and Claude find what let wrong claims through,
#                            then a fresh gate on a fresh sample
#   hold                     nothing, and nothing queued
#
# A canary kind that holds the release blocks it whatever the answers say (rabbithole.canaries).

CLAIMS_REWORK = {
    "missing": ["gather", "collect", "audit", "build", "cards-plan"],
    "no_confidence": ["cards-review", "cards-gate", "gate"],
}
# The same, for a methods review: its search is the scope rung's (design-stage steps), and its
# no-confidence chain runs the literature verbs under the methods review's name.
METHODS_REWORK = {
    "missing": ("design", ["methods_gather", "methods_collect", "methods_build", "methods_ground"]),
    "no_confidence": ("methodsreview", ["cards-review", "cards-gate", "gate"]),
}


# ── the grounding graph ───────────────────────────────────────────────────────
# Hours per paper still to do, from bench FP on FirmPathways (191 papers, 2026-11-10..13). A
# step's work grows with its papers, so these scale it; the realised history of one run (say
# 190 papers) would be the wrong estimate for the next (say 6), and is not used for them.
CARD_RATES = {"kind": 15 / 3600, "extract": 0.2, "reread": 0.055, "confirm": 0.011, "own": 0.012,
              # not measured yet: one non-thinking call a paper, ~36 s (2026-11-13 guess)
              "topics": 0.01,
              # DigiPros benches: 1775 read 38 papers in 3.9 h, 1829 read 10 in 0.73 h
              "options": 0.1}
# Steps sized by the run, not by its papers: roles 0.02 h and table 0.18-0.20 h on 38 papers.
CARD_FIXED_HOURS = {"cards-roles": 0.05, "cards-table": 0.25, "cards-roles-check": 0.05}
CARD_MIN_HOURS = 0.05
EXTRACT_PART_HOURS = 8.0       # one extract task's work: a reboot loses at most this much


def grounding_plan(need: dict) -> list[dict]:
    """The grounding as tasks, each naming every task it waits on (by step name). Pure: no
    trundlr, so it is tested on its own. A step with nothing to do is left out, and what
    waited on it waits on what it waited on."""
    import math
    hrs = lambda step, n: round(max(CARD_MIN_HOURS, CARD_RATES[step] * n), 3)    # noqa: E731
    tasks: list[dict] = [{"step": "cards-init", "after": []}]
    kinds = [f"cards-kind-{i}" for i, n in enumerate(need["kind"].values(), 1) if n]
    for i, n in enumerate(need["kind"].values(), 1):
        if n:
            tasks.append({"step": f"cards-kind-{i}", "after": ["cards-init"], "hours": hrs("kind", n)})
    parts = math.ceil(need["extract"] * CARD_RATES["extract"] / EXTRACT_PART_HOURS) if need["extract"] else 0
    extracts = []
    for k in range(parts):
        n = len(range(k, need["extract"], parts))
        name = f"cards-extract#{k + 1}"
        extracts.append(name)
        tasks.append({"step": "cards-extract", "name": name, "after": ["cards-init"],
                      "hours": hrs("extract", n), "part": (k, parts)})
    # A methods review reads each paper once more, for its options; those items are claims
    # too, so the canaries are planted from them as well.
    if need.get("options"):
        tasks.append({"step": "cards-options", "after": ["cards-init", *extracts],
                      "hours": hrs("options", need["options"])})
        extracts.append("cards-options")
    tasks.append({"step": "cards-plant", "after": ["cards-init", *extracts]})
    rereads = [f"cards-reread-{i}" for i, n in enumerate(need["reread"].values(), 1) if n]
    for i, n in enumerate(need["reread"].values(), 1):
        if n:
            tasks.append({"step": f"cards-reread-{i}", "after": ["cards-plant"], "hours": hrs("reread", n)})
    tasks.append({"step": "cards-locate", "after": ["cards-plant", *rereads]})
    last = []
    for s in ("confirm", "own"):
        for i, n in enumerate(need[s].values(), 1):
            if n:
                name = f"cards-{s}-{i}"
                last.append(name)
                tasks.append({"step": name, "after": ["cards-locate", *(kinds if s == "own" else [])],
                              "hours": hrs(s, n)})
    tasks.append({"step": "cards-close", "after": ["cards-locate", *last]})
    if need.get("topics"):
        tasks.append({"step": "cards-topics", "after": ["cards-close"], "hours": hrs("topics", need["topics"])})
    scored = "cards-topics" if need.get("topics") else "cards-close"
    before_gate = [scored]
    if "roles" in need:           # a methods review: the gate opens with its tables
        tasks += [{"step": "cards-roles", "after": [scored]},
                  {"step": "cards-table", "after": ["cards-roles"]},
                  {"step": "cards-roles-check", "after": ["cards-roles"]}]
        for t in tasks[-3:]:
            t["hours"] = CARD_FIXED_HOURS[t["step"]]
        before_gate = ["cards-table", "cards-roles-check"]
    tasks += [{"step": "cards-gate", "after": before_gate},
              {"step": "gate", "after": ["cards-gate"]},
              {"step": "next", "after": ["gate"]}]
    for t in tasks:
        t.setdefault("name", t["step"])
    return tasks


def queue_grounding(root: Path, m: project.Manifest, client, tr_cfg: dict, *,
                    stage: str = "litreview", dry_run: bool = False) -> dict:
    """Size the grounding from the card store and queue it as a graph. `stage` "methodsreview"
    grounds the methods review: its commands name the review, and its titles carry "methods"
    where a venue goes, as every bench chain's did ("rabbithole cards-options methods 6")."""
    from rabbithole import config as rh, ground as rground
    methods = stage == "methodsreview"
    venue = STAGE_VENUE[stage] if methods else ""
    need = rground.need(root / rh.REVIEW_KINDS["methods"].dir if methods else root)
    plan = grounding_plan(need)
    if dry_run:
        return {"need": need, "plan": plan, "tasks": []}
    history = client.all_tasks()
    titles = [t.get("title", "") for t in client.tasks_for_project(m.trundlr_project_id)]
    # The graph belongs to the chain whose `cards-plan` queued it: same cycle number.
    # The graph belongs to the chain whose plan step queued it: the same cycle number. A methods
    # review's plan step is the scope rung's `methods_ground`, a design-stage task with its own
    # cycle count, so its graph takes the methods chain's next number instead.
    plans = [p[3] for p in map(_parse_title, titles)
             if p and p[0] == stage and p[1] == "cards-plan" and p[3] is not None]
    cycle = max(plans) if plans else next_cycle(titles, stage, venue)
    ids: dict[str, int] = {}
    queued = []
    # one re-flow for the whole graph, not one per task
    with _batched(client):
        for t in plan:
            step = _GATE_STEP if t["step"] == "next" else _step_of(stage, t["step"])
            command, desc = step.command, step.desc
            tag = venue
            if "part" in t:
                k, n = t["part"]
                if n > 1:
                    command, tag = f"{command} --part {k} --parts {n}", " ".join(
                        x for x in (venue, f"p{k + 1}of{n}") if x)
                    desc = f"{desc} Part {k + 1} of {n}."
            command = _scoped(command, stage)
            hours = t.get("hours") or estimate_hours(history, stage, t["step"], step.hours)
            task = client.create_task(
                _title(stage, t["step"], tag, cycle), m.trundlr_project_id, command=command,
                depends_on_ids=[ids[a] for a in t["after"]], description=desc,
                resource_ids=[i for i in (_resource_id(tr_cfg, k) for k in step.resources) if i],
                duration=hours)
            ids[t["name"]] = task["id"]
            queued.append({"title": task.get("title"), "id": task["id"], "command": command})
    return {"need": need, "plan": plan, "tasks": queued, "cycle": cycle}


def run_ground(root: Path, dry_run: bool = False, review: str = "literature") -> int:
    """`haarpi ground`: the `cards-plan` step; `haarpi ground methods`, the scope rung's
    `methods_ground`."""
    m = project.load_manifest(root)
    tr_cfg = pipeline_config().get("trundlr", {})
    if not m.trundlr_project_id and not dry_run:
        print("haarpi ground: this project has no trundlr project — nothing can be queued.")
        return 2
    client = None if dry_run else trundlr.TrundlrClient(tr_cfg.get("url", ""))
    got = queue_grounding(root, m, client, tr_cfg, dry_run=dry_run,
                          stage="methodsreview" if review == "methods" else "litreview")
    n = got["need"]
    print(f"haarpi ground: {n['papers']} papers, {n['extract']} to extract; verifiers "
          + ", ".join(f"{s} {max(v.values(), default=0)}" for s, v in n.items() if isinstance(v, dict)))
    for t in got["plan"]:
        print(f"  {t['name']:<18} after {', '.join(t['after']) or '-':<40} "
              + (f"{t['hours']} h" if t.get("hours") else ""))
    if not dry_run:
        print(f"haarpi ground: queued {len(got['tasks'])} task(s) (cycle {got['cycle']})")
    return 0


def _gate_hash(markup: Path) -> str:
    import hashlib
    return "claims-" + hashlib.sha256(markup.read_bytes() + markup.name.encode()).hexdigest()[:16]


def _set_aside(markup: Path, gate: dict) -> int:
    """Move the consumed answers and the page they answered into output/archive/gate/."""
    dest = markup.parent / "archive" / "gate"
    n = 0
    for name in {markup.name, gate.get("page") or "", (gate.get("page") or "").replace("_gate_ra", "_gatemap_ra")}:
        p = markup.parent / name
        if name and p.is_file():
            dest.mkdir(parents=True, exist_ok=True)
            p.replace(dest / name)
            n += 1
    return n


def _claims_gate(root: Path, m: project.Manifest, stage: str, markup: Path, *, dry_run: bool,
                 queueing: bool, tr_cfg: dict, skipped: str) -> int:
    from rabbithole import config as rhconfig, gate as rgate, ground as rground
    # A methods review's gate is the design stage's: the review's own folder holds its run, and
    # a pass releases its claims and tables and queues the binding session.
    methods = stage == "design"
    review = _methods_dir(root) if methods else m.stage_dir(root, stage)
    label = "methods review" if methods else "litreview"
    run = rground.Run(review)
    gate, close = run.load("gate"), run.load("close")
    ans = rgate.read_answers(markup, gate)
    holds = close.get("holds") or []
    print(f"haarpi next: {stage} · claims gate")
    print(f"  reading   {markup.name}")
    print(f"  sample    {len(ans['sample']) - len(ans['unjudged'])} of {len(ans['sample'])} judged, "
          f"{len(ans['wrong'])} wrong · missing ideas under {len(ans['missing'])} topic(s) · "
          f"outcome {ans['outcome'] or 'not chosen'}" + (f" · HELD by {'; '.join(holds)}" if holds else ""))
    if ans["outcome"] is None or (ans["outcome"] == "pass" and ans["unjudged"]):
        why = "no outcome chosen" if ans["outcome"] is None else f"{len(ans['unjudged'])} sample claim(s) not judged"
        print(f"haarpi next: the gate is not finished ({why}). Nothing is consumed; finish the page, "
              f"save it again, and re-run `haarpi next`.")
        return 0
    ahash = _gate_hash(markup)
    if project.already_planned(root, ahash):
        print(f"  [stop]    these answers were already planned (hash {ahash}) — loop guard.")
        return 0
    if not dry_run:
        n = rgate.record_judged(review, markup)        # pinned, whatever the outcome
        print(f"  pinned    {n} judged claim(s): never sampled again; any judged wrong stay out")
    if ans["outcome"] == "hold":
        if not dry_run:
            project.record_plan(root, {"type": "gate", "stage": stage, "annotation_hash": ahash,
                                       "markup": markup.name, "outcome": "hold"})
        print(f"haarpi next: {label}: the gate says HOLD — nothing released, nothing queued.")
        return 0

    if ans["outcome"] == "pass" and not ans["missing"] and not holds:
        dst = review / "output" / rgate.release_name(m.short_title, naming.today(),
                                                     gate.get("infix") or "litreview")
        if dry_run:
            print(f"[dry-run] gate passed -> would release {dst.name} "
                  f"({len(ans['wrong'])} judged wrong left out)")
            return 0
        got = rgate.release(review, markup, dst)
        moved = _set_aside(markup, gate)
        archived = _archive_chain(root, m, stage, dst)
        project.record_plan(root, {"type": "gate", "stage": stage, "annotation_hash": ahash,
                                   "markup": markup.name, "release": dst.name,
                                   "archived": archived + moved, "outcome": "pass",
                                   "wrong": ans["wrong"]})
        opened, refreshed = [], []
        if methods:
            # The methods review is a rung, so its pass climbs the ladder: the binding session.
            note = ""
            if queueing:
                try:
                    client = trundlr.TrundlrClient(tr_cfg.get("url", ""))
                    note = _queue_next_rung(root, m, client, tr_cfg, "methodsreview", "", dst,
                                            stage="design")
                except trundlr.TrundlrError as e:
                    note = f"; [trundlr] the binding session was not queued: {e}"
            print(f"haarpi next: methods review: gate PASSED — released {dst.name} "
                  f"({got['claims']} claims from {got['sources']} papers, "
                  f"{got.get('families', 0)} family tables; {got['left_out']} judged wrong "
                  f"left out){note or skipped}")
            return 0
        if queueing:
            try:
                client = trundlr.TrundlrClient(tr_cfg.get("url", ""))
                opened = _advance(root, m, client, tr_cfg)
                refreshed = _refresh_stale(root, m, client, tr_cfg, stage, dst)
            except trundlr.TrundlrError as e:
                print(f"  [trundlr] advance skipped: {e}")
        print(f"haarpi next: litreview: gate PASSED — released {dst.name} ({got['claims']} claims "
              f"from {got['sources']} papers; {got['left_out']} judged wrong left out)"
              + (f"; opened {', '.join(opened)}" if opened else "")
              + (f"; refresh queued for {', '.join(refreshed)}" if refreshed else "") + skipped)
        return 0

    if ans["outcome"] == "pass" and ans["missing"]:
        kind, why = "missing", (f"ideas missing under {', '.join(sorted(ans['missing']))}: searched for "
                                f"and carded before the release")
    else:
        kind = "no_confidence"
        why = (f"canary kind(s) holding the release: {'; '.join(holds)}" if holds and ans["outcome"] == "pass"
               else f"no confidence ({len(ans['wrong'])} of {len(ans['sample'])} sample claims wrong)")
    chain_stage, steps = METHODS_REWORK[kind] if methods else (stage, CLAIMS_REWORK[kind])
    lines = [q for v in ans["missing"].values() for q in v]
    if dry_run:
        tail = "" if steps[-1] in _HANDS_ON else " -> next"
        print(f"[dry-run] {why} -> would queue {' -> '.join(with_ledger(steps))}{tail}"
              + (f"; gather searches: {lines}" if kind == "missing" else ""))
        return 0
    if not queueing:
        print(f"haarpi next: {why}; nothing queued{skipped or ' (no trundlr project)'} — answers not consumed.")
        return 0
    cfg_name = None
    if kind == "missing":
        pc = rhconfig.load_project(str(review))
        pc.gather_topics = list(dict.fromkeys(lines))
        fp = rhconfig.next_project_file(str(review))
        rhconfig.save_project_to(pc, fp)
        cfg_name = fp.name
    client = trundlr.TrundlrClient(tr_cfg.get("url", ""))
    built = queue_chain(client, m.trundlr_project_id, chain_stage, steps, tr_cfg,
                        description=f"Claims gate on {markup.name}: {why}",
                        venue=STAGE_VENUE["methodsreview"] if chain_stage == "methodsreview" else "")
    moved = _set_aside(markup, gate)
    project.record_plan(root, {"type": "rework", "stage": stage, "annotation_hash": ahash,
                               "markup": markup.name, "outcome": ans["outcome"], "rework": kind,
                               "why": why, "config": cfg_name, "archived": moved,
                               "tasks": [t["id"] for t in built["tasks"]]})
    print(f"haarpi next: {label}: {why} — queued {len(built['tasks'])} task(s) "
          f"(cycle {built['cycle']})" + (f"; searches written to {cfg_name}" if cfg_name else ""))
    return 0


def _deck_picks(deck_dir: Path) -> tuple[list[str], float]:
    """The author's illustration picks the deck does not show yet, and when they last picked.

    razzle owns the layout (razzle.illustrate); a stack without razzle has no picks to place."""
    try:
        from razzle import illustrate
    except ImportError:
        return [], 0.0
    return illustrate.needs_placing(deck_dir), illustrate.last_pick_time(deck_dir)


def _route_deck(root: Path, m: project.Manifest, markup: Path, venue: str, check: dict,
                tr_cfg: dict, queueing: bool, dry_run: bool, skipped: str) -> dict | None:
    """The deck's own routing, ahead of the gate. Returns the check the gate should read — the
    AUTHOR's comments only — or None when this has already decided what happens.

    razzle's illustration note is a tool's comment: unresolved, it holds the mint (the gate still
    sees it), but it is never an ask for the classifier to plan, and nothing it says is the author's.

      * the author's own comments open → the usual rework, classified on theirs alone;
      * none, but picks the deck does not show → re-render (`place`) and hand it back;
      * none, and only razzle's note open → waiting on the author: another review step;
      * nothing open → the gate mints it.

    A pick the deck does not show yet always re-renders before a mint — even with the note
    resolved — so what is released is what the author chose.
    """
    human = [c for c in check["unresolved"] if not redline.is_tool_author(c["author"])]
    notes = [c for c in check["unresolved"] if redline.is_tool_author(c["author"])]
    if human:
        return {**check, "unresolved": human}
    to_place, _ = _deck_picks(markup.parent)
    if to_place:
        steps, why = ["place", "comment"], (f"{len(to_place)} illustration pick(s) not yet on the "
                                            f"deck — re-render with them in place")
    elif notes:
        steps, why = ["comment"], ("the only open comment is razzle's illustration note — pick "
                                   "(copy a candidate to chosen.png) or resolve it to go without")
    else:
        return check
    print(f"  deck      {why}")
    if dry_run:
        print(f"[dry-run] would queue: {' -> '.join(with_ledger(steps))} -> next")
        return None
    note = skipped
    if queueing:
        try:
            client = trundlr.TrundlrClient(tr_cfg.get("url", ""))
            q = queue_chain(client, m.trundlr_project_id, "deck", steps, tr_cfg,
                            description=why, venue=venue)
            note = f"; queued {' -> '.join(t['title'] for t in q['tasks'])}"
        except trundlr.TrundlrError as e:
            note = f"; [trundlr] queueing failed ({e}) — queue it manually"
    project.record_plan(root, {"type": "deck_route", "stage": "deck", "venue": venue,
                               "markup": markup.name, "steps": steps})
    print(f"haarpi next: deck ({venue}) not ready to release{note}")
    return None


def _release_dir(root: Path, m: project.Manifest, stage: str, markup: Path) -> Path:
    """Where a release lands: the markup's own deliverable folder, under output/.

    Falls back to the stage's output/ when the markup sits at the stage root (every stage
    but paper, which is the only one with per-deliverable folders)."""
    base = m.stage_dir(root, stage)
    if markup.parent == base or base not in markup.parents:
        return m.output_dir(root, stage)
    home = markup.parent
    if home.name == "output":
        home = home.parent
    return home / "output"


def _render_pptx_pdf(pptx: Path) -> Path | None:
    """A PDF twin of a minted deck, same content as the .pptx, written beside it.

    LibreOffice headless is the only faithful .pptx renderer on a server (python cannot draw
    slides). Best-effort: if `soffice`/`libreoffice` isn't installed the mint is never blocked —
    it just skips the PDF. Fidelity depends on the deck's fonts being installed where this runs;
    for a pixel-exact match, export the PDF from PowerPoint itself. Each call uses a throwaway
    user profile so concurrent conversions don't collide on LibreOffice's single-instance lock."""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        return None
    with tempfile.TemporaryDirectory() as prof:
        try:
            subprocess.run(
                [soffice, "--headless", f"-env:UserInstallation=file://{prof}",
                 "--convert-to", "pdf", "--outdir", str(pptx.parent), str(pptx)],
                check=True, capture_output=True, timeout=180)
        except (subprocess.SubprocessError, OSError):
            return None
    pdf = pptx.with_suffix(".pdf")
    return pdf if pdf.is_file() else None


def _archive_chain(root: Path, m: project.Manifest, stage: str, release: Path) -> int:
    """Move the spent chain files aside so output/ holds releases + live work only."""
    d = release.parent
    dest = d.parent / "archive" / release.stem
    n = 0
    for p in list(d.glob("*.docx")) + list(d.glob("*.md")) + list(d.glob("*.pptx")):
        parsed = naming.parse(p, m.short_title)
        if parsed and not naming.is_release(parsed[1]):
            dest.mkdir(parents=True, exist_ok=True)
            p.rename(dest / p.name)
            n += 1
    return n


def _current_bindings(root: Path, m: project.Manifest, stage: str) -> dict:
    """Snapshot of the input releases a stage's queued work will bind — the
    provenance record staleness detection compares against."""
    out = {}
    for s in m.stages[stage].get("inputs", []):
        rel = project.latest_release(root, m, s)
        if rel is not None:
            out[s] = rel.name
    return out


def _refresh_stale(root: Path, m: project.Manifest, client, tr_cfg: dict,
                   minted_stage: str, release: Path) -> list[str]:
    """Staleness propagation: a fresh release re-fires idle downstream stages
    that already produced output bound to the older one. Mid-flight stages are
    left alone — their next cycle re-binds naturally."""
    refreshed = []
    for d, spec in m.stages.items():
        if minted_stage not in spec.get("inputs", []) or d not in STAGE_REFRESH:
            continue
        if project.in_flight(root, m, d) or not project.latest_release(root, m, d):
            continue
        already = any(e.get("type") == "refresh" and e.get("stage") == d
                      and e.get("source") == release.name
                      for e in project.list_plans(root))
        if already:
            continue
        queued = queue_chain(client, m.trundlr_project_id, d, STAGE_REFRESH[d],
                             tr_cfg, description=f"Refresh: new {minted_stage} "
                                                 f"release {release.name}.")
        project.record_plan(root, {"type": "refresh", "stage": d,
                                   "source": release.name,
                                   "bindings": _current_bindings(root, m, d),
                                   "cycle": queued["cycle"]})
        refreshed.append(d)
    return refreshed


# How each attended stage opens: (opening verb, task label, blurb). One tool now owns two
# attended stages (rayleigh: `design` opens with `init` — the analytical framework; `experiments`
# opens with `plan` — the executable experiments against the raster-built tooling), so the verb is
# keyed by STAGE, not tool. Both are interactive Cale+Claude sessions; `rayleigh plan` hands off to
# conduct itself once the compute is confirmed.
_OPENING: dict[str, tuple[str, str, str]] = {
    # Each label names WHICH session it is. All three used to read "design session", so a
    # board could carry three of them with nothing to tell them apart — task 904 was one.
    "design":      ("init", "analytical framework",
                    "Interactive preregistration session: research questions, analytical "
                    "approach, and the data infrastructure raster must build"),
    "build":       ("plan", "build design", "Interactive design session for the codebase"),
    "experiments": ("plan", "executable experiments",
                    "Design the executable experiments that use the built tooling to fulfil the "
                    "framework, then hand off to conduct"),
    # (deck opens via `_open_deck` — its opening move is the `razzle interview` configure task, and
    # the per-format authoring is run by hand from the commands the interview prints, so it is not a
    # simple `haarpi <tool> <verb>` keyed here.)
}


def _scope_anchor(scope: str) -> str:
    """The methods review's domain filter: the FAMILIES the scope brief names.

    A brief is written as a markdown document, one `##` heading per family, so its first line
    is the document's title. Taken as the anchor, that filtered DigiPros' methods search on
    "DigiPros — Methods scope for a second literature review". A source about any one family
    belongs, so the anchor lists them all; a section saying what is already covered is not a
    family to search. A brief with no headings keeps its first line of prose.
    """
    families = []
    for line in scope.splitlines():
        mt = re.match(r"#{2,}\s+(.*)", line.strip())
        if not mt:
            continue
        name = re.sub(r"^[A-Z]?\d+[.)]?\s*[—–:-]\s*", "", mt.group(1)).strip()
        if name and not re.search(r"\bcovered\b|not needed|out of scope", name, re.I):
            families.append(name)
    if families:
        return "the methodology of any of: " + "; ".join(families)
    prose = [ln.strip() for ln in scope.splitlines()
             if ln.strip() and not ln.lstrip().startswith(("#", "*", "_"))]
    return prose[0][:300] if prose else ""


def _scope_families(scope: str) -> list[str]:
    """One gather ask per family: its name and what must be defended about it, in the brief's
    own procedural vocabulary. Each becomes guaranteed search slots and its own yield line,
    so a family the literature does not answer is reported rather than crowded out.

    The "Need to defend" bullet is read WHOLE, continuation lines included. A brief is
    hard-wrapped markdown, and reading only the bullet's first line cut every DigiPros family
    mid-phrase ("...the cost debate (theory-driven vs"): M4 lost "block length; validity for
    short sequences" and M6 lost "bias when the within-run variance is itself a bootstrap
    estimate", and the search and the ranking both judged against the stumps (2026-11-16)."""
    out, cur, defend = [], None, None

    def close():
        if cur:
            out.append(f"{cur}: {' '.join(defend)}" if defend else cur)

    for line in scope.splitlines():
        mt = re.match(r"#{2,}\s+(.*)", line.strip())
        if mt:
            close()
            name = re.sub(r"^[A-Z]?\d+[.)]?\s*[—–:-]\s*", "", mt.group(1)).strip()
            skip = not name or re.search(r"\bcovered\b|not needed|out of scope", name, re.I)
            cur, defend = (None if skip else name), None
            continue
        if cur is None:
            continue
        nd = re.match(r"\s*[-*]\s*\*\*Need to defend:\*\*\s*(.*)", line)
        if nd:
            defend = [nd.group(1).strip()] if nd.group(1).strip() else []
            continue
        if defend is not None:
            # A continuation is an indented, non-bullet line; a blank line, a new bullet or
            # anything flush-left ends the bullet.
            if line.strip() and line[:1].isspace() and not re.match(r"\s*[-*+]\s", line):
                defend.append(line.strip())
            else:
                close()
                cur, defend = None, None
    close()
    return out


def _first_sentence(text: str, limit: int = 300) -> str:
    """The brief's first sentence, never a cut mid-word: `brief[:200]` handed DigiPros' methods
    search "ABMs record every action of every agent, yet" as a thing to keep out."""
    t = " ".join((text or "").split())
    m = re.match(r"(.+?[.!?])(\s|$)", t)
    s = m.group(1) if m else t
    return s if len(s) <= limit else s[:limit].rsplit(" ", 1)[0]


def _seed_methods_config(root: Path, m: project.Manifest) -> None:
    """Give the methods review a config, from the design session's scope brief.

    The brief names the methodological families; a review needs those as its anchor, with the
    project's own subject matter EXCLUDED — that inversion is the whole point, and getting it
    backwards is what made a five-round steering effort fail. Seeded once per design cycle and
    never overwritten: the author edits it from here, and re-running must not discard that.

    A new design cycle's scope seeds a NEW config, `{cycle}_{short}_methodsreview.yaml`, beside
    the earlier cycle's, which stays as it was (2026-12-22): before, an existing config was never
    re-seeded, so FirmPathways' re-opened cycle would have gathered against the families its
    September scope named, whatever the new one said.
    """
    from haarpi.designdocs import _stamp_of
    from rabbithole import config as rh
    d = root / rh.REVIEW_KINDS["methods"].dir
    stem = rh.REVIEW_KINDS["methods"].stem
    brief = project.methods_scope_brief(root, m)
    latest = rh.latest_project_file(d) if d.is_dir() else None
    if latest is not None:
        cycle = _stamp_of(brief, project.METHODS_SCOPE) if brief is not None else None
        seeded_for = rh._kind_re(stem).match(latest.name).group(1)
        if not cycle or seeded_for == cycle:
            return          # this cycle's config (or an unstamped project's): the author's now
        name = f"{cycle}_{m.short_title}_{stem}.yaml"
    else:
        if brief is None:
            return
        cycle = _stamp_of(brief, project.METHODS_SCOPE)
        name = f"{cycle}_{m.short_title}_{stem}.yaml" if cycle else f"{stem}.yaml"
    scope = brief.read_text(encoding="utf-8", errors="replace").strip()
    cfg = rh.ProjectConfig(
        project_name=m.name,
        trundlr_project_id=m.trundlr_project_id,
        topic="how to carry out: " + "; ".join(f.split(":")[0] for f in _scope_families(scope)),
        focus=("sources where someone carried out, specified, compared or criticised one of "
               "these procedures, citable as precedent for how it is done; the procedure is "
               "the interest, not what the source's study was about"),
        gather_topics=_scope_families(scope),
        research_prompt=(
            "The METHODS apparatus for this project's preregistration. What is needed is the "
            "procedural methodology literature behind the analytical approach — how to compute "
            "and defend the choices it makes, and what the standing critiques of them are — so "
            "that each can be justified at review.\n\n" + scope),
        domain_anchor=_scope_anchor(scope),
        exclude_topics=(f"{_first_sentence(m.brief)}; substantive applications carrying no "
                        f"methodological contribution"),
        # The frontier of a methods argument is often a working paper not yet published (or
        # in a package): the newest answer to a critique. Preprints in, labelled.
        include_preprints=True,
        target_min=20, target_max=25,
    )
    d.mkdir(parents=True, exist_ok=True)
    rh.save_project_to(cfg, d / name)
    print(f"  seeded {rh.REVIEW_KINDS['methods'].dir}/{name} from the design session's scope "
          f"brief ({brief.name})"
          + (f"; the earlier cycle's {latest.name} stays as it was" if latest is not None else "")
          + " — read it before the gather runs.")


def _open_deck(client, m: project.Manifest, tr_cfg: dict) -> None:
    """Open the deck stage with TWO tasks: the human interview, then the unattended authoring.

    The interview is genuinely interactive — it asks which formats, and per format the venue, date,
    presenters, logos and funders, none of which a tool may invent — so it stays the human's.

    The authoring that follows is not, and it cannot be queued here: the formats are the
    interview's to choose, so at the moment this writes the board they do not exist. So the
    interview is followed by `haarpi next` — the same way every other chain in the pipeline ends
    — and THAT queues one authoring chain per format, by which time the config is on disk.
    """
    interview = client.create_task(
        "razzle deck: configure", m.trundlr_project_id,
        description="Configure this project's deck(s): run `haarpi razzle interview` — a pure-python "
                    "(no-LLM) session that captures the presentation format(s) and, per format, the "
                    "venue, date, presenting authors, affiliation logos, and funders. It writes the "
                    "config; the `haarpi next` behind this one reads it and queues a deck per format.",
        resource_id=_resource_id(tr_cfg, "human"), duration=0.5)
    client.create_task(
        _title("deck", "next", "", 1), m.trundlr_project_id,
        command="haarpi next",
        depends_on_ids=[interview["id"]] if interview else [],
        description="Read the deck config the interview just wrote and queue one authoring chain "
                    "per format.",
        resource_id=_resource_id(tr_cfg, "gpu"), duration=0.1)


def _queue_deck_formats(root: Path, m: project.Manifest, client, tr_cfg: dict) -> list[str]:
    """One authoring chain per configured deck format — author -> illustrate -> comment ->
    `haarpi next`.

    This is the deck's answer to a problem no other stage has: WHICH deliverables exist is itself
    a human choice, made in the interview, so the stage cannot queue its own work when it opens.
    The interview is followed by `haarpi next`, and this runs there — by which time
    `deck_formats` is on disk and each format can have a chain of its own, with its own title,
    its own duration history, and its own pass through the gate.

    Idempotent, and deliberately so: `haarpi next` runs at the end of every chain in the project,
    so this is reached constantly. A format is skipped once its chain has been queued (recorded in
    the plan log) or once a deck for it already exists.
    """
    if not m.trundlr_project_id or "deck" not in (m.stages or {}):
        return []
    if not project.list_plans(root):                       # stage never opened
        return []
    opened = {e.get("stage") for e in project.list_plans(root) if e.get("type") == "opened"}
    if "deck" not in opened:
        return []
    already = {e.get("format") for e in project.list_plans(root) if e.get("type") == "deck_queued"}
    queued: list[str] = []
    for fmt in (m.deck_formats or []):
        if fmt in already:
            continue
        # the chain is NAMED by the venue — that is what the deck is for, and what its folder is
        venue = str(((m.decks or {}).get(fmt) or {}).get("venue") or "").strip()
        if (root / "slides" / (venue or fmt) / "spec.json").is_file():
            continue                                        # already authored
        queue_chain(client, m.trundlr_project_id, "deck", ["author", "illustrate", "comment"],
                    tr_cfg,
                    description=f"Deck configured for {venue or fmt} ({fmt}): author it.",
                    venue=venue or fmt)
        project.record_plan(root, {"type": "deck_queued", "format": fmt, "venue": venue})
        queued.append(venue or fmt)
    return queued


def _session_open(client, m: project.Manifest, stage: str) -> bool:
    """Is a task for this stage still open on the board (not done)? Read so a re-open never
    puts a second session beside one that is still waiting to be run."""
    tool = m.stages[stage].get("tool", "")
    label = _OPENING.get(stage, ("", "design session", ""))[1]
    try:
        tasks = client.tasks_for_project(m.trundlr_project_id)
    except Exception:
        return True                     # can't see the board: don't risk a duplicate
    for t in tasks:
        if t.get("status") == "done" or t.get("project_id", m.trundlr_project_id) != m.trundlr_project_id:
            continue
        title = t.get("title", "")
        parsed = _parse_title(title)
        if title == f"{tool} {label}" or (parsed and parsed[0] == stage):
            return True
    return False


def _superseded(root: Path, m: project.Manifest, stage: str, record: dict) -> dict:
    """The inputs whose release has changed since the stage was opened on them: {stage: new}."""
    was = record.get("bindings") or {}
    now = _current_bindings(root, m, stage)
    return {s: now[s] for s in now if s in was and was[s] != now[s]}


def _advance(root: Path, m: project.Manifest, client, tr_cfg: dict) -> list[str]:
    """After a mint: open any downstream stage that just became unlocked, and re-open one that
    was opened but never released when an input it was opened on has been superseded.

    A stage opened on an old input that never released fell between both rules: this one skipped
    it as already opened, and _refresh_stale only re-fires stages that have a release. FirmPathways
    (2026-12-22): design was opened on the August literature review, its session ended with no
    prereg, and the new claims release (1928) opened nothing, saying nothing."""
    opened = []
    last_open: dict[str, dict] = {}
    for e in project.list_plans(root):
        if e.get("type") == "opened":
            last_open[e.get("stage")] = e
    for stage, spec in m.stages.items():
        if not spec.get("inputs"):
            continue
        if project.latest_release(root, m, stage) or project.in_flight(root, m, stage):
            continue
        moved = {}
        if stage in last_open:
            moved = _superseded(root, m, stage, last_open[stage])
            if not moved or _session_open(client, m, stage):
                continue
        if not project.unlocked(root, m, stage):
            continue
        if stage == "deck" and not _has_assembled_submission(root, m):
            continue        # the deck opens on submission-assembled, not a bare manuscript release
        if not project.stage_applies(root, m, stage):
            continue        # opt-in: a stage this project never asked for queues nothing
        tool = spec["tool"]
        if stage == "deck":
            # The deck stage opens with a single `razzle interview` configure task (like every other
            # stage's one opening move). The interview captures the formats + facts and prints the
            # per-format `razzle deck --format <fmt>` commands; haarpi does not own the format
            # vocabulary and does not queue a task per format — the deck is tracked by its deliverable.
            _open_deck(client, m, tr_cfg)
        elif spec.get("attended"):
            verb, label, blurb = _OPENING.get(stage, ("init", "design session",
                                                      "Interactive design session"))
            # The command goes in the command FIELD, not only into prose the reader has to
            # retype. Nothing claims it regardless — neither the human nor the Claude resource
            # has a runner — so carrying it costs nothing and saves the person opening the
            # task from looking up a verb the task already knows.
            if moved and stage == "design":
                # A re-open is a new cycle: the earlier cycle's docs stay beside the new ones,
                # superseded, never rewritten (2026-12-22).
                verb += " --new-cycle"
                blurb += (f". Re-opened on {', '.join(moved.values())}: a new cycle, written beside "
                          f"the earlier one's datestamped docs, which stay as they were")
            client.create_task(
                f"{tool} {label}", m.trundlr_project_id,
                command=f"haarpi {tool} {verb}",
                description=f"{blurb} — run: haarpi {tool} {verb}",
                resource_ids=[i for i in (_resource_id(tr_cfg, "human"),
                                          _resource_id(tr_cfg, "claude")) if i],
                duration=2.0)
        elif stage == "methodsreview":
            _seed_methods_config(root, m)
            # A methods review opens on its own full first cycle, the way litreview does at
            # `haarpi queue` — there is no earlier output to comment on, so a bare `comment`
            # step would gate a document nobody has written.
            queue_chain(client, m.trundlr_project_id, stage,
                        ["gather", "collect", "build", "report", "comment"], tr_cfg,
                        venue=STAGE_VENUE[stage],
                        description="Methods review opened: the substantive review is released, "
                                    "and the analytical approach needs methodological sources.")
        else:
            # The paper stage opens at the top of its ladder — narrative first,
            # then venue analysis, then the human gate; outline and draft are
            # queued by their own gates as each rung passes.
            queue_chain(client, m.trundlr_project_id, stage,
                        ["onepager", "venue", "comment"] if stage == "paper" else ["comment"],
                        tr_cfg, description="Stage opened: inputs released.")
        project.record_plan(root, {"type": "opened", "stage": stage,
                                   "bindings": _current_bindings(root, m, stage),
                                   **({"reopened_on": moved} if moved else {})})
        opened.append(f"{stage} (re-opened on {', '.join(moved.values())})" if moved else stage)
    return opened


def _ladder_line(root: Path, m: project.Manifest, venue: str, here: str) -> str:
    """Which rungs have a release, and which one this markup is. Progress, in one line.

    `haarpi next` resolved all of this and said none of it: it named neither the file it
    gated nor where that file sat on the ladder. On a project whose manuscript chain reads
    ``_ra_C_DCR_JIR_DCR.docx`` the first is not guessable, and the second is what tells you
    a queued draft is about to fail for want of a rung that was never minted.
    """
    from . import naming as _n
    parts = []
    for rung in _PAPER_LADDER:
        name = _LADDER_NAME.get(rung, rung)
        if rung == "package":
            parts.append(name if rung != here else f"{name} ← HERE")
            continue
        home = m.stage_dir(root, "paper")
        if venue:
            home = home / venue
        d = (home / rung / "output") if rung else (home / "output")
        rel = None
        if d.is_dir():
            rel = _n.find_latest_release(
                d, m.short_title, "docx",
                chain_includes=[x for x in (venue, rung) if x] or None)
        mark = " ← HERE" if rung == here else ""
        parts.append(f"{name} ✓{mark}" if rel else f"{name}{mark}")
    return " · ".join(parts)


def run_next(root: Path, stage: str | None = None, file: Path | None = None,
             dry_run: bool = False, no_queue: bool = False) -> int:
    """Read the finished markup: mint a release, or classify and queue rework.

    ``no_queue`` mints and records the gate but queues nothing. For iterating on a rung —
    regenerate, redline, mint, look at it — without a chain appearing in trundlr each time
    and having to be cancelled. The gate record is still written, so the ladder's own state
    stays truthful; only the scheduler is left alone.
    """
    m = project.load_manifest(root)
    cfg = pipeline_config()
    tr_cfg = cfg.get("trundlr", {})
    # One place decides. Three branches below queue, and they must agree — a mint that
    # skipped the rung queue while rework still fired would be worse than no flag at all.
    queueing = bool(m.trundlr_project_id) and not no_queue
    skipped = " ; queueing skipped (--no-queue)" if m.trundlr_project_id and no_queue else ""

    # The deck's formats are chosen in the interview, so its work cannot be queued when the stage
    # opens. This runs BEFORE the markup search on purpose: the interview leaves no markup behind,
    # and if another stage happened to have a finished file this would otherwise never be reached.
    if queueing:
        try:
            _deck_queued = _queue_deck_formats(
                root, m, trundlr.TrundlrClient(tr_cfg.get("url", "")), tr_cfg)
            if _deck_queued:
                print(f"haarpi next: queued a deck chain for {', '.join(_deck_queued)}")
        except trundlr.TrundlrError as e:
            print(f"  [trundlr] deck queueing skipped: {e}")

    if file is not None:
        found = (stage or "litreview", Path(file))
    else:
        found = find_finished_markup(root, m)
        if found is None:
            print("haarpi next: no finished markup found (no in-flight file ends in a "
                  "reviewer's initials). Nothing to do.")
            return 0
        if stage and found[0] != stage:
            print(f"haarpi next: newest finished markup is in '{found[0]}', not "
                  f"'{stage}' — pass --file to override.")
            return 2
    stage, markup = found
    if markup.suffix == ".json":
        return _claims_gate(root, m, stage, markup, dry_run=dry_run, queueing=queueing,
                            tr_cfg=tr_cfg, skipped=skipped)
    if stage == "litreview":
        print(f"haarpi next: {markup.name} is a redlined literature-review draft, but the "
              f"literature review is gated on its claims page now (2026-11-13): grounded claim by "
              f"claim (`haarpi ground`), judged and released at the claims gate. Nothing planned.")
        return 0

    # Say where we are and what we are reading BEFORE deciding anything, so the header is
    # there whether this mints, queues rework, or refuses. Resolved but unsaid until now:
    # the run named neither the file it gated nor its place on the ladder.
    deliverable = _deliverable_of(markup, m.short_title, stage) if has_rungs(stage) else ""
    # A deck lives in slides/<venue>/, so the markup's parent NAMES the venue — which is what a
    # deck rework has to be told, or it re-authors the wrong deliverable.
    venue = (naming.venue_of(markup, m.short_title) if stage == "paper"
             else markup.parent.name if stage == "deck" else "")
    check = redline.gate_check(markup)
    rung = _DELIVERABLE_LABEL.get(deliverable, deliverable) if has_rungs(stage) else stage
    print(f"haarpi next: {stage}" + (f" · {venue}" if venue else "")
          + (f" · {deliverable or _LADDER_FINAL.get(stage, 'final')} rung"
             if has_rungs(stage) else ""))
    print(f"  reading   {markup.name}")
    print(f"  markup    {len(check['unresolved'])} unresolved comment(s), "
          f"{check['reviewer_changes']} reviewer edit(s)")
    if stage == "paper":
        print(f"  ladder    {_ladder_line(root, m, venue, deliverable)}")
    if stage == "deck":
        check = _route_deck(root, m, markup, venue, check, tr_cfg, queueing, dry_run, skipped)
        if check is None:
            return 0

    # A CLEAN DESIGN MARKUP DOES NOT MINT WHILE ITS METHODS REVIEW IS OUTSTANDING. The
    # preregistration fixes the analytical approach, and approving one whose methodological
    # choices rest on literature nobody has read is the thing this whole arrangement exists to
    # prevent — it is what produced one project's [PROVISIONAL] markers and its hand-written
    # "methods addendum". Refuse, and say what is missing; the design is not re-opened and the
    # markup is not consumed, so the same file mints the moment the review releases.
    # The PREREG only (the rung with no word in its chain): the scope rung is what queues the
    # methods search, so holding it until that search has released waits on itself forever.
    if stage == "design" and not deliverable and not check["unresolved"] \
            and project.methods_review_pending(root, m):
        print(f"haarpi next: the design reads clean, but this project's METHODS review has not "
              f"been released yet.\n"
              f"  The prereg binds methodological choices to sources — minting now would fix "
              f"them against literature nobody has read.\n"
              f"  Run the methods chain first (`haarpi rabbithole gather methods`, then "
              f"collect/build, `haarpi ground methods` and its gate). Nothing is consumed; "
              f"re-run this when it releases.")
        return 0

    ahash = project.annotation_hash(check["unresolved"], check["reviewer_changes"],
                                    markup.name)
    if project.already_planned(root, ahash):
        prior = next((e for e in reversed(project.list_plans(root))
                      if e.get("annotation_hash") == ahash), {})
        fp = project.plan_file_for(root, ahash)
        print(f"  [stop]    this annotation set was already planned (hash {ahash}) — loop "
              f"guard, refusing to plan it twice.")
        if prior:
            print(f"            recorded {prior.get('at','?')} on {prior.get('markup','?')}"
                  + (f", released {prior['release']}" if prior.get("release") else ""))
        if fp:
            try:
                shown = fp.relative_to(root)
            except ValueError:
                shown = fp
            print(f"            blocking: {shown}")
            print(f"            to re-run it:  mv -n {shown} {shown.parent}/old/")
        return 0
    infix = "_".join(p for p in (venue, deliverable or
                                 (m.stages[stage].get("infix") or "")) if p)
    if check["clean"]:
        ext = markup.suffix.lstrip(".").lower()      # docx deliverable, or a deck's pptx
        rel_name = naming.release_name(m.short_title, ext, infix=infix)
        # Beside the markup it was minted from: raconteur gives each deliverable its own
        # folder, so paper/css2026/outline/output/ — not one shared paper/output/.
        dst = _release_dir(root, m, stage, markup) / rel_name
        if dry_run:
            rung = f" ({deliverable} rung)" if deliverable else ""
            for_v = f" for {venue}" if venue else ""
            print(f"[dry-run] clean markup{rung}{for_v} -> would mint {dst.name}")
            if deliverable == "venue":
                print(f"[dry-run] would queue an outline chain per selected venue: "
                      f"{', '.join(_selected_venues(root)) or '(none selected on the slate)'}")
            elif not deliverable and stage == "paper" and venue:
                print(f"[dry-run] would queue packaging for {venue} (package -> submission)")
            return 0
        # A SCOPE RUNG WITHOUT A METHODS BRIEF HAS NOT FINISHED. Every empirical study has
        # methods it must defend at review — a distance measure, an estimator, a validation
        # procedure. A session that settled an analytical approach and named nothing to read
        # for it did not find a shortcut; it stopped early. Refusing here is what keeps that
        # from passing silently into a prereg.
        if stage == "design" and deliverable == "scope" \
                and project.methods_scope_brief(root, m) is None:
            print(f"haarpi next: the framework reads clean, but there is no "
                  f"{project.design_cycle(root, m) or '{cycle}'}_{m.short_title}_{project.METHODS_SCOPE} in "
                  f"{m.stages['design']['dir']}/designdocs/ (this cycle's).\n"
                  f"  Name the methodological families this approach has to defend — the "
                  f"distance measure, the estimator, the validation procedure — and what it "
                  f"needs to be able to answer about each.\n"
                  f"  If the substantive review genuinely covers them all, say THAT in the "
                  f"file. Nothing is consumed; re-run when it is written.")
            return 0

        # A rung may need its release reconciled with what the author actually approved.
        # The skeleton does: its word-plan comments were written against the structure as
        # generated, and the author has since moved subsections. Reconciling at the mint is
        # what keeps a routine structural edit from becoming an error the next rung refuses.
        post = None
        if deliverable in ("skeleton", "outline"):
            try:
                if deliverable == "skeleton":
                    from raconteur.skeleton import reconcile_plan as post
                else:
                    from raconteur.outline import reconcile_plan as post
            except ImportError:               # raconteur not installed in this stack
                post = None
        # ONE artifact per release: the document the author gated, with its word plan on
        # the headings. A markdown sibling was a second copy of an approved contract, and a
        # derived one — it went stale the moment its deriver was fixed, and could not carry
        # a comment at all.
        # The paper ladder is off the markdown sibling entirely now. skeleton and outline
        # went first; the manuscript followed once package stopped reading one — it takes
        # the release .docx through read_release, and the abstract off the same file. What
        # remains on markdown is the litreview stage, whose consumers still read it.
        deck_pdf = None
        if ext == "pptx":
            # A deck is minted by PROMOTION, not redline resolution: its comments are all
            # resolved, a .pptx has no tracked changes to accept, and there is no markdown
            # sibling. Copy the reviewed .pptx to the release name; the author hand-polishes
            # from here (gate model B — the deck is a communication artifact, not a prereg).
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(markup, dst)
            # A PDF twin of the released deck, same content (for circulation/archival). Best-effort:
            # a missing converter never blocks the mint.
            deck_pdf = _render_pptx_pdf(dst)
        else:
            result = redline.mint_release(
                markup, dst, post=post,
                md_sibling=stage != "paper")

        if deliverable:
            # A ladder rung, not the stage: mint this deliverable's release and
            # queue the next rung. The working chain stays put (no archive) and
            # downstream STAGES neither advance nor refresh — only the bare
            # manuscript's gate speaks for the paper stage.
            project.record_plan(root, {
                "type": "gate", "stage": stage, "deliverable": deliverable,
                "venue": venue, "annotation_hash": ahash, "markup": markup.name,
                "release": dst.name})
            queued_note = skipped
            if queueing:
                try:
                    client = trundlr.TrundlrClient(tr_cfg.get("url", ""))
                    queued_note = _queue_next_rung(
                        root, m, client, tr_cfg, deliverable, venue, dst, stage)
                except trundlr.TrundlrError as e:
                    queued_note = f"; [trundlr] queueing failed ({e}) — queue the next rung manually"
            for_v = f" ({venue})" if venue else ""
            msg = (f"{stage}: {deliverable}{for_v} gate PASSED — "
                   f"released {dst.name}{queued_note}")
            print(f"haarpi next: {msg}")
            return 0

        archived = _archive_chain(root, m, stage, dst)
        project.record_plan(root, {
            "type": "gate", "stage": stage, "annotation_hash": ahash,
            "markup": markup.name, "release": dst.name, "archived": archived})
        opened, refreshed, packaged = [], [], ""
        if queueing:
            try:
                client = trundlr.TrundlrClient(tr_cfg.get("url", ""))
                opened = _advance(root, m, client, tr_cfg)
                refreshed = _refresh_stale(root, m, client, tr_cfg, stage, dst)
                if stage == "paper" and venue:      # the approved manuscript -> package it
                    packaged = _queue_packaging(root, m, client, tr_cfg, venue, dst)
            except trundlr.TrundlrError as e:
                print(f"  [trundlr] advance skipped: {e}")
        msg = (f"{stage}: gate PASSED — released {dst.name}"
               + (f" (+PDF {deck_pdf.name})" if deck_pdf else
                  "; PDF skipped (LibreOffice not found)" if ext == "pptx" else "")
               + (f"; opened {', '.join(opened)}" if opened else "")
               + (f"; refresh queued for {', '.join(refreshed)}" if refreshed else "")
               + packaged + skipped)
        print(f"haarpi next: {msg}")
        return 0

    # unresolved asks -> plan + queue rework
    dtiers = PAPER_DELIVERABLE_TIERS.get(deliverable) if deliverable else None
    if stage == "design" and not deliverable:
        dtiers = PREREG_TIERS
    built = None
    disputes: list[dict] = []
    if stage in LITERATURE_STAGES:
        # The general solution: decompose the comments into a per-comment task list, derive the
        # chain the tasks require, and steer each verb with what its tasks need. Open-loop — the
        # human is the verification loop. See DESIGN_next_orchestration.md.
        tasks = decompose(check["unresolved"], cfg)
        # A correction whose wrong term the reviewer never stated: look it up in the draft
        # before the chain is built, so it becomes a real substitution rather than a no-op.
        for t in tasks:
            if t["need"] == "correct" and t.get("right") and not t.get("wrong"):
                t["wrong"] = _recover_wrong_term(markup, t["right"],
                                                 " ".join(t["comments"]), cfg)
                if not t["wrong"]:
                    t["need"] = "edit"      # unidentifiable: the reviser answers it in place
        # AUTOMATIC RE-RUN OF A DECLINED SECTION. A synthetic `section` task, so the chain it
        # implies (gather -> collect -> audit -> build -> revise) is derived by the same rule as
        # any other section ask, and the decline's own brief becomes the gather query.
        carried = carried_declines(root)
        for c in carried:
            tasks.append({"comments": [c.get("ask") or c["heading"]],
                          "need": "section", "query": c["missing"]})
        built = chain_from_tasks(tasks)
        built["carried"] = carried
        # PLAN THE SECTIONS FIRST, so the gather searches what will be written rather than how
        # it was asked for. Replaces each section ask in `gather_topics` with its heading and
        # claim; the ask itself is kept for any that could not be planned.
        built["sections"] = _plan_sections(str(root), markup, cfg, built["section_focus"])
        # Carried sections keep the heading and claim they were planned with. Re-planning them
        # would invent a different compression of the same ask, and the whole point is that the
        # section the reviewer was promised is the section that gets written.
        if carried:
            have = {s.get("heading") for s in (built["sections"] or [])}
            built["sections"] = (built["sections"] or []) + [
                {"heading": c["heading"], "claim": c.get("claim", ""), "ask": c.get("ask", "")}
                for c in carried if c["heading"] not in have]
        if built["sections"]:
            planned = {s["ask"] for s in built["sections"]}
            steer = ([f"{s['heading']}. {s['claim']}" for s in built["sections"]]
                     + [t for t in built["gather_topics"] if t not in planned])
            # BOTH channels, or neither. `_write_litreview_steering` passes gather_topics and
            # section_focus separately and the config writer unions them — so replacing only
            # the first left the raw comment prose in as well, and cycle 7 searched eight
            # topics where three of them were the very wording the planning exists to replace.
            built["gather_topics"] = steer
            built["section_focus"] = [s for s in steer]
        tier, steps = built["tier"], built["steps"]
        plan = {"tier": tier, "steps": steps, "tasks": tasks,
                "gather_topics": built["gather_topics"],
                "sections": built["sections"],
                "assessment": _tasks_assessment(tasks)}
    else:
        # raconteur's review guide rides as a comment on the title. It blocks the release
        # until resolved (that is the acknowledgement) but it is not an ask: its text names
        # every kind of rework, and read as one it would steer the classifier anywhere.
        asks = {**check, "unresolved": [c for c in check["unresolved"]
                                       if not comment_kinds.is_guide(c["text"])]}
        if stage == "paper" and not deliverable:
            disputes = _paper_disputes(root, m, markup, asks, cfg)
            disputed = {d["id"] for d in disputes}
            asks["unresolved"] = [c for c in asks["unresolved"] if c["id"] not in disputed]
        if not asks["unresolved"] and not disputes:
            print("haarpi next: the only open comment is raconteur's review guide — resolve it "
                  "(that is the acknowledgement) and run `haarpi next` again to release.")
            return 0
        if asks["unresolved"]:
            plan = classify(stage, asks, cfg, tiers=dtiers, deliverable=deliverable)
        else:
            plan = {"tier": "cosmetic",
                    "assessment": f"{len(disputes)} disputed claim(s), nothing else"}
        tier = plan["tier"]
        steps = list((dtiers or STAGE_TIERS[stage])[tier])
        # A dispute at the source no longer sends the litreview back through a re-read: that
        # route was the fact base's (retired 2026-11-13). The revise answers it, and the plan
        # names the disputed claim for the litreview's next gate (`_apply_disputes`).
    what = f"{stage} [{deliverable}]" if deliverable else stage
    if venue:
        what += f" ({venue})"
    summary = [f"{what}: {len(check['unresolved'])} unresolved ask(s) -> tier {tier}",
               f"  assessment: {plan.get('assessment', '')}",
               f"  chain: {' -> '.join(with_ledger(steps))} -> next"]
    if plan.get("escalate"):
        summary.append(f"  NOTE: classifier wanted '{plan['escalate']}' — beyond this "
                       "stage's chains; queued the heaviest available instead. Review!")
    # WHAT IT DECIDED, before the dry-run return. These three lines are the whole point of a
    # dry run — the topics it will search, the sections it will write, the term it will
    # substitute — and they were being appended AFTER it, so `--dry-run` printed the tier and
    # the chain and stopped, exactly where an author most needs to look before committing a
    # multi-day cycle. Everything below the return reports side EFFECTS (which config was
    # written, how many substitutions landed) and rightly stays there.
    for c in ((built or {}).get("corrections") or []):
        summary.append(f"  correction: {c['wrong']!r} -> {c['right']!r}")
    if plan.get("gather_topics"):
        summary.append(f"  gather topics: {', '.join(plan['gather_topics'])}")
    for s in (plan.get("sections") or []):
        summary.append(f"  section to draft: {s['heading']} — {s['claim']}")
    for d in disputes:
        summary.append(f"  dispute → {d['where']}: {d['comment'][:60]!r} on [@{d['citekey']}] — "
                       f"fact {d['fact_id']} (p.{d.get('page') or '?'})"
                       + (f"; {d['note']}" if d.get("note") else ""))
    if built and built.get("carried"):
        summary.append(f"  carried forward: {len(built['carried'])} section(s) a previous "
                       f"revise could not draft — searched for and re-drafted without the "
                       f"reviewer restating them: "
                       + ", ".join(repr(c["heading"]) for c in built["carried"]))
    if dry_run:
        print("\n".join(["[dry-run]"] + summary))
        return 0
    # INSTRUCT: write the numbered litrev config that steers the gather/report at the tasks'
    # queries. This is a file side-effect, so it happens only past the dry-run return, and for
    # both the queued and the manual paths (a manual gather deserves steering too).
    steer_config = _write_litreview_steering(str(root), built) if built else None
    if steer_config:
        summary.append(f"  steering config: {steer_config}")
    # Past the dry-run return, so inspecting a plan never burns the carried entries.
    if built and built.get("carried"):
        consume_declines(root)
    # CORRECT: a factual correction is applied to the project's own statements of itself before
    # anything else in the chain reads them. Deterministic, so it happens here rather than
    # becoming a task nobody can verify ran.
    corrections = (built or {}).get("corrections") or []
    corr_counts = _apply_corrections(root, m, str(root), corrections) if corrections else {}
    if corrections:
        # Say WHERE it looked and what happens next. `_apply_corrections` only touches the
        # project's statements about itself — the brief and the litrev config — while the
        # document is corrected later, by `revise`, as a tracked change. A bare
        # "NOTHING MATCHED" therefore read as failure in the ordinary case where the config
        # was already right and every remaining occurrence was in the .docx.
        where = ", ".join(f"{k} ×{v}" for k, v in corr_counts.items())
        in_doc = sum(_narrative_occurrences(markup, c.get("wrong", "")) for c in corrections)
        summary.append(
            f"  correction landed: brief and config — "
            f"{where or 'already correct, nothing to change'}"
            + (f"; {in_doc} occurrence(s) in the document, corrected by `revise`" if in_doc
               else "; NOT FOUND in the document either — check the term is the one the "
                    "project actually uses"))
    if disputes:
        summary += _apply_disputes(root, m, markup, disputes)
    confirm = tier in (cfg.get("planner", {}).get("confirm_tiers") or [])
    if confirm:
        summary.append("  confirm_tiers: an 'approve plan' task gates this chain")
    entry = {"type": "plan", "stage": stage, "deliverable": deliverable, "venue": venue,
             "annotation_hash": ahash,
             "markup": markup.name, "tier": tier, "steps": steps,
             "assessment": plan.get("assessment", ""),
             "sections": plan.get("sections") or [],
             "steer_config": steer_config,
             "corrections": corrections, "correction_counts": corr_counts,
             "disputes": [{"comment": d["comment"], "citekey": d["citekey"],
                           "where": d["where"]} for d in disputes],
             "bindings": _current_bindings(root, m, stage)}
    if not queueing:
        project.record_plan(root, entry)
        why = ("--no-queue" if m.trundlr_project_id else "no project id")
        print("\n".join(summary + [f"  [trundlr] {why} — run the chain manually:"]
                        + [f"    {_step_of(stage, s).command or '(you) ' + s}" for s in steps]))
        return 0
    try:
        client = trundlr.TrundlrClient(tr_cfg.get("url", ""))
        desc = plan.get("assessment", "")
        if plan.get("gather_topics"):
            desc += " | gather topics: " + ", ".join(plan["gather_topics"])
        queued = queue_chain(client, m.trundlr_project_id, stage, steps, tr_cfg,
                             description=desc, approval=confirm, venue=venue)
        entry["cycle"] = queued["cycle"]
        entry["tasks"] = [t["title"] for t in queued["tasks"]]
        project.record_plan(root, entry)
        summary.append(f"  queued as cycle {queued['cycle']} "
                       f"({len(queued['tasks'])} tasks, ends in `haarpi next`)")
    except trundlr.TrundlrError as e:
        project.record_plan(root, entry)
        summary.append(f"  [trundlr] queueing failed ({e}) — run the chain manually:")
        summary += [f"    {_step_of(stage, s).command or '(you) ' + s}" for s in steps]
    print("\n".join(summary))
    return 0


def run_queue(root: Path) -> int:
    """Register the trundlr project (if the manifest lacks an id) and queue the
    lit-review opening chain if the stage has no tasks yet — for projects
    initialised with --no-trundlr, or after standing trundlr up later."""
    m = project.load_manifest(root)
    cfg = pipeline_config()
    tr_cfg = cfg.get("trundlr", {})
    if not tr_cfg.get("url"):
        print("haarpi queue: no [trundlr] url configured.")
        return 2
    try:
        client = trundlr.TrundlrClient(tr_cfg["url"])
        if not m.trundlr_project_id:
            pid, created = trundlr.resolve_project_id(
                tr_cfg["url"], m.name, folder=str(root.resolve()),
                description="HAARPi research pipeline",
                priority=m.trundlr_priority)
            m.trundlr_project_id = pid
            project.save_manifest(m, root)
            print(f"  trundlr project '{m.name}' (id {pid}"
                  + (f", created at priority {m.trundlr_priority})" if created else ")"))
        titles = [t.get("title", "") for t in
                  client.tasks_for_project(m.trundlr_project_id)]
        if any((p := _parse_title(t)) and p[0] == "litreview" for t in titles):
            print(f"haarpi queue: litreview already has tasks "
                  f"({len(titles)} total) — nothing to queue.")
            return 0
        queued = queue_chain(client, m.trundlr_project_id, "litreview",
                             opening_chain(root), tr_cfg,
                             description=m.brief[:300])
        print(f"haarpi queue: litreview cycle {queued['cycle']} queued "
              f"({len(queued['tasks'])} tasks, ends in `haarpi next`).")
        return 0
    except trundlr.TrundlrError as e:
        print(f"haarpi queue: trundlr unreachable — {e}")
        return 1


# ── init + status ────────────────────────────────────────────────────────────

def _ask(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    got = input(f"  {label}{suffix}: ").strip()
    return got or default


def _ask_multiline(label: str, default: str = "") -> str:
    """Read a long-form, possibly multi-paragraph value (the research brief).

    A single `input()` returns at the first newline, so pasting a multi-paragraph
    brief would answer *this* prompt with line one and let every remaining line fall
    through into the following questions (initials, priority) — the paste corruption
    that split one brief across `brief` and `initials`. Here we consume every pasted
    line until an explicit terminator — a line containing only `.`, or EOF/Ctrl-D —
    so the whole paste lands in a single field. Interior blank lines (paragraph
    breaks) are preserved; they do not end the read."""
    hint = "paste it, then a line with just '.' (or Ctrl-D) to finish"
    tail = f" [{default}]" if default else ""
    print(f"  {label} — {hint}{tail}:")
    lines: list[str] = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip() == ".":
            break
        lines.append(line)
    return "\n".join(lines).strip() or default


def _ask_priority(default: int = trundlr.PRIORITY_DEFAULT) -> int:
    """The project's standing in the queue, asked once. A new project used to be born
    at priority 1 — top band, ahead of everything already running — which is a claim
    the tool has no business making on the user's behalf."""
    got = _ask(f"trundlr priority ({trundlr.PRIORITY_MIN} urgent .. "
               f"{trundlr.PRIORITY_MAX} background)", str(default))
    return trundlr.clamp_priority(got)


def run_init(root: Path, name: str | None = None, short_title: str | None = None,
             brief: str | None = None, initials: str | None = None,
             priority: int | None = None, no_trundlr: bool = False,
             questions: list[str] | None = None) -> int:
    """One interview -> haarpi.yaml + the stage skeleton + the trundlr project +
    the lit-review opening chain. Identity is answered once, here; the stage
    tools' own inits go straight to their substance."""
    if (root / project.MANIFEST).exists():
        # Repair mode: fill anything the original init (or an older haarpi)
        # didn't materialise, and touch nothing that exists.
        m = project.load_manifest(root)
        project.scaffold(root, m)
        seeded = project.seed_tool_configs(root, m)
        if seeded:
            print(f"haarpi init: {project.MANIFEST} already exists — seeded "
                  "missing stage config(s): " + ", ".join(seeded))
            return 0
        print(f"haarpi init: {project.MANIFEST} already exists here; "
              "nothing missing to seed.")
        return 2
    default_name = re.sub(r"^\d{6}_", "", root.name)
    cfg = pipeline_config()
    tr_cfg = cfg.get("trundlr", {})
    asks_trundlr = not no_trundlr and bool(tr_cfg.get("url"))
    m = project.Manifest(
        name=name or _ask("project name", default_name),
        # Suggest the project name's OWN case (camelCase), not a lowercased slug: the tools
        # name every file with the project name, and naming.parse matches the short_title
        # case-sensitively — so a lowercased short_title makes `haarpi next` blind to its own
        # markup and the ladder stalls silently (the postIneq case, 2026-08).
        short_title=short_title or _ask("short title (filename stem — match the name's case)",
                                        name or default_name),
        brief=brief if brief is not None else _ask_multiline("research brief (long-form)"),
        initials=initials or _ask("your initials (revision chain)", "DCR"),
        trundlr_priority=(trundlr.clamp_priority(priority) if priority is not None
                          else _ask_priority() if asks_trundlr
                          else trundlr.PRIORITY_DEFAULT),
    )
    if questions is None and brief is None:
        # The review's research questions — what the work answers, not search terms. Asked only
        # in the interview (a scripted init that passes --brief is not at a keyboard). Optional:
        # the opening cycle drafts them from the brief, and the person settles them either way.
        questions = _ask_multiline("research questions, one per line (blank: draft them from "
                                   "the brief)").splitlines()
    questions = [q.strip() for q in questions or [] if q.strip()]
    lines = []
    client = None
    pid = None
    # REGISTERING the trundlr project is safe here: it creates no runnable work. Only the
    # queueing below has to wait for the project to exist on disk.
    if asks_trundlr:
        try:
            client = trundlr.TrundlrClient(tr_cfg["url"])
            pid, created = trundlr.resolve_project_id(
                tr_cfg["url"], m.name, folder=str(root.resolve()),
                description="HAARPi research pipeline",
                priority=m.trundlr_priority)
            m.trundlr_project_id = pid
            lines.append(f"trundlr project '{m.name}' (id {pid}"
                         + (f", created at priority {m.trundlr_priority})" if created
                            else ")"))
        except trundlr.TrundlrError as e:
            client = None
            lines.append(f"[trundlr] skipped ({e}) — register + queue later with "
                         "`haarpi queue`")
    else:
        lines.append("[trundlr] not configured/disabled — queue later with `haarpi queue`")

    # The project must EXIST before any runnable task naming it is published. `queue_chain` used
    # to run above these three lines, so a `rabbithole gather` was claimable while init was still
    # scaffolding: an idle runner took it and died on "No litrev.yaml found in litReview. Run
    # `rabbitHole init` first" one second after init queued it (humanTraject, 2026-08-31). The
    # task then sat in_progress — the runner could not record a failure that finished before its
    # own scheduled start — and every other task on that runner's resource stopped with it.
    project.save_manifest(m, root)
    project.scaffold(root, m)
    seeded = project.seed_tool_configs(root, m, questions)
    if seeded:
        lines.append("seeded stage config(s): " + ", ".join(seeded))

    if client is not None and pid is not None:
        try:
            queued = queue_chain(client, pid, "litreview",
                                 opening_chain(root), tr_cfg,
                                 description=m.brief[:300])
            lines.append(f"queued litreview cycle {queued['cycle']} "
                         f"({len(queued['tasks'])} tasks, ends in `haarpi next`)")
        except trundlr.TrundlrError as e:
            lines.append(f"[trundlr] registered but queued nothing ({e}) — queue with "
                         "`haarpi queue`")
    project.record_plan(root, {"type": "opened", "stage": "litreview"})
    print(f"haarpi init: {m.name} ({m.short_title}) — stages: "
          + ", ".join(m.stages) + "\n  " + "\n  ".join(lines))
    print("  Your to-do list is the trundlr queue; after each markup, mark the "
          "task done — the pipeline plans itself from there.")
    return 0


def _paper_pick(root: Path, m: project.Manifest, includes: list[str],
                want_release: bool) -> Path | None:
    """Newest paper-stage doc matching a rung, across output/ and the stage root.

    `includes` are the chain tokens the rung must carry (a venue slug, a deliverable word,
    or both); any OTHER deliverable word disqualifies it — so the bare per-venue manuscript
    (chain == [venue]) is told apart from that venue's outline (chain == [venue, outline])."""
    includes = [i.lower() for i in includes]
    exclude = {w for w in _PAPER_DELIVERABLE_WORDS if w not in includes}
    best: Path | None = None
    # Every live folder, not just paper/ and paper/output/: raconteur writes each deliverable
    # into its own (paper/onepager/, paper/<venue>/outline/ …), and this two-folder scan made
    # `haarpi status` and status.json report a one-pager with drafts on disk as not started
    # (DigiPros, 2026-10-27). The gate's _markup_dirs was fixed the same way earlier.
    for d in _markup_dirs(root, m, "paper"):
        for p in d.glob("*.docx"):
            parsed = naming.parse(p, m.short_title)
            if not parsed:
                continue
            chain = [c.lower() for c in parsed[1]]
            if any(i not in chain for i in includes) or any(w in chain for w in exclude):
                continue
            if naming.is_release(parsed[1]) != want_release:
                continue
            if best is None or p.stat().st_mtime > best.stat().st_mtime:
                best = p
    return best


def _submission_assembled(state: str) -> bool:
    """A submission-state string (:func:`_submission_state`) that means the submission is at least
    assembled — 'assembled …' (built, maybe uncompiled) or 'packaged …' (compiled PDF/docx)."""
    return state.startswith(("assembled", "packaged"))


def _has_assembled_submission(root: Path, m: project.Manifest) -> bool:
    """True once at least one selected venue's submission is assembled — the 'paper is finished and
    going out' milestone that opens the deck stage. A deck is built from the one-pager + manuscript +
    figures, but it should not open the moment a manuscript mints: it opens when the paper is actually
    done and committed to a venue, so the deck's venue is known and its narrative/results are final."""
    return any(_submission_assembled(_submission_state(root, m, v)) for v in _selected_venues(root))


def _paper_rung_state(root: Path, m: project.Manifest, includes: list[str]) -> str:
    """A ladder rung's state: a release wins over a spent working markup, which wins
    over nothing (the deliverable chain stays on disk after its gate, so 'released'
    must not read as 'in flight' just because the markup is still there)."""
    rel = _paper_pick(root, m, includes, want_release=True)
    if rel:
        return f"released   {rel.name}"
    fl = _paper_pick(root, m, includes, want_release=False)
    if fl:
        chain = (naming.parse(fl, m.short_title) or ("", ["ra"], ""))[1]
        turn = "awaiting your review" if chain[-1].lower() == "ra" else "awaiting the tool"
        return f"in flight  {fl.name}  ({turn})"
    return "pending"


def _submission_state(root: Path, m: project.Manifest, venue: str) -> str:
    """The packaging rung: a compiled PDF, an assembled-but-uncompiled project, or
    nothing yet — annotated with whether the venue's template is in its slot."""
    paper_root = m.stage_dir(root, "paper")
    subdir = paper_root / "submission" / venue
    tdir = paper_root / "templates" / venue
    has_template = tdir.is_dir() and any(
        p.is_file() and p.name.lower() != "readme.md" for p in tdir.rglob("*"))
    tnote = "template ready" if has_template else "no template"
    if subdir.is_dir():
        pdf = next(iter(sorted(subdir.glob("*.pdf"))), None)
        if pdf:
            return f"packaged   {pdf.name}"
        docx = next(iter(sorted(subdir.glob("*_submission.docx"))), None)
        if docx:
            return f"packaged   {docx.name}"
        if any(subdir.iterdir()):
            return f"assembled  (no PDF; {tnote})"
    return f"pending    ({tnote})"


def _print_paper_status(root: Path, m: project.Manifest) -> None:
    """The paper stage is a ladder, not one deliverable — expand it. Shared rungs
    (onepager, venue) sit under `paper`; the ladder forks per selected venue below
    (outline → draft → submission), which is where it multiplexes."""
    stale = project.stale_inputs(root, m, "paper")
    print("  paper" + (f"        STALE inputs: {', '.join(stale)}" if stale else ""))
    for deliv in ("onepager", "venue"):
        print(f"    {deliv:<12} {_paper_rung_state(root, m, [deliv])}")
    for v in _selected_venues(root):
        print(f"    {v}")
        print(f"      {'outline':<12} {_paper_rung_state(root, m, [v, 'outline'])}")
        print(f"      {'draft':<12} {_paper_rung_state(root, m, [v])}")
        print(f"      {'submission':<12} {_submission_state(root, m, v)}")


def run_status(root: Path) -> int:
    m = project.load_manifest(root)
    opened = {e.get("stage") for e in project.list_plans(root) if e.get("type") == "opened"}
    print(f"{m.name} ({m.short_title}) — trundlr project {m.trundlr_project_id or '—'}")
    for stage, spec in m.stages.items():
        if stage == "paper":
            _print_paper_status(root, m)
            continue
        rel = project.latest_release(root, m, stage)
        flight = project.in_flight(root, m, stage)
        stale = project.stale_inputs(root, m, stage)
        if rel and not flight:
            state = f"released   {rel.name}"
        elif flight:
            # who the document waits on: a tool draft (`_ra`) waits on the reviewer, a reviewer's
            # markup waits on the tool (`haarpi next`)
            last = (naming.parse(flight, m.short_title) or ("", ["ra"], ""))[1][-1].lower()
            turn = "awaiting your review" if last == "ra" else "awaiting the tool"
            state = f"in flight  {flight.name}  ({turn})"
            if rel:
                state += f"  [last release {rel.name}]"
        elif stage in opened:
            state = "open       (no documents yet)"
        elif project.unlocked(root, m, stage):
            state = "unlocked   (not opened)"
        else:
            missing = [s for s in spec.get("inputs", [])
                       if project.latest_release(root, m, s) is None]
            state = f"waiting    (needs release from: {', '.join(missing)})"
        line = f"  {stage:<12} {state}"
        if stale:
            line += f"  STALE inputs: {', '.join(stale)}"
        print(line)
    return 0

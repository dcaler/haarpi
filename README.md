<p align="center">
  <img src="figures/haarpi_logo_transparent.png" alt="HAARPi — a harpy perched on books" width="200">
</p>
<h1 align="center">HAARPi</h1>

**Human Authored Agentic Research Pipeline** — a monorepo bundling the `ra*`
research tools, which carry a research idea from literature review through
preregistration, model building, experiments, and manuscript to a
venue-specific presentation deck — with a human reviewing at every gate.
Scheduling runs on [trundlr](https://github.com/dcaler/trundlr).

The name is the claim: the research is **human authored**. The agents gather,
draft, build and redraft, but every stage ends at a document a person reads and
marks up, and no stage advances until they do. The pipeline's job is to make
that markup cheap to act on — not to remove the person from the loop.

**Offline-first is a defining goal, not a feature.** The pipeline's working
loops — gathering, synthesis, building, experiments, drafting, revision, and
deck authoring — run on local models via Ollama, on your own hardware; a
research project never needs to leave the machine. Cloud models appear only as
explicitly-optional, human-invoked deviations (an A/B coordinator swap in
rabbitHole; the interactive design sessions in ramus, raster and rayleigh; razzle's
`deck --claude`), never as shared plumbing and never on an automated path.

## HAARPi, trundlr and raDash

HAARPi is the front door, but it is one of three projects built to work
together. Each is its own repository because each runs somewhere different, and
none of them imports another's code. They meet through a task queue and through
files on disk.

| | What it is | Where it runs | How it meets HAARPi |
|---|---|---|---|
| **HAARPi** (this repo) | the `ra*` research tools and the planner that chains them | the GPU machine, as commands trundlr's runners call | — |
| **[trundlr](https://github.com/dcaler/trundlr)** | task and resource scheduler: a board of tasks, and lanes for human, CPU, GPU and Claude time | a small server of its own; its runners live on the GPU machine | `haarpi next` queues every chain on it, and its runners execute HAARPi's commands. **Required** for anything to run unattended |
| **[raDash](https://github.com/dcaler/radash)** | a read-only observatory of your research portfolio: where your reading, your writing and the literature stand relative to one another | a Docker container on any machine that can see your project folders | reads each project's `haarpi.yaml`, `.haarpi/corpus_ledger.json` and `.haarpi/status.json`, and trundlr's board, and never writes to any of them. **Optional** |

The loop they make: raDash shows you where your work sits against your reading
and the field, and hands you a read-in brief or a corpus fill list. You carry
that into HAARPi by hand, as a project brief or as sources for the literature
review. That copy is deliberate, so nothing gets set in motion by a score nobody
has checked. HAARPi plans the work and queues it on trundlr, and trundlr's
runners do it. You review what comes back, and raDash reads the result on its
next refresh.

Because raDash reads `haarpi.yaml` and the corpus ledger, **those two formats
have a reader outside this repo.** raDash tolerates drift, and a field it cannot
find turns up on its dashboard as a finding, not a crash. Even so, rename or
remove a field and a dashboard somewhere goes quiet about it.

## The pipeline

| Stage | Tool | Works in | Produces |
|---|---|---|---|
| literature review | [rabbitHole](packages/rabbithole) | `litReview/` | an organized collection of facts + contribution map |
| experiment design | [ramus](packages/ramus) | `design/` | the preregistered experiment design |
| model building | [raster](packages/raster) | `code/` | a built, tested code repo |
| experiments | [rayleigh](packages/rayleigh) | `results/` | preregistered findings + write-up |
| paper | [raconteur](packages/raconteur) | `paper/` | the manuscript, revision by revision |
| deck | [razzle](packages/razzle) | `slides/<venue>/` | venue-specific presentation decks |

The experiment **design** (preregistration) is committed *before* any code is
built — you fix the experiments, then build to satisfy them, never the reverse.
Those are two different jobs, so they are two agents, one either side of raster's
build. **ramus** decides what would count as an answer; **rayleigh** finds out.
The names carry it: Petrus Ramus's project was *method*, laying a subject out
systematically before reasoning from it, in diagrams that branch — which is what
the framework schematic is. Lord Rayleigh's was measuring nitrogen two ways,
finding a 0.5% discrepancy, and refusing to write it off.

## How a stage works

Every stage runs the same loop, and the figure below is that loop drawn out for
all six. Amber is the human's step, indigo is the agent working alone, purple is
HAARPi acting as conductor.

![Inside each agent — the process every stage runs, and who acts at each step](figures/agentDrilldown.png)

*(Wide diagram — open [the SVG](figures/agentDrilldown.svg) to read it at size. Amber is the
human's step, indigo the agent working alone, purple HAARPi as conductor, green a clean gate.
Solid = the work moves on; dashed grey = the step produces that artifact; dashed purple = the
revision cycle.)*

The cycle is always the same four beats:

1. **The agent produces a deliverable** — a `.docx` with comment threads intact.
2. **A human reads and marks it up.** Accepting a change and resolving a thread
   are human-only actions. No tool does either, ever.
3. **`haarpi next` reads the markup** — it decomposes the *unresolved* comments,
   builds the chain those comments require, and queues it on trundlr.
4. **Either the release is minted** (all comments resolved) **or the rework
   runs** and lands back at step 2.

There is no completion tracking across cycles and no escalation. The human is
the verification loop, deliberately: each `next` is a fresh reading of the
current markup.

Every queued step names the resource it occupies — the GPU, the CPU, you, or the
Claude agent — and there is no default, so a step cannot be added without saying
where it runs. What decides whether a runner picks a task up is that resource,
not whether the task carries a command: no runner polls the human or the Claude
resource. So an **attended** step — the interactive design, build and review
sessions, which launch a Claude session in the project root — books you *and*
Claude, and still carries its command, because the person opening it should not
have to retype a verb the task already knows. `collect` is attended too, but it is
no session: you file the PDFs and run the verb yourself, so it books you alone.

A session's document has already been read: you built it with Claude. So when an
interview session exits (ramus `init` and `design`, raster `plan`, rayleigh `plan`
and `review`), HAARPi itself asks in the terminal whether to sign off the `_ra`
document it produced, showing its path and outline. Only `yes` or `no` count. A
`yes` is recorded in `.haarpi/signoffs.json`, keyed on the file's content, and
`haarpi next` then treats that file as finished markup and mints it; a re-render
under the same name is not signed off. `no`, or no terminal at all, sends the
document to review as usual. Claude never answers this question.

### Rework is scaled to the ask, not to the heaviest ask in the set

This is the load-bearing design decision, and it was learned the hard way.

`haarpi next` decomposes the markup **one comment at a time** into what each one
asks for — `edit`, `sources`, `section`, `ingest`, `cite`, `correct`,
`redirect` — and then *builds* the chain from that task set rather than looking
one up from a template. Corpus-level work (`gather → collect → audit → build`)
is unioned once; per-comment work is applied one comment at a time, in a single
pass, with each response matched to its own ask:

| the comment asks for | it is answered by |
|---|---|
| a prose change (`edit`) | a tracked, sentence-level rewrite of the paragraph it sits on |
| a new section (`section`) | a section planned before the gather, then drafted and spliced in at the comment that asked for it |
| papers already in Zotero (`cite`) | those citekeys worked into the anchored paragraph |
| references not yet in Zotero (`ingest`) | fetched, then finalised by the human at a `collect` |
| a wrong fact (`correct`) | a deterministic substitution across the brief, the config **and** the document |
| a section the corpus cannot carry | nothing drafted, and a reply naming what was missing |
| something prose cannot satisfy | no edit, and a reply naming the real reason |
| a change of direction (`redirect`) | the brief is rewritten and the whole document re-planned |

Only a `redirect` re-plans the whole document. It rewrites the brief, which
invalidates the premise of every other comment in the set, so cascading there is
correct rather than lazy. Everything else is answered in place.

**One comment is one ask.** Three "add a section on X" notes left on the same
heading are three requests, not one — grouping them by where they were written
fused them into a single ask, drafted one section for it, credited that section
to all three in identical replies, and left a second section belonging to
nobody.

**The phrasings are published.** Which rework a comment gets depends on which
kind it is sorted into, so the kinds and the phrasings that trigger them are one
table per deliverable (`haarpi/comment_kinds.py`). The classifier's prompt is
generated from it, and so is the **release guide** a deliverable opens with —
what releasing means, the agent's own checklist, and "write something like … and
this happens", with the cost. raconteur drafts each section from the claims chosen
for it out of the literature review's **claims release** (stage 1 below), writing a
trace from every cited sentence to its page. A reviewer who disputes a claim in the
paper gets the sentence rewritten or removed by the revise; the claim itself is not
re-checked (that route went with the fact base, retired 2026-11-13).

**Sections are planned before the gather that has to find their literature.**
The heading and one-sentence claim are decided in `haarpi next`, so the search
runs on what will be written rather than on how it was requested — a reviewer's
prose carries asides and framing that make a poor query. They land in the plan
record too, which makes `haarpi next --dry-run` a few minutes' read standing in
front of a multi-day chain: it names every section the cycle intends to write
and every topic it will search, and writes nothing.

The failure this replaced is worth recording, because it is the obvious design
and it is wrong: rework used to be scaled to the *heaviest* need in a set. One
"add a section" comment sent the entire annotation set to a verb that could not
carry an in-place edit, so the edits beside it were dropped — silently, with no
reply. A no-op with no reply is indistinguishable from success from the
reviewer's side. Every comment now gets a disposition and a reply derived from
what actually changed.

### The redline contract

Deference is owed to the author's **spans**, not to their paragraphs. When a
human has written or edited text, the tool preserves those exact atoms; it does
not "improve" them while rewriting around them. Concretely:

- Existing paragraphs are never passed to a model unless a comment asks for a
  change to them. A grafted section leaves every other paragraph byte-identical.
- Edits land as **tracked changes** the reviewer can reject, never as settled
  prose.
- Comment threads survive every rework verb, so the reviewer reads a diff rather
  than a new document.
- **Accepting and resolving are human-only.** Tools reply to threads; they never
  close them.
- Guards run on every write path: a revision that would drop a citation or an
  equation is refused, and the reviewer is told why rather than handed a
  fabricated fix.

## The stages in detail

### 1 · Literature review — rabbitHole

**A literature review is grounded claim by claim** (adopted 2026-11-13;
`packages/rabbithole/rabbithole/ground.py`). Each paper gets a card, made once and shared by every project
that cites it:
- one model extracts what the paper claims;
- two verifiers from other model families each re-read the paper and point to the passage
  that says it;
- code finds that passage in the paper's own words;
- each verifier judges the claim against the passage the *other* one found, and whether it
  is the paper's own finding or one it reports from other work.

Only a claim that passes every check is confirmed. Planted bad claims in every run measure
what still gets through. A borrowed idea (the paper reporting another work's result) is
rejected, so it never reaches raconteur credited to the paper that reported it. An original
that matters is caught at the gate, under what is missing. Each confirmed claim is scored
against the project's topics, which the opening cycle settles with the person first (`topics`).

A person then spends about 40 minutes at the **gate**, whatever the size of the corpus:
- the contribution map;
- a sample of 25 confirmed claims beside their evidence, judged for whether the evidence
  says the claim and whether it is the paper's own (each passage is shown inside a few greyed
  sentences of its context, which the verifiers did not see, for a claim that leans on set-up);
- the confirmed claims under each topic, to say what a reader of the field would expect and
  not find.

Only a passed gate mints a **claims release**, the file raconteur drafts from
(`packages/haarpi/DESIGN_claims_release.md`). On all 191 FirmPathways papers with text, 395
of 896 claims were confirmed, on 153 papers.

**The fact base is retired** (2026-11-13). Its code and tests are archived in
`packages/rabbithole/archive/factbase/`, and the tag `factbase-retired` holds the tree as it
was. A litreview docx is no longer read as markup. Fact-base snapshots released before then
(`<release>.facts.json`) are still read by raconteur when a project has no claims release.

**The methods review ends in the claims gate too** (2026-11-23). Its papers are grounded like
a literature review's, and read once more for what each says about the families' options
(`cards options`). The confirmed claims are then given a family, option and facet
(`cards roles`) and set out as one decision table per family (`cards table`): each option's
row says what it is, when it works, its problems, their fixes, how it compares and its
software, each cell over the claims that carry it. It proposes no path; the choice is made in
`ramus design` (`packages/haarpi/DESIGN_methods_review.md`). The narrative `report` it used to
end in is retired from the ladder; `report`, `revise`, `graft` and `refresh` remain for a
methods review released as a report before then.

Reference targets are a diagnostic band, never a cap; a review is expected to
exceed them when the work asks for it.

**The methods review is a rung of the design stage, not a stage beside it.** The
design stage climbs three, the way the paper climbs onepager → skeleton → outline:

```
ramus init    → scope          the framework, plus METHODS_SCOPE.md
rabbitHole    → methodsreview  gather → collect → build → grounding → gate, against that scope
ramus design  → prereg         binds the methods, plans the study
```

The ramus conversation is what works out which methodological families the
approach needs, so the search cannot precede it — and the preregistration cannot
precede the search, because binding a method to literature nobody has read is the
thing this exists to prevent. One conversation, interrupted by the search it
calls for.

A scope rung that names nothing to read is a session that stopped early, not a
shortcut: every empirical study has methods it must defend at review, so the gate
refuses to mint a scope with no brief. If the substantive review genuinely covers
them all, the brief says *that*.

**A project can hold more than one review, because one anchor cannot serve two
questions.** The substantive review is anchored on the *domain*; a methods review
is anchored on the methodological families and usually excludes that domain
outright. One project spent five steering rounds trying to get sequence-analysis
methodology out of a review anchored on innovation policy and could not — the
methodology lives in life-course sociology and demography, outside the anchor and
adjacent to an excluded field. Its minted review says "sequence analysis" 42
times and names two concrete techniques. The failure was structural, and no
amount of steering addresses it.

**A methods search looks for how a procedure is done, not for a topic.** What it
wants is "so-and-so did X in this way": the procedure is very nearly the whole of
the interest, and what the source's own study was about does not matter. Criticism
weighs as much as the procedure, because there are usually several ways to do X and
the design has to say why it chose one *and* why it did not choose the others (which
may still appear in the SI). So in a methods review:

- each family in `METHODS_SCOPE.md` becomes its own search ask, with what must be
  defended about it, and its yield is reported on its own line;
- the queries name procedures, their alternatives and their known problems, never the
  project's subject, and the brief in `haarpi.yaml` never replaces the scope as the
  review's prompt;
- the citation chain runs forward from the canonical method papers to the work that
  argues with them (critiques, comparisons, corrections, extensions), then forward
  again from the most-cited critiques to their answers. Difference-in-differences is
  the model: two-way fixed effects, then the decomposition showing when it is biased,
  then the estimators that answered it;
- the ranker scores whether a source shows how a procedure, or an alternative to it,
  is done or where it fails, and ignores what the source is about.

The report has the same shape. A methods review is not a thematic review: it has
one section per family, fixed by the scope rather than planned, and each section
is written in four labelled parts:

1. **The options**: the ways the procedure can be done, and who did it each way.
2. **Against each**: the critiques, comparisons and failure conditions, cited.
3. **The choice**: which option the project should use, and why each of the others
   is not preferred.
4. **For the SI**: which rejected options are worth running as robustness checks.

A section missing a part goes back for revision. The choice is the review's
recommendation; `ramus design` binds it in the preregistration.

A methods review's config is seeded from the design cycle's scope, once per cycle: a new
cycle's scope seeds `{cycle}_{short}_methodsreview.yaml` beside the earlier config, which
stays as it was, and revisions within the cycle number on from there.

So a review is a **kind**: a folder, a config stem, and a deliverable infix.
`litReview/litrev.yaml` mints a `litreview`; `methodsReview/methodsreview.yaml`
mints a `methodsreview`. The infixes differ because `methods` already belongs to
raster's build writeup, which raconteur finds by a root-level glob — a methods
review sharing that name would be read as the writeup.

**One Zotero collection per project, forever, and nothing is ever moved out of
it.** The collection is pinned by key in `haarpi.yaml` (`zotero_collection:`),
written by the project's first `gather`. Every tool uses that key and never
looks the collection up by name; if Zotero no longer has it, the tool stops
rather than create a replacement. A corpus ledger beside the project records two
independent things about each source:

- **purpose** — what it is *for*: `literature`, `methods`, or **both**. A paper
  on sequence analysis applied to funding pathways is methodological work and
  substantive work at once, and a single collection is pointless if it cannot say
  so. Written by `gather`, from the review that found it; *added to*, never
  replaced, so nothing takes the first purpose away. `gather` claims only what its
  own search matched: anything else in the collection with no row is filed as
  `literature`. Only `collect`, your step, gives your additions the purpose of the
  review you are working in.
- **status** — whether it is *in* the corpus at all: `corpus`, `quarantine` or
  `retired`. The last two are both "out", and they are not the same fact.
  **`quarantine`** is a machine verdict — `audit` judged a shared word not to
  transfer — so it is re-judged every run, contestable, and `--release` locks your
  override. **`retired`** is a scope decision *you* made: the thread this source
  served was cut from the current draft. It is still the project's, still cited by
  the earlier draft, and `audit` never judges it again.

Those are different questions — provenance against disposition — and keeping them
in one field cost the provenance: quarantining a methods paper made the ledger
forget which review it belonged to. Collapsing the two *dispositions* costs the
reason instead: DigiPros' audit of 2026-09-19 wrote up fourteen papers from a cut
narrative-communication thread as lexical false friends — a verdict about word
sense on a decision that was never about word sense. Ingestion asks one question of a row: does it
serve *my* review, and is it in the corpus. That is what lets two reviews share a
collection without swallowing each other's sources, and it keeps `refs.bib` the
union bibliography, correct by construction — every source any review has ever
cited is still in it. Zotero subcollections cannot do this job; neither items
endpoint recurses into them.

`gather` writes a row for what it finds, so the common case needs no decision from
anyone. Anything in the collection without a row is by construction something a
person added, and `collect` — where you download the PDFs and file them — codes
those in, defaulting to the purpose of the review you are standing in and
reporting which sources still lack a PDF.

| verb | does |
|---|---|
| `init` | the brief interview → `litrev.yaml` |
| `gather` | searches, ranks and curates candidates into the collect-list; each reviewer ask gets its own queries and its own yield line |
| `collect` | *(human)* adds each real source to Zotero **with its PDF** |
| `ingest` | pulls reviewer-supplied references into the corpus |
| `audit` | quarantines lexical false-friends by word sense — reversibly; `--retire` marks out-of-scope sources so they are never judged |
| `build` | embeds the audited corpus (candidates, citekeys, ChromaDB, notes) |
| `report` | generates a methods review's first draft — and `refs.bib`, and the embedded corpus; re-plans on a `redirect` |
| `revise` | answers every comment on a methods review in kind (see the table above) |
| `graft` | **vestigial** — nothing calls it; its drafting lives inside `revise` |
| `refresh` | recomputes the load-bearing block (and coverage) on an existing draft |
| `cards` | claim grounding, one step per call (`init kind extract plant reread locate confirm own close topics gate`; a methods review adds `options roles table roles-check`): each paper's claims are re-read and confirmed in its own words by two verifiers, into one shared store of paper cards (`cards/`, a paper carded once serves every project); `close` measures the planted canaries and holds the release if a kind slips past both verifiers more than one time in ten |
| `topics` | a review's research questions and topics: drafts them from the brief as a review page the person accepts or rejects item by item; `--apply` writes the saved answers into the config. Runs first in a new review's opening cycle |
| `mindmap` | regenerates the contribution map (an interactive HTML page) beside each new draft — reading the `.md`, or the tracked-change `.docx` when a redline revise is the draft |
| `style` | trains an author-voice profile from the author's own publications |
| `chroma` | shows who holds the vector store's write lock, and releases an abandoned one; `--push` copies this machine's index up to the project |

A new review's opening chain ends in `cards-plan` (`haarpi ground`), which counts what each
step still has to do from the card store and queues the grounding as a graph. Extract runs on
both cards in parts of about 8 h, the two verifiers run side by side on the GPU pool, and each
task waits on every input it needs. Every chain and graph is written in one batch, so trundlr
re-flows its schedule once rather than once per task. A paper carded before costs nothing, so a project whose
papers are all carded queues no GPU work. `cards gate` builds the gate page into `litReview/output/`: the map first, then what the planted
canaries say slipped (per check, and end to end through every check), a sample of confirmed claims to judge, and per topic what is missing. The
saved answers (`…_litreview_gate_ra_DCR.json`) are the litreview's markup. `haarpi next`
releases the claims (`…_litreview.claims.json`, the claims judged wrong left out) on a pass with
nothing missing. A pass with missing ideas searches for them, cards what comes in and draws a new
gate. No confidence, or a canary kind holding the release, sends the run to Cale and Claude and
then to a fresh sample. Hold does nothing.

The methods review's search ends in `haarpi ground methods`, which queues the same graph under
the review's own name ("rabbithole cards-options methods 6") with its four extra steps. Its gate
page, in `methodsReview/output/`, adds the coverage counts after the map and the family tables
at the bottom. Its saved answers are design-stage markup. A pass releases
`…_methodsreview.claims.json`, which holds every confirmed claim and everything the page shows:
each claim's roles, the table cells that cite it and the person's answers on it, each family's
table with its coverage and thin flag, the canaries, and each source's authors, year and kind.
That release is what `ramus design` binds against, and the pass queues it. Missing ideas go back
to the methods search; no confidence goes to Cale and Claude.

Two invariants worth knowing. **`build` is the embedder the re-draft path needs** —
`revise` reads a cached corpus and never embeds, so every rework chain that changes the
corpus carries a `build` before it. `report` is not an exception so much as outside the
rule: it calls the same builder inline, which is why the opening chain has no `build`
step and still produces an embedded corpus. And **`collect` is a human step on purpose**:
a person confirming each source exists, with its PDF, is what guards the corpus against
hallucinated citations.

The `audit` verb catches **homographs** — a paper that matched the search on a
word its own literature uses for something else entirely. `agent` in agent-based
modelling against `agent` meaning a chemical reagent; `docking` of adaptive
agents against ligand-receptor docking. Those are not delicate distinctions, and
that bluntness is the point: a false friend is obvious, and anything needing fine
weighing is not one.

Two things it deliberately does **not** do, each learned by doing them.

**It does not judge by discipline.** A statistical-physics paper analysing the
Schelling segregation model means by that term exactly what the review means.
Cross-disciplinary work is what a literature review exists to find, so dropping
it is the most expensive mistake available here — judge the word, never the
field.

**It is not a relevance test.** Whether a source is useful, central, or worth the
space was settled by `rank` before this verb ran. A paper squarely in the
subject that is merely less useful is a keep, as is one the review would cite in
passing, disagree with, or use only as an example. Two earlier versions handed
the model the review's stated needs — first fused with the author's own
statement, then one ask at a time — and both turned the word-sense check into a
relevance judgement. The first quarantined 43 of a corpus's first 49 papers at
9/10; the second still took 54% of it, Schelling scholarship included, fetched by
a search for Schelling scholarship. Almost none were homographs. The needs list
no longer reaches the model at all.

Quarantine is a **status in the corpus ledger**, never a move and never a delete.
The item keeps its place in the project's Zotero collection, so it stays in
`refs.bib` — taking it out was how this verb could hand a minted review a
dangling citation, silently, from a command nobody thought of as touching
bibliographies. `--release` returns the status to `corpus` and *locks* it, so a
later audit cannot overrule a person. The source's purpose is untouched, which is
what returns a released methods paper to the methods corpus rather than to
whichever review the release happened to name; releasing used to move the item
back and leave the verdict cache alone, which made the decision last exactly until
the next run.

Verdicts are cached per paper against the question, so a normal cycle judges
only what is new; a question that merely *gained* an ask keeps every paper it
already accepted, because widening cannot make a transferring paper stop
transferring. A change to what a verdict *means* is versioned separately and
discards the cache outright — that widening rule reasons about the question's
wording, and cannot see when the test itself has moved.

**A run has to be able to say it found nothing.** Every stage can behave
correctly and the composition still fail: a search returns a healthy total while
returning zero on the one topic the cycle exists to cover; a shortlist is a
*ranking*, so it always has a top however far away that top is; and a drafter
handed the twelve nearest sources writes a sound section out of them and reports
success. Three places therefore report absence rather than a plausible
substitute. A reviewer's ask gets dedicated search queries — phrased in the
sub-topic's own vocabulary, since the literature says "consumption smoothing"
where a reviewer says "households withdraw from their savings" — and its own
found/curated count, so an ask that brought nothing in says so. Before drafting,
the same word-sense question `audit` asks at intake is asked of the section's
evidence: a section on supply-chain decoupling is *not* supported by papers on
decoupling growth from emissions, however often they say "decoupling". And a
section that fails that check is not written; the reply names what was missing
and what the corpus holds instead.

### 2 · Experiment design — ramus

**Two live sessions, with a literature search between them.**

`ramus init` settles the analytical framework — too open-ended to default — and
writes `designdocs/PLANNING.md`, `EXPERIMENTS.md`, a `PRIORS.md` index of the
project's earlier `ra*` artifacts, a framework schematic into the figure pool, and
`METHODS_SCOPE.md`: the methodological families this approach has to be able to
defend. That last one is what calls for the methods review, and the gate refuses
to mint the rung without it — a session that settles an approach and names nothing
to read for it stopped early rather than found a shortcut.

rabbitHole then gathers exactly those families, and `ramus design` binds them:
each choice — the distance measure, the cost scheme, the clustering and its
validity index, the estimator — stated with the source it rests on and the
standing objection to it. A choice with no citation is not bound; a citation with
no objection named has not been read carefully. Nothing may remain provisional,
because by this rung the sources are in hand.

It **specifies only**: the executable `experiments.yaml` is authored later, by
`rayleigh plan` in the experiments stage, against the code raster actually built.
The human redlines each rung; any severity of comment re-opens the session that
authored it rather than patching the document, because a design is a set of
decisions, not prose.

**A new cycle supersedes; it never overwrites or archives.** The documents a session
writes carry the cycle's datestamp — `261222_FirmPathways_EXPERIMENTS.md` beside
`260917_FirmPathways_EXPERIMENTS.md`, and the same for `METHODS_SCOPE.md`,
`framework.dot`, and rayleigh's `EXPERIMENTS.md`, `PROGRESS.md`, `REVIEW.md` and
`RESULTS.md`. The newest datestamp is current; an earlier one is never written again.
`ramus init --new-cycle` gives a pre-datestamp file its own cycle's stamp (content
unchanged) and keeps the old `ramus.yaml` beside the new one. A design stage opened on a
literature review that has since been superseded, and that never released, re-opens on
the new release as a new cycle: before, it fell between the opening rule and the refresh
rule, and the chain stopped without saying so.

This stage is **preregistration**: it is released before the code that satisfies
it exists.

### 3 · Model building — raster

A live session authors `DESIGN.md` and decomposes it into tasks (`tasks.yaml`); it
runs nothing on the GPU, and its last act is `raster queue`, which puts the tasks on
trundlr as a graph of their real prerequisites. The queued Phase 0 freezes the test
suite, and a `freeze-review` gate checks it before any implementation runs. Each
test-writing task is shown the part of `DESIGN.md` that defines its module's interfaces,
and passes only when its tests both load and fit the plan: every name imported from the
product comes from the module the plan puts it in, and every call matches the plan's
signature. `raster lint` runs the same check over the whole suite. A project can have the
tests written rule by rule instead (`meta.authoring.per_rule`): the rules `DESIGN.md` states
for a module are numbered, put to the model a few at a time, and the task passes only when
every rule has a test tagged with it. From there a
local-LLM doer implements each task against its frozen unit test, climbing an escalation
ladder on repeated failure rather than editing the tests to pass. Tasks that do not depend
on each other run side by side on the GPU pool, each in its own git worktree, and land on
main only when green. Module gates keep the frozen tree green as modules land. With
`meta.harden` set, `raster harden` runs after each module, before the next builds on it:
it plants plausible wrong versions of the plan's rules in the passed code, writes a test
for each one the frozen tests miss, and keeps a test only if it fails on the wrong version,
passes on the real code, and a model from another family agrees the rule says what it
asserts. Both modes are being measured in the raster bake-off (B4) before they become the
default.

The tests are written first and frozen because the alternative — a model that
can edit its own acceptance criteria — has exactly one failure mode and it is
silent.

### 4 · Experiments — rayleigh

Runs each preregistered experiment's cells against the built code, processes
outputs into `findings.json` and data figures, and writes the results up. At the
gate, a **cosmetic** comment (presentation only) re-runs `process`: no new data, so
nothing is re-run — the analysis script and the tidy table are durable, and the report is
assembled again around them. A comment needing cells, seeds or experiments that do not
exist yet is an **extend**, and goes to `rayleigh review`, an attended session that
decides which layer diverged and queues its own follow-on chain. The line between the two
is whether answering it requires observations that do not exist yet.

### 5 · Paper — raconteur

The manuscript climbs three gate cycles: **one-pager → outline → draft**, each
released before the next begins.

- **one-pager** — the narrative through-line, in one page, approved before any
  structure is planned.
- **skeleton** then **outline** — phase one plans the sections, subsections, and
  the words each can afford; phase two adds the content beats to the *approved*
  skeleton. After every outline, `notes` checks the trundlr project's notes against it
  (addressed, partly, or not) and writes `<outline>.notes.md` beside it; the outline's
  review task names that file. It never blocks: a note may be out of scope on purpose.
- **draft** — the full manuscript, written from the releases upstream.

At every rung the same four routes apply, and only where they re-enter differs: a prose
comment is answered in place on that rung, a structural one re-runs `outline` (or, on the
skeleton rung, phase one), a narrative one always re-cuts the one-pager however far down
the ladder it was raised, and an **upstream_literature** comment escalates out of the
stage entirely — back to gather, collect, report and comment in the literature review,
because the claim it doubts is not in the corpus yet. `package` assembles and compiles
the venue submission.

**raconteur weaves a narrative through the claims; it does not attribute them one by one.**
From a claims release, each section is handed the confirmed claims chosen for it, with the
paper's own words and each claim's role. The role sets how firmly a claim may be stated, never
who it is attributed to: there is no "X finds" or "X argues", and citations are parenthetical.
- A finding is stated as established.
- A proposal is carried as an argument or a possibility, never as a result.
- A synthesis speaks to the shape of a field.

The fact trace beside each draft flags (⚠) any sentence that states a proposal without
hedging. It is a flag for the reader; nothing is rewritten.

**A Methods section cites the methods literature when there is any.** raconteur's
only methods input used to be raster's writeup — what *this project's code does* —
which can say what was done and cannot say whose method it is, which published
debate settles a parameter choice, or what the known objections are. The citation
floor excluded Methods outright and the draft prompt said there was no requirement
to cite there, so the section was built not to cite at all. A project with a
methods review now gets it as a second input, and the floor applies; a project
without one drafts exactly as before, since a floor there would fail a section for
missing sources nobody ever gathered.

Which release feeds which section is the second figure:

![Information-flow map — what each release feeds in the paper](figures/paperInflow.png)

*(Source: [`paperinflow.py`](figures/panels/paperinflow.py) ·
[SVG](figures/paperInflow.svg). Solid = the section's prose is
written from this source; dashed = it supplies an asset placed there; dotted =
summarised into the abstract, which is written last.)*

### 6 · Deck — razzle

An interview captures the facts a tool must never invent — format, venue, date,
who is presenting, affiliation logos, funders. **Which** deliverables exist is
itself that choice, so the deck is the one stage that cannot queue its own work
when it opens: the interview is followed by `haarpi next` — the way every other
chain in the pipeline ends — and that queues one authoring chain per format,
by which time the config is on disk. Each format then gets its own title, its
own duration history, and its own pass through the gate.

A deck lives in `slides/<venue>/`, the way a manuscript lives in
`paper/<venue>/` — the venue is what the work is *for*, and the presentation
format is a property of the talk rather than a way to find it. Authoring runs
on the local coordinator like every other working loop: gather, compose,
render, in one process, with no session to sit at. The spec is
normalised on the way into the render, so the slide budgets hold whoever wrote
it. Deck masters, logos and any master-format
descriptor live outside the repo in `~/.config/haarpi/razzle/` and are never
committed.

A slide here is a projected image with a claim over it, not a document, and the
budgets are enforced rather than suggested: a title is the slide's claim in nine
words or fewer, a slide carries at most three bullets of at most nine words, and
there are **no speaker notes** — what will not fit is spoken, not written down.
Slides come in four authored roles, and `split` (a point beside its figure) is
the workhorse, because a deck goes text-heavy when a slide can show evidence
*or* make a point but never both.

The notes pane has exactly one use, and it is not speech. A talk always has more
slides than the paper has figures, so a slide with nothing to show may carry an
**illustration** brief instead: one line describing the picture it wants,
rendered into the notes as a production TODO for whoever draws it. A request for
art, not a script.

Some of those pictures can be drawn locally. The composer tags each brief
**pictorial** (a scene, an object, a visual metaphor) or **schematic** (a diagram,
a chart, a worked example). A brief that names a diagram or chart is schematic
whatever it was tagged, because an image generator draws a convincing chart of
data nobody has. Schematic briefs stay as notes. Pictorial ones go into
`slides/<venue>/illustrations/prompts.json`, and an `illustrate` step on the GPU
lane, between authoring and your review, runs `imagine` (local Stable Diffusion)
to draw three candidates of each. Nothing drawn reaches a slide until you choose it:
copy the candidate you want to `chosen.png` in its folder. The next render puts
it beside the slide's bullets on the `split` layout, and the notes record that the
picture was generated. Illustrations never enter the figure pool, so they can't be
mistaken for this paper's results.

razzle keeps you informed through the deck itself. While any pictorial brief is
unsettled, the deck carries one comment **signed by razzle**. Because a tool
wrote it, it doesn't count as your review, but while it's open the deck can't be
released. Leave it open after picking and `haarpi next` re-renders the deck with
your picks in place (a `razzle render`, no model) and hands it back. Resolve it
once the pictures are right, or to go without them. Any picks not yet on the
deck are always placed before a release, so the released deck shows what you
chose.

What the composer is not allowed to write, razzle stamps: the **paper's title**
on the title slide (a talk is the paper, so its name is read, not invented — and
the footer is built from it), every **author** credited with exactly one contact
address, the presenter's, and a closing **acknowledgements** slide pairing each
author with their own affiliation above the affiliation and funder marks. That
last is where the logos live — a title slide's job is the title, the authors and
the venue — and the opening slide alone carries no page number.

Four things are fixed rather than trusted to a prompt. A **citation beside one of
our own figures** goes: every figure in the pool is this paper's work, and a
literature reference in the caption strip under it reads as *this figure is
theirs*. A **bullet whose words are a subset of the title** goes: the title
already made the claim. A **spelled-out sign** becomes a symbol (`plus 0.176` →
`+0.176`), because on a slide read from the back of a room a word where a symbol
belongs costs a beat. And a `figure` slide that arrives **carrying bullets**
becomes a `split`: the figure role's content area *is* the picture, so bullets
written onto one would be dropped without a word.

The deck's running text — venue and date, the footer, the contact — is
deck-level, so it never enters the spec: the composer cannot invent a venue it
was never shown. The footer may carry a **short title** from the deck config
("Sense of Schelling" for "A New Sense of Schelling Segregation") — an editorial
call about one's own talk, so it is asked in the interview, never inferred. The
footer and the contact are one line, so they are laid out as one strip at one
size read from the master: the boxes move before the type does, the contact
keeping its right edge and growing left into the footer's slack, and the size
drops only when the whole strip will not fit, for both halves at once.

## The shared core

The [haarpi](packages/haarpi) package is what the tools have in common:

- **the umbrella CLI** — `haarpi init / next / status / queue / authors /
  ground / doctor`, plus `haarpi <tool> <verb>` to reach any stage tool
- **the planner** — the sole litreview planner: decomposes markup, builds
  chains, queues them, mints releases, advances the stage ladder
- **the redline engine** — tracked-change surgery, comment anchoring, threaded
  replies, and the guards, with per-tool policy on top
- **the style engine** — author-voice training shared by rabbitHole and
  raconteur, with the profile kept in `~/.config/haarpi/`, outside any repo
- **the trundlr client**, the figure engine, notifications, the document naming
  chain, and pandoc rendering
- **run logging** — every line stamped, and every run teed to
  `.haarpi/runlog/<stamp>_<verb>.log` in the project. A verb that runs for hours
  leaves a record of what it decided; the task queue keeps only a few kilobytes
  of tail, which is not enough to reconstruct a cycle afterwards. After five
  minutes without output, a heartbeat line says so and names where the run is
  (`HAARPI_HEARTBEAT_SECS`, 0 turns it off).

The context window is **sized to the prompt, never the other way round**. Ollama
answers an over-length prompt by silently discarding the beginning of it — no
error, no log — so a call that asks for more than its window gets a confident
answer founded on whatever survived. A window a caller names is that caller's
estimate of how big the prompt will be, and an estimate that turns out wrong is
not a licence to throw evidence away: the window grows to fit, and the run says
so. Only when the hardware cap itself cannot hold the prompt is there nothing to
do but warn, because then the prompt is genuinely too big and the caller has to
divide it. Warning alone was tried and is not enough. `audit` pinned a window
sized for a one-line focus string, and when the question became the author's
full research prompt it printed that warning once per paper for 154 papers while
judging every one of them against a question it could no longer see.

The vector index **lives on the runner's local disk**. It is a SQLite store,
project trees live on a network share, and SQLite's locking there is a round trip
per operation through the server's lock manager; indexing a corpus makes
thousands of those operations. Copying it down and back up each run was no
better: over WiFi one build spent more than an hour just moving it. So the local
copy is the store, kept between runs, and seeded from the project only when the
machine has none. The project copy changes only on `rabbitHole chroma --push`.
Readers open a private snapshot. An advisory lock keeps two writers apart, and a
refused writer stops with an instruction instead of working over the share. PDFs
get the same treatment: one copy on the local SSD, trusted while the share's file
is unchanged, with its extracted text cached beside it. Zotero is asked again
only when an attachment's checksum changes.

Runs **wait out outages instead of failing**. oddjob's GPU watchdog stops ollama
when a card overheats and restarts it once the cards have cooled. A call that
meets a stop, or a task the runner starts during one, waits for ollama to answer
and then resends. It spends no retry, because an outage says nothing about the
request. A stream cut off mid-answer is never returned as if it were the whole
answer. Zotero requests retry through network outages the same way. Both waits
default to 30 minutes (`HAARPI_OLLAMA_OUTAGE_WAIT`, `HAARPI_ZOTERO_OUTAGE_WAIT`;
0 turns them off). A model that cannot reason, asked to, is asked again once without
reasoning rather than failing every request. A model that reasons and then writes
nothing, or reasons past raster's cap (`RASTER_REASONING_CAP`, 60k characters) with no
output yet, is asked for its answer in the same conversation, shown the end of its own
reasoning, rather than started over.

### The document revision chain

Every deliverable is named so that its history is legible from the filename:

```
260815_elephantRoom_litreview_ra.docx            ← the tool's draft
260815_elephantRoom_litreview_ra_DCR.docx        ← the human annotated it
260815_elephantRoom_litreview_ra_DCR_ra.docx     ← the tool answered
260815_elephantRoom_litreview_ra_DCR_ra_DCR.docx ← and so on
```

The `YYMMDD` prefix marks a major revision cycle; a new datestamp starts a fresh
chain. The trailing initials record who last touched the file — `ra` for the
tool, the author's initials for a human. Tools find the file to work on by
looking for the most recently modified one whose trailing suffix is *not* `ra`, or an `_ra` file the author signed off as a session ended (see
[How a stage works](#how-a-stage-works)). It keeps its `_ra` name: no one annotated it.

## Install

```bash
git clone https://github.com/dcaler/haarpi.git
cd haarpi
uv sync            # one venv, all seven CLIs
```

Each tool remains individually installable (`pip install -e packages/<tool>`)
and individually usable — the monorepo shares machinery, not opinions.

**trundlr** is installed separately, from [its own repo](https://github.com/dcaler/trundlr).
You can drive any tool here by hand without it (`haarpi <tool> <verb>`), but the
loop that feeds itself, where every chain ends in a queued `haarpi next`, runs on
trundlr. Its URL and resource ids go in the `[trundlr]` table of the config.
**raDash** is optional, runs as its own Docker container, and needs only read
access to your project folders; see [its README](https://github.com/dcaler/radash).

You will also need [Ollama](https://ollama.com) for the local models, `pandoc`
for document rendering, `graphviz` with its neato layout engine for the figures
(a separate package on recent Ubuntu: `libgvplugin-neato-layout8`), and a Zotero library with
API access for the literature stage. A free OpenAlex API key (`[openalex] api_key`) is
recommended: without one, every machine on your IP shares a small daily search budget, and
one large gather can spend it. The deck's illustrations need an `imagine` command on the GPU
runner's PATH (local Stable Diffusion); without it the `illustrate` step fails, saying why, and the
briefs stay as notes. `report` and `build` stop before doing any
work if Zotero isn't configured; `--from-folder` builds from `./pdfs/` only when
you ask for it. Configuration lives in `~/.config/haarpi/config.toml`. Every agent sends
its model calls to `OLLAMA_URL` when it is set, else to the config's `ollama.url`, else to
`localhost:11434`; a GPU runner sets `OLLAMA_URL` to its own card's server.

## Use

```bash
haarpi init                  # one interview → manifest, scaffold, first chain
haarpi status                # what is released, in flight, unlocked, stale
haarpi next                  # read the markup: mint a release, or queue rework
haarpi ground [methods]      # size the claim grounding from the card store, queue it as a graph
haarpi rabbithole gather     # or drive any stage tool directly
```

`haarpi next` runs automatically as the last task of every queued chain, so in
normal use the loop is: read the document, mark it up, mark the task done.

Every `haarpi` verb also rewrites the project's `.haarpi/status.json`: every milestone the
project can reach (the stage releases, the paper's rungs, one track per venue, the decks),
which are done, who each is waiting on, and how each stands against the target dates you set
under `milestones:` in `haarpi.yaml`. It is derived from the releases on disk, so nothing is
ticked by hand. raDash reads it; the schema is
[`packages/haarpi/DESIGN_status_json.md`](packages/haarpi/DESIGN_status_json.md).

## Repo layout

```
packages/
  haarpi/       shared core + umbrella CLI + the planner
  rabbithole/   literature review
  ramus/        experiment design (preregistration)
  rayleigh/     experiments — conduct, process, review
  raster/       model building
  raconteur/    the manuscript
  razzle/       presentation decks
figures/        the two architecture figures above (built from panels/), and the logo
```

### Keeping the figures true

The drill-down is **derived, not drawn**. Each stage is a panel under
`figures/panels/`, laid out arithmetically and emitted as SVG — three fixed columns, one row
per step — then the six are stitched into one figure. Rebuild the whole thing with:

```bash
python figures/panels/build.py
```

That much is only reproducibility. The part that matters is that a panel **declares which
registry steps it depicts**, and `test_figure_drift.py` checks that claim against
`planner.STAGE_STEPS` and `STAGE_TIERS` on every run:

- a verb added to the registry and not drawn fails the suite
- a verb the figure shows that the registry no longer has fails the suite
- a step drawn amber whose `Step.command` is no longer `None` fails the suite
- a figure the README embeds that isn't in the repo fails the suite
- a verb in a tool's CLI that this README's table omits fails the suite, and vice versa
- a need in the decomposition vocabulary this README never mentions fails the suite
- a `haarpi` verb missing from the CLI line above fails the suite

A deliberate omission is allowed, but it has to be written down: `graft` is absent from the
literature-review panel because nothing calls `graft.run()` any more, and that reason lives in
the panel's `OMITS`, where the next person will look.

Install the hook that runs this at commit time, so a change to a verb cannot also leave the
picture of it stale:

```bash
git config core.hooksPath .githooks
```

What no test can check is whether a *sentence* is still true. That surface is deliberately
small — the prose, not the structure — and it stays a human's to read.

**The information-flow map is covered too.** It is a different shape — bipartite, not a grid —
so it has its own layout function sharing the same primitives and visual language, and the same
`build.py` emits it. Its claim is narrower but just as checkable: the paper stage declares which
stages it may read, and the map must show a source for each of them and none it may not.

That check earned its keep immediately. The hand-drawn version showed the **preregistration**
feeding Methods and Discussion — and it does not. `raconteur.context` loads the literature
review, the methods writeup, the results digest and — where a project has one — the methods
review, and nothing else, which is exactly what `project.DEFAULT_STAGES["paper"]["inputs"]`
declares. The figure had been asserting a data flow that the code has never had.

## History

Four of the tools began as standalone repos (`dcaler/rabbithole`, `raconteur`,
`raster`, `rayleigh`), now archived and private; their full histories continue
here under `packages/`. razzle was born in the monorepo, and ramus was split out
of rayleigh once it was clear the two halves of the experiment workflow do
opposite jobs — one fixes what would count as an answer, the other finds out.

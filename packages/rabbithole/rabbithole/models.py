"""Shared data model: a candidate source (and, later, a corpus item)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def norm_doi(doi: str | None) -> str:
    if not doi:
        return ""
    d = doi.strip().lower()
    d = re.sub(r"^https?://(dx\.)?doi\.org/", "", d)
    return d


@dataclass
class Author:
    family: str = ""
    given: str = ""

    @property
    def display(self) -> str:
        return f"{self.given} {self.family}".strip() or self.family


@dataclass
class Candidate:
    title: str = ""
    authors: list = field(default_factory=list)   # list[Author]
    year: int | None = None
    venue: str = ""
    doi: str = ""
    url: str = ""
    abstract: str = ""
    keywords: list = field(default_factory=list)   # concepts/subjects/fields for ranking
    publisher: str = ""
    oa_status: str = ""          # gold/green/hybrid/bronze/closed
    oa_pdf_url: str = ""
    cited_by_count: int = 0
    item_type: str = "journal-article"
    language: str = ""           # ISO 639-1 code if known (e.g. "en", "fr"); "" = unknown
    source: str = ""             # which API surfaced it
    # Every search query that surfaced this paper (merged across duplicates). Provenance, not
    # metadata: it is what lets `gather` report per-topic yield — how many papers a reviewer's
    # specific ask actually brought in — instead of only a corpus-wide total that hides an ask
    # returning nothing.
    found_by: list = field(default_factory=list)
    # Which query this paper scores best against — the standing focus, or one reviewer ask.
    # Set by ranking; it is what lets each ask claim a share of the LLM re-rank head.
    best_query: str = ""
    citekey: str = ""            # Better BibTeX citation key from Zotero (Extra field), if any
    # Editors, kept apart from authors: an edited volume with no author creators used to print as
    # "Anon (2016)". Display falls back to them; generated citekeys do NOT, so adding them never
    # renames a source an existing draft already cites.
    editors: list = field(default_factory=list)   # list[Author]
    # Zotero identity, recorded at ingest so a fact can link to the page it came from
    # (zotero://open-pdf/library/items/<attachment_key>?page=N). Empty for folder-only sources.
    zotero_key: str = ""
    attachment_key: str = ""
    relevance: float = 0.0       # filled by ranking
    # The embedding pre-sort score, kept after the LLM judge overwrites .relevance: a methods
    # list breaks the judge's ties on it, and the saved ranked pool shows where a paper stood.
    presort: float = 0.0
    # A methods family's pick round: 1 = the paper its family would cite first, 0 = not picked.
    pick: int = 0
    # Set during report ingest:
    pdf_path: str = ""
    fulltext: str = ""

    # ── identity / dedup keys ────────────────────────────────────────────
    @property
    def doi_key(self) -> str:
        return norm_doi(self.doi)

    @property
    def title_key(self) -> str:
        return _norm_title(self.title)

    @property
    def dedup_key(self) -> str:
        return self.doi_key or self.title_key

    # ── display helpers ──────────────────────────────────────────────────
    @property
    def first_author_last(self) -> str:
        people = self.authors or self.editors
        if people:
            return people[0].family or people[0].display
        return "Anon"

    def author_year(self) -> str:
        """In-text author-year tag, e.g. 'Smith & Jones, 2021'."""
        yr = self.year or "n.d."
        names = [a.family or a.display for a in (self.authors or self.editors)]
        if not names:
            return f"Anon, {yr}"
        if len(names) == 1:
            return f"{names[0]}, {yr}"
        if len(names) == 2:
            return f"{names[0]} & {names[1]}, {yr}"
        return f"{names[0]} et al., {yr}"

    def full_citation(self) -> str:
        """APA-ish author-year reference line (Markdown)."""
        auth = self._format_authors_full()
        yr = self.year or "n.d."
        venue = f"*{self.venue}*" if self.venue else ""
        doi = f" https://doi.org/{self.doi_key}" if self.doi_key else (f" {self.url}" if self.url else "")
        parts = [p for p in [f"{auth} ({yr}).", f"{self.title}.", venue] if p]
        return " ".join(parts).rstrip(".") + "." + doi

    def _format_authors_full(self) -> str:
        people = self.authors or self.editors
        out = []
        for a in people:
            fam = a.family or a.display
            init = "".join(f"{p[0]}." for p in a.given.split() if p) if a.given else ""
            out.append(f"{fam}, {init}".strip().rstrip(","))
        if not out:
            return "Anon"
        names = out[0] if len(out) == 1 else ", ".join(out[:-1]) + ", & " + out[-1]
        if not self.authors:
            names += " (Ed.)" if len(out) == 1 else " (Eds.)"
        return names

    # ── (de)serialisation ────────────────────────────────────────────────
    def to_dict(self) -> dict:
        d = asdict(self)
        d["authors"] = [asdict(a) for a in self.authors]
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Candidate":
        import dataclasses
        known = {f.name for f in dataclasses.fields(cls)}
        d = {k: v for k, v in d.items() if k in known}
        d["authors"] = [Author(**a) for a in d.get("authors", [])]
        d["editors"] = [Author(**a) for a in d.get("editors", [])]
        return cls(**d)

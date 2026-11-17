"""Free academic discovery APIs: OpenAlex, Crossref, Semantic Scholar, arXiv,
plus Unpaywall for open-access PDF resolution. No browser, no paid keys.

Each search function returns a list[Candidate]; failures degrade to [] with a
warning rather than crashing the run.
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET

import httpx

from .models import Author, Candidate, norm_doi, _norm_title

TIMEOUT = httpx.Timeout(30.0)


def _warn(msg: str) -> None:
    print(f"  [warn] {msg}", file=sys.stderr)


OPENALEX_HOST = "api.openalex.org"


class OpenAlexBudgetSpent(SystemExit):
    """OpenAlex's daily budget is used up (2026-11-14). Every further call fails the same way
    until it resets, and the search functions would turn each failure into an empty result,
    which reads as "nothing found". So it stops the run instead; as a SystemExit it passes
    through the `except Exception` that guards each call."""


_KEY: list[str] = []


def openalex_key() -> str:
    """The OpenAlex API key from the global config (or OPENALEX_API_KEY), read once."""
    if not _KEY:
        try:
            from .config import load_global
            _KEY.append(load_global().openalex_api_key or "")
        except Exception:  # noqa: BLE001
            _KEY.append("")
    return _KEY[0]


def openalex_headers() -> dict:
    """The key as a header, so it is never part of a URL, and so of no logged error."""
    k = openalex_key()
    return {"Authorization": f"Bearer {k}"} if k else {}


def budget_spent(r: httpx.Response) -> OpenAlexBudgetSpent | None:
    """The stop to raise when `r` says OpenAlex's daily budget is spent; None otherwise.
    An ordinary 429 (too many requests a second) is left to the caller's retry."""
    if r.status_code != 429 or r.request.url.host != OPENALEX_HOST:
        return None
    r.read()
    if "budget" not in r.text.lower():
        return None
    hours = int(r.headers.get("retry-after") or r.headers.get("x-ratelimit-reset") or 0) // 3600
    keyed = "with" if openalex_key() else "without"
    return OpenAlexBudgetSpent(f"OpenAlex's daily budget is used up ({keyed} an API key); it "
                               f"resets in about {hours} h. Stopping rather than reading every "
                               f"further search as empty.")


def _openalex_request(request: httpx.Request) -> None:
    if request.url.host == OPENALEX_HOST:
        request.headers.update(openalex_headers())


def _openalex_response(response: httpx.Response) -> None:
    stop = budget_spent(response)
    if stop:
        raise stop


_TRANSPORT: httpx.BaseTransport | None = None     # a test's stand-in for the network


def _client(email: str) -> httpx.Client:
    ua = f"rabbitHole/0.1 (mailto:{email})" if email else "rabbitHole/0.1"
    return httpx.Client(timeout=TIMEOUT, headers={"User-Agent": ua}, follow_redirects=True,
                        transport=_TRANSPORT, event_hooks={"request": [_openalex_request],
                                     "response": [_openalex_response]})


# ──────────────────────────────────────────────────────────────────────────
# OpenAlex
# ──────────────────────────────────────────────────────────────────────────
def _openalex_abstract(inv: dict | None) -> str:
    if not inv:
        return ""
    positions: list[tuple[int, str]] = []
    for word, idxs in inv.items():
        for i in idxs:
            positions.append((i, word))
    positions.sort()
    return " ".join(w for _, w in positions)


def _openalex_keywords(w: dict) -> list[str]:
    kws: list[str] = []
    for c in w.get("concepts", []) or []:
        if (c.get("score") or 0) >= 0.3 and c.get("display_name"):
            kws.append(c["display_name"])
    for k in w.get("keywords", []) or []:
        name = k.get("display_name") or k.get("keyword")
        if name:
            kws.append(name)
    return kws


def search_openalex(query: str, limit: int, email: str,
                    year_from: int | None = None, year_to: int | None = None,
                    sort: str = "relevance_score:desc",
                    extra_filter: str = "") -> list[Candidate]:
    params = {
        "search": query,
        "per-page": min(limit, 200),
        "sort": sort,
    }
    if email:
        params["mailto"] = email
    filters = ["language:en"]
    if extra_filter:
        filters.append(extra_filter)
    if year_from:
        filters.append(f"from_publication_date:{year_from}-01-01")
    if year_to:
        filters.append(f"to_publication_date:{year_to}-12-31")
    if filters:
        params["filter"] = ",".join(filters)

    out: list[Candidate] = []
    try:
        with _client(email) as c:
            r = c.get("https://api.openalex.org/works", params=params)
            r.raise_for_status()
            data = r.json()
    except Exception as e:  # noqa: BLE001
        _warn(f"OpenAlex failed: {e}")
        return out

    return [_openalex_work_to_candidate(w) for w in data.get("results", [])]


def _openalex_work_to_candidate(w: dict) -> Candidate:
    authors = [_split_name((a.get("author") or {}).get("display_name", ""))
               for a in w.get("authorships", [])]
    src = (w.get("primary_location") or {}).get("source") or {}
    oa = w.get("open_access") or {}
    best = w.get("best_oa_location") or {}
    return Candidate(
        title=w.get("display_name", "") or "",
        authors=authors,
        year=w.get("publication_year"),
        venue=src.get("display_name", "") or "",
        doi=w.get("doi", "") or "",
        url=(w.get("primary_location") or {}).get("landing_page_url", "") or w.get("id", ""),
        abstract=_openalex_abstract(w.get("abstract_inverted_index")),
        keywords=_openalex_keywords(w),
        publisher=src.get("host_organization_name", "") or "",
        oa_status=oa.get("oa_status", "") or "",
        oa_pdf_url=best.get("pdf_url", "") or "",
        cited_by_count=w.get("cited_by_count", 0) or 0,
        item_type=w.get("type", "journal-article") or "journal-article",
        language=w.get("language", "") or "",
        source="openalex",
    )


def _openalex_fetch_by_ids(c: httpx.Client, ids: list[str], email: str) -> list[Candidate]:
    out: list[Candidate] = []
    for i in range(0, len(ids), 50):
        chunk = ids[i:i + 50]
        try:
            r = c.get("https://api.openalex.org/works",
                      params={"filter": f"openalex_id:{'|'.join(chunk)}",
                              "per-page": 50, "mailto": email})
            if r.status_code == 200:
                out += [_openalex_work_to_candidate(w) for w in r.json().get("results", [])]
        except Exception:  # noqa: BLE001
            continue
    return out


# A methods search follows a procedure's citers for the work that ARGUES with it: the critique,
# the correction, the extension, the head-to-head comparison. Most citers of a canonical method
# paper merely apply it (thousands of studies cite the two-way fixed-effects DiD), so a sort by
# citations or date returns applications; this search over the citers is what reaches
# Goodman-Bacon's decomposition and the estimators that answered it.
CRITIQUE_SEARCH = ("bias OR biased OR robust OR critique OR pitfalls OR problems OR alternative "
                   "OR comparison OR comparing OR extension OR generalization OR improved OR "
                   "correction OR simulation OR heterogeneous OR misspecification")


def openalex_snowball(seed_dois: list[str], email: str,
                      max_seeds: int = 8, per_seed: int = 15, *,
                      critique: bool = False, refs: bool = True) -> list[Candidate]:
    """Expand from seed DOIs via OpenAlex citation trails (references + citers).

    `critique` adds a third forward pass: the seed's citers that match CRITIQUE_SEARCH, ranked
    by relevance, each tagged `found_by` "chain:critique" so a caller can chain on from them.
    `refs=False` skips the backward pass (a second hop wants only what came after)."""
    out: list[Candidate] = []
    try:
        with _client(email) as c:
            for doi in seed_dois[:max_seeds]:
                try:
                    r = c.get(f"https://api.openalex.org/works/doi:{doi}",
                              params={"mailto": email} if email else {})
                    if r.status_code != 200:
                        continue
                    w = r.json()
                except Exception:  # noqa: BLE001
                    continue
                wid = (w.get("id") or "").rsplit("/", 1)[-1]
                back = ([u.rsplit("/", 1)[-1] for u in (w.get("referenced_works") or [])][:per_seed]
                        if refs else [])
                if back:
                    out += _openalex_fetch_by_ids(c, back, email)
                # Forward citers in two passes: most-cited (established follow-on
                # work) AND most-recent. A citations-only sort buries recent
                # high-value work — e.g. a 2024 review — below the per-seed cap,
                # exactly when it is the freshest synthesis of the field.
                if wid:
                    for srt in ("cited_by_count:desc", "publication_date:desc"):
                        try:
                            rc = c.get("https://api.openalex.org/works",
                                       params={"filter": f"cites:{wid}", "sort": srt,
                                               "per-page": per_seed, "mailto": email})
                            if rc.status_code == 200:
                                out += [_openalex_work_to_candidate(x)
                                        for x in rc.json().get("results", [])]
                        except Exception:  # noqa: BLE001
                            pass
                if wid and critique:
                    try:
                        rc = c.get("https://api.openalex.org/works",
                                   params={"filter": f"cites:{wid}", "search": CRITIQUE_SEARCH,
                                           "sort": "relevance_score:desc",
                                           "per-page": per_seed * 2, "mailto": email})
                        if rc.status_code == 200:
                            for x in rc.json().get("results", []):
                                cand = _openalex_work_to_candidate(x)
                                cand.found_by = list(cand.found_by or []) + ["chain:critique"]
                                out.append(cand)
                    except Exception:  # noqa: BLE001
                        pass
    except Exception as e:  # noqa: BLE001
        _warn(f"OpenAlex snowball failed: {e}")
    return out


# ── single-reference resolution (for `ingest`) ───────────────────────────────
def title_overlap(a: str, b: str) -> float:
    """Jaccard overlap of normalised title words — cheap fuzzy title match."""
    wa, wb = set(_norm_title(a).split()), set(_norm_title(b).split())
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def fill_abstracts(cands: list[Candidate], email: str, s2_api_key: str = "") -> int:
    """Look up the abstract of every candidate that has a DOI but no abstract. Returns how many
    were filled.

    Crossref records mostly carry none, and dedup keeps a Crossref record whenever no other
    source found the paper. The ranker then embedded a bare title and the LLM judge scored one:
    in the 2026-11-16 DigiPros methods gather, 56 of the 84 listed papers reached the judge
    with no abstract. Every one scored 8, and the classics the review needed were not among
    them. OpenAlex is asked first (by DOI, 50 to a request), then Semantic Scholar's batch
    endpoint for what OpenAlex lacks.
    """
    want: dict[str, list[Candidate]] = {}
    for c in cands:
        d = norm_doi(c.doi or "")
        if d and not (c.abstract or "").strip():
            want.setdefault(d, []).append(c)
    if not want:
        return 0
    found: dict[str, str] = {}
    dois = list(want)
    try:
        with _client(email) as cl:
            for i in range(0, len(dois), 50):
                chunk = dois[i:i + 50]
                params = {"filter": "doi:" + "|".join(chunk), "per-page": 50,
                          "select": "doi,abstract_inverted_index"}
                if email:
                    params["mailto"] = email
                try:
                    r = cl.get("https://api.openalex.org/works", params=params)
                except httpx.HTTPError:
                    continue
                if r.status_code != 200:
                    continue
                for w in r.json().get("results", []) or []:
                    ab = _openalex_abstract(w.get("abstract_inverted_index"))
                    if ab:
                        found[norm_doi(w.get("doi") or "")] = ab
            rest = [d for d in dois if d not in found]
            headers = {"x-api-key": s2_api_key} if s2_api_key else {}
            for i in range(0, len(rest), 500):
                chunk = rest[i:i + 500]
                data = None
                for attempt in range(4):
                    _s2_throttle()
                    try:
                        r = cl.post("https://api.semanticscholar.org/graph/v1/paper/batch",
                                    params={"fields": "abstract"},
                                    json={"ids": [f"DOI:{d}" for d in chunk]},
                                    headers=headers)
                    except httpx.HTTPError:
                        break
                    if r.status_code == 429:
                        import time as _t
                        _t.sleep(min(5 * 2 ** attempt, 30))
                        continue
                    if r.status_code == 200:
                        data = r.json()
                    break
                for d, it in zip(chunk, data or []):
                    if it and (it.get("abstract") or "").strip():
                        found[d] = it["abstract"].strip()
    except OpenAlexBudgetSpent:
        raise
    except Exception as e:  # noqa: BLE001
        _warn(f"abstract lookup failed part-way: {e}")
    n = 0
    for d, ab in found.items():
        for c in want.get(d, []):
            c.abstract = ab
            n += 1
    return n


def openalex_references(dois: list[str], email: str) -> dict[str, list[str]]:
    """Each DOI's full reference list, as OpenAlex work ids (W...), 50 DOIs to a request."""
    out: dict[str, list[str]] = {}
    dois = list(dict.fromkeys(d for d in (norm_doi(x) for x in dois) if d))
    try:
        with _client(email) as cl:
            for i in range(0, len(dois), 50):
                params = {"filter": "doi:" + "|".join(dois[i:i + 50]), "per-page": 50,
                          "select": "doi,referenced_works"}
                if email:
                    params["mailto"] = email
                try:
                    r = cl.get("https://api.openalex.org/works", params=params)
                except httpx.HTTPError:
                    continue
                if r.status_code != 200:
                    continue
                for w in r.json().get("results", []) or []:
                    out[norm_doi(w.get("doi") or "")] = [
                        u.rsplit("/", 1)[-1] for u in (w.get("referenced_works") or [])]
    except OpenAlexBudgetSpent:
        raise
    except Exception as e:  # noqa: BLE001
        _warn(f"reference lookup failed part-way: {e}")
    return out


def openalex_works(ids: list[str], email: str) -> dict[str, Candidate]:
    """Full records for OpenAlex work ids, keyed by id."""
    out: dict[str, Candidate] = {}
    ids = list(dict.fromkeys(ids))
    try:
        with _client(email) as cl:
            for i in range(0, len(ids), 50):
                params = {"filter": "openalex_id:" + "|".join(ids[i:i + 50]), "per-page": 50}
                if email:
                    params["mailto"] = email
                try:
                    r = cl.get("https://api.openalex.org/works", params=params)
                except httpx.HTTPError:
                    continue
                if r.status_code != 200:
                    continue
                for w in r.json().get("results", []) or []:
                    out[(w.get("id") or "").rsplit("/", 1)[-1]] = _openalex_work_to_candidate(w)
    except OpenAlexBudgetSpent:
        raise
    except Exception as e:  # noqa: BLE001
        _warn(f"work lookup failed part-way: {e}")
    return out


def resolve_by_doi(doi: str, email: str) -> Candidate | None:
    """Full metadata for a known DOI, via OpenAlex (Crossref fallback)."""
    doi = norm_doi(doi)
    if not doi:
        return None
    try:
        with _client(email) as c:
            r = c.get(f"https://api.openalex.org/works/doi:{doi}",
                      params={"mailto": email} if email else {})
            if r.status_code == 200:
                return _openalex_work_to_candidate(r.json())
    except Exception as e:  # noqa: BLE001
        _warn(f"openalex DOI resolve failed for {doi}: {e}")
    try:
        hits = search_crossref(doi, 1, email)
        if hits:
            return hits[0]
    except Exception:  # noqa: BLE001
        pass
    return None


def resolve_by_title(title: str, email: str, year: int | None = None,
                     min_overlap: float = 0.6) -> Candidate | None:
    """Best metadata match for a free-text reference with no DOI.

    Searches Crossref then OpenAlex and keeps the closest title match (Jaccard >=
    min_overlap), nudged by year agreement. Returns None when nothing matches well
    enough — a wrong match is worse than reporting the reference as unresolved."""
    title = (title or "").strip()
    if not title:
        return None
    cands: list[Candidate] = []
    for fn in (search_crossref, search_openalex):
        try:
            cands += fn(title, 3, email)
        except Exception:  # noqa: BLE001
            continue
        if cands:
            break
    best, best_score = None, 0.0
    for c in cands:
        s = title_overlap(title, c.title)
        if year and c.year and abs(c.year - year) > 1:
            s -= 0.2
        if s > best_score:
            best, best_score = c, s
    return best if best_score >= min_overlap else None


def _split_name(name: str) -> Author:
    """'Jane Q. Smith' -> Author(given='Jane Q.', family='Smith')."""
    name = (name or "").strip()
    if not name:
        return Author()
    parts = name.split()
    if len(parts) == 1:
        return Author(family=parts[0])
    return Author(given=" ".join(parts[:-1]), family=parts[-1])


# ──────────────────────────────────────────────────────────────────────────
# Crossref
# ──────────────────────────────────────────────────────────────────────────
def _full_title(title: str, subtitle: str) -> str:
    """Join Crossref's separate subtitle back onto the title.

    Crossref splits "Title: Subtitle" across two fields; Zotero, OpenAlex, and
    Semantic Scholar keep it as one string. Left unjoined, every subtitled paper
    arrives with a systematically short title, and any Zotero record without a
    DOI then can't be recognised as already collected — the 2026-07-14 consGateII
    gather re-listed Guagnano 1995 (filed since Jun 30) for exactly this reason."""
    title = (title or "").strip()
    subtitle = (subtitle or "").strip()
    if not subtitle or not title:
        return title or subtitle
    if _norm_title(subtitle) in _norm_title(title):
        return title
    return f"{title.rstrip(':').rstrip()}: {subtitle}"


def search_crossref(query: str, limit: int, email: str,
                    year_from: int | None = None, year_to: int | None = None) -> list[Candidate]:
    params = {"query": query, "rows": min(limit, 100), "select":
              "DOI,title,subtitle,author,issued,container-title,publisher,abstract,"
              "is-referenced-by-count,URL,type,subject"}
    if email:
        params["mailto"] = email
    if year_from or year_to:
        lo = f"{year_from}-01-01" if year_from else "1000-01-01"
        hi = f"{year_to}-12-31" if year_to else "3000-12-31"
        params["filter"] = f"from-pub-date:{lo},until-pub-date:{hi}"

    out: list[Candidate] = []
    try:
        with _client(email) as c:
            r = c.get("https://api.crossref.org/works", params=params)
            r.raise_for_status()
            items = r.json().get("message", {}).get("items", [])
    except Exception as e:  # noqa: BLE001
        _warn(f"Crossref failed: {e}")
        return out

    for it in items:
        authors = [Author(family=a.get("family", "") or a.get("name", ""),
                          given=a.get("given", "")) for a in it.get("author", [])]
        year = None
        dp = (it.get("issued") or {}).get("date-parts") or [[None]]
        if dp and dp[0]:
            year = dp[0][0]
        abstract = it.get("abstract", "") or ""
        abstract = _strip_jats(abstract)
        out.append(Candidate(
            title=_full_title((it.get("title") or [""])[0],
                              (it.get("subtitle") or [""])[0]),
            authors=authors,
            year=year,
            venue=(it.get("container-title") or [""])[0],
            doi=it.get("DOI", "") or "",
            url=it.get("URL", "") or "",
            abstract=abstract,
            keywords=it.get("subject", []) or [],
            publisher=it.get("publisher", "") or "",
            cited_by_count=it.get("is-referenced-by-count", 0) or 0,
            item_type=it.get("type", "journal-article") or "journal-article",
            source="crossref",
        ))
    return out


def _strip_jats(s: str) -> str:
    import re
    return re.sub(r"<[^>]+>", "", s).strip()


# ──────────────────────────────────────────────────────────────────────────
# Semantic Scholar
# ──────────────────────────────────────────────────────────────────────────
# Their limit is 1 request/second cumulative across all endpoints, and they ask
# clients to stay *below* it. Pace every S2 request to ≥ this interval, process-
# wide, so back-to-back calls (and retries) never trip the limit proactively.
_S2_MIN_INTERVAL = 1.2  # seconds between Semantic Scholar requests
_s2_last_request = 0.0


def _s2_throttle() -> None:
    import time as _t
    global _s2_last_request
    wait = _S2_MIN_INTERVAL - (_t.monotonic() - _s2_last_request)
    if wait > 0:
        _t.sleep(wait)
    _s2_last_request = _t.monotonic()


def search_semantic_scholar(query: str, limit: int, email: str,
                            api_key: str = "") -> list[Candidate]:
    fields = ("title,year,abstract,venue,authors,externalIds,openAccessPdf,"
              "citationCount,publicationTypes,publicationVenue,"
              "fieldsOfStudy,s2FieldsOfStudy,url,paperId")
    params = {"query": query, "limit": min(limit, 100), "fields": fields}
    headers = {"x-api-key": api_key} if api_key else {}
    import time as _t
    out: list[Candidate] = []
    items = None
    attempts = 6
    try:
        with _client(email) as c:
            for attempt in range(attempts):
                _s2_throttle()
                r = c.get("https://api.semanticscholar.org/graph/v1/paper/search",
                          params=params, headers=headers)
                if r.status_code == 429:           # shared pool rate limit
                    if attempt == attempts - 1:
                        break
                    # Honor Retry-After if given, else exponential backoff (cap 30s).
                    ra = (r.headers.get("Retry-After") or "").strip()
                    delay = float(ra) if ra.isdigit() else min(5 * 2 ** attempt, 30)
                    _t.sleep(delay)
                    continue
                r.raise_for_status()
                items = r.json().get("data", []) or []
                break
    except Exception as e:  # noqa: BLE001
        _warn(f"Semantic Scholar failed: {e}")
        return out
    if items is None:
        hint = "" if api_key else " — set [semantic_scholar] api_key for a higher quota"
        _warn(f"Semantic Scholar rate-limited (429) after retries — skipping{hint}.")
        return out

    for it in items:
        authors = [_split_name(a.get("name", "")) for a in (it.get("authors") or [])]
        ext = it.get("externalIds") or {}
        oa = it.get("openAccessPdf") or {}
        pv = it.get("publicationVenue") or {}
        ptypes = it.get("publicationTypes") or []
        fos = it.get("fieldsOfStudy") or [
            f.get("category") for f in (it.get("s2FieldsOfStudy") or []) if f.get("category")]
        out.append(Candidate(
            title=it.get("title", "") or "",
            authors=authors,
            year=it.get("year"),
            venue=it.get("venue", "") or "",
            doi=ext.get("DOI", "") or "",
            url=(oa.get("url", "")
                 or (f"https://doi.org/{ext.get('DOI')}" if ext.get("DOI") else "")
                 or it.get("url", "")
                 or (f"https://www.semanticscholar.org/paper/{it['paperId']}"
                     if it.get("paperId") else "")),
            abstract=it.get("abstract", "") or "",
            keywords=[k for k in fos if k],
            publisher=pv.get("publisher", "") or "",
            oa_pdf_url=oa.get("url", "") or "",
            oa_status="green" if oa else "",
            cited_by_count=it.get("citationCount", 0) or 0,
            item_type=(ptypes[0].lower() if ptypes else "journal-article"),
            source="semantic_scholar",
        ))
    return out


# ──────────────────────────────────────────────────────────────────────────
# arXiv (Atom XML)
# ──────────────────────────────────────────────────────────────────────────
_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV = "{http://arxiv.org/schemas/atom}"


def search_arxiv(query: str, limit: int, email: str) -> list[Candidate]:
    params = {"search_query": f"all:{query}", "start": 0,
              "max_results": min(limit, 100),
              "sortBy": "relevance", "sortOrder": "descending"}
    out: list[Candidate] = []
    try:
        with _client(email) as c:
            r = c.get("http://export.arxiv.org/api/query", params=params)
            r.raise_for_status()
            root = ET.fromstring(r.text)
    except Exception as e:  # noqa: BLE001
        _warn(f"arXiv failed: {e}")
        return out

    for entry in root.findall(f"{_ATOM}entry"):
        title = (entry.findtext(f"{_ATOM}title") or "").strip().replace("\n", " ")
        summary = (entry.findtext(f"{_ATOM}summary") or "").strip().replace("\n", " ")
        published = entry.findtext(f"{_ATOM}published") or ""
        year = int(published[:4]) if published[:4].isdigit() else None
        authors = [_split_name((a.findtext(f"{_ATOM}name") or "").strip())
                   for a in entry.findall(f"{_ATOM}author")]
        doi = entry.findtext(f"{_ARXIV}doi") or ""
        abs_url = entry.findtext(f"{_ATOM}id") or ""
        cats = [c.get("term") for c in entry.findall(f"{_ATOM}category") if c.get("term")]
        pdf_url = ""
        for link in entry.findall(f"{_ATOM}link"):
            if link.get("title") == "pdf" or link.get("type") == "application/pdf":
                pdf_url = link.get("href", "")
        out.append(Candidate(
            title=title, authors=authors, year=year, venue="arXiv",
            doi=doi, url=abs_url, abstract=summary, keywords=cats, publisher="arXiv",
            oa_pdf_url=pdf_url or (abs_url.replace("/abs/", "/pdf/") if abs_url else ""),
            oa_status="green", item_type="preprint", source="arxiv",
        ))
    return out


# ──────────────────────────────────────────────────────────────────────────
# Unpaywall — resolve a legal OA PDF for a DOI
# ──────────────────────────────────────────────────────────────────────────
def unpaywall_pdf(doi: str, email: str) -> str:
    if not doi or not email:
        return ""
    try:
        with _client(email) as c:
            r = c.get(f"https://api.unpaywall.org/v2/{doi}", params={"email": email})
            if r.status_code != 200:
                return ""
            data = r.json()
    except Exception:  # noqa: BLE001
        return ""
    best = data.get("best_oa_location") or {}
    return best.get("url_for_pdf", "") or ""

"""OCR for scanned PDFs, written back into Zotero (2026-11-20).

Six of DigiPros' 38 methods sources were image-only JSTOR scans (Künsch 1989, Carlstein 1986,
Hall 1988 …): no text layer, so claim grounding could not card them, and the old report cited
them anyway. The person adds papers to Zotero by hand and wants the text to live THERE, not in
a rabbitHole-only cache, so a scan's PDF is replaced in Zotero by the same PDF with a text layer.

It runs in `collect` (the `ledger` step queued behind every collect), on every item of the
review, and costs one cheap check per file: a file is looked at once per Zotero md5.

ONLY ADDS. The OCR'd file must be the original plus an invisible text layer, nothing else:
  * ocrmypdf runs with --output-type pdf (no PDF/A: Ghostscript would rewrite images and
    metadata), --optimize 0 (no recompression), --skip-text (a page with text is untouched),
    or --redo-ocr for a scan whose only text is a stamp on every page (see MODE_STAMPED), and
    never --deskew / --clean / --rotate-pages / --force-ocr (which would rasterise the page);
    a file that already reads as text is never offered to the OCR at all;
  * THE ONE EXCEPTION (the user, 2026-11-22): a text layer that is garbage as a whole (fewer
    than WORD_SHARE_MIN of its tokens are words: a font with no glyph-to-letter map, as in
    Tibshirani, Walther & Hastie 2001) is replaced with --force-ocr, which re-renders every page
    as an image under a new text layer. Only the page count, sizes and annotations are compared,
    the new text must read as words, and the original is backed up as always;
  * before anything is uploaded the two files are compared: the same pages, each the same size,
    every embedded image the same pixel for pixel (its decoded data, size, depth and colour
    space), the same annotations. A lossless re-compression passes (ocrmypdf deflates an image
    stored raw, which only shrinks the file); a lossy re-encoding changes the data and is refused. Any difference and nothing
    is uploaded, the original stays, and the log names the paper;
  * the original is copied to a local backup before it is replaced.

NEVER TWICE. A file this module produced is recorded by its md5 and never OCR'd again; a file
ocrmypdf already made (its Producer says so) is left alone; a scan whose OCR still yields little
text is logged once and recorded, not retried every run.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import pdfs

PAGE_MIN_CHARS = 100        # a page with fewer characters of text counts as having none
NEEDS_SHARE = 0.5           # OCR when more than half the pages have none
STAMP_SHARE = 0.6           # a line on this share of the pages is a stamp, not the paper's text
CHECK_VERSION = 5           # bump when the check or the OCR changes; what an older one decided is
                            # checked again, except a file it replaced or ocrmypdf made, and a
                            # "text" verdict since TEXT_SINCE (that check has not changed)
                            # 2 (2026-11-20): stamps ignored
                            # 3 (2026-11-20): only pages without text OCR'd (Zahra & George failed)
                            # 4 (2026-11-20): a garbled text layer is flagged (Tibshirani 2001)
                            #   (the constant stayed at 3, so every "text" file was re-checked)
                            # 5 (2026-11-22): a garbled text layer is force-OCR'd
TEXT_SINCE = 4
WORD_SHARE_MIN = 0.2        # a text layer with fewer real words than this is garbled: DigiPros'
                            # papers read 0.39-0.51 (maths included); Tibshirani 2001 read 0.00
OCR_ARGS = ("--output-type", "pdf", "--optimize", "0", "-l", "eng", "--quiet")
# A page with no text at all: OCR it, and leave any page that has text untouched. A scan whose
# pages each carry a publisher's stamp (IEEE's "Authorized licensed use limited to …", 118
# characters on every page of Xie & Beni 1991) would be skipped whole by --skip-text, so it is
# OCR'd with --redo-ocr, which keeps visible text and OCRs the image around it. --redo-ocr
# REPLACES an invisible OCR layer rather than stacking one; a file this module made is never
# offered to it again (md5 record and Producer).
MODE_EMPTY, MODE_STAMPED = "--skip-text", "--redo-ocr"
FORBIDDEN = ("--force-ocr", "--deskew", "--clean", "--clean-final", "--rotate-pages")
MODE_GARBLED = "--force-ocr"   # garbled layers only: see THE ONE EXCEPTION above
TIMEOUT = 1800
RECORDS = pdfs.CACHE_ROOT / "ocr"
BACKUPS = pdfs.CACHE_ROOT / "ocr_originals"


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


# ── what a file holds ───────────────────────────────────────────────────────────

def page_text_lengths(path: Path) -> list[int]:
    """Characters of text on each page, not counting a line that recurs on most pages (a
    publisher's download stamp or watermark), so a stamped scan still reads as a scan."""
    import fitz
    from collections import Counter
    with fitz.open(path) as doc:
        pages = [[" ".join(ln.split()) for ln in (p.get_text() or "").splitlines() if ln.strip()] for p in doc]
    if not pages:
        return []
    seen = Counter(ln for lines in pages for ln in set(lines))
    stamp = {ln for ln, n in seen.items() if len(pages) >= 3 and n / len(pages) >= STAMP_SHARE}
    return [len("".join("".join(ln for ln in lines if ln not in stamp).split())) for lines in pages]


def has_any_text(path: Path) -> bool:
    import fitz
    with fitz.open(path) as doc:
        return any((p.get_text() or "").strip() for p in doc)


def word_share(path: Path) -> float:
    """The share of the text's tokens that are plain words. A font with no map from glyphs to
    letters renders perfectly and extracts as symbols (Tibshirani, Walther & Hastie 2001)."""
    import fitz
    with fitz.open(path) as doc:
        return text_word_share(" ".join(p.get_text() or "" for p in doc))


def text_word_share(text: str) -> float:
    import re
    toks = (text or "").split()
    words = [w for w in toks if re.fullmatch(r"[A-Za-z][a-z]{2,}[.,;:]?", w)]
    return len(words) / len(toks) if toks else 0.0


def needs_ocr(lengths: list[int]) -> bool:
    """More than half the pages have (almost) no text. Page by page, so a JSTOR scan with a
    text cover page over image-only pages still counts as a scan."""
    return bool(lengths) and sum(n < PAGE_MIN_CHARS for n in lengths) / len(lengths) > NEEDS_SHARE


def producer(path: Path) -> str:
    import fitz
    with fitz.open(path) as doc:
        meta = doc.metadata or {}
    return f"{meta.get('producer') or ''} {meta.get('creator') or ''}".strip()


def fingerprint(path: Path) -> list[dict]:
    """Per page: its size, the hashes of the images it draws (decoded, so a lossless change of
    compression does not count and a lossy one does), and how many annotations it has."""
    import fitz
    out = []
    with fitz.open(path) as doc:
        for p in doc:
            imgs = []
            for img in p.get_images(full=True):
                try:
                    h = hashlib.sha1(doc.xref_stream(img[0]) or b"")
                    h.update(repr(img[2:6]).encode())          # width, height, depth, colour space
                    imgs.append(h.hexdigest())
                except Exception:  # noqa: BLE001
                    imgs.append("unreadable")
            out.append({"box": [round(v, 1) for v in p.rect], "images": sorted(imgs),
                        "annots": len(list(p.annots() or []))})
    return out


def only_added(before: list[dict], after: list[dict]) -> list[str]:
    """What the OCR'd file changed besides its text, or [] when it changed nothing else."""
    if len(before) != len(after):
        return [f"{len(before)} pages became {len(after)}"]
    out = []
    for i, (a, b) in enumerate(zip(before, after), 1):
        if a["box"] != b["box"]:
            out.append(f"p.{i}: page size changed")
        if a["images"] != b["images"]:
            out.append(f"p.{i}: an image changed")
        if a["annots"] != b["annots"]:
            out.append(f"p.{i}: annotations changed")
    return out


# ── the OCR itself ──────────────────────────────────────────────────────────────

def pages_to_read(lengths: list[int]) -> list[int]:
    """The 1-based pages without text: the only ones offered to the OCR. A page with text, such
    as a repository's cover sheet, is passed through untouched. Zahra & George 2002's cover
    draws a logo at 2,880 dpi, and --redo-ocr on it tried to raster an 825-megapixel page."""
    return [i + 1 for i, n in enumerate(lengths) if n < PAGE_MIN_CHARS]


def run_ocrmypdf(src: Path, dst: Path) -> None:
    mode = MODE_STAMPED if has_any_text(src) else MODE_EMPTY
    lengths = page_text_lengths(src)
    todo = pages_to_read(lengths)
    only = ["--pages", ",".join(map(str, todo))] if todo and len(todo) < len(lengths) else []
    args = ["ocrmypdf", *OCR_ARGS, mode, *only, str(src), str(dst)]
    assert not set(args) & set(FORBIDDEN)
    r = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT)
    if r.returncode != 0:
        raise RuntimeError(f"ocrmypdf exit {r.returncode}: {(r.stderr or '').strip()[-300:]}")


def run_ocrmypdf_force(src: Path, dst: Path) -> None:
    """A text layer that is garbage as a whole: every page re-rendered and read again."""
    args = ["ocrmypdf", *OCR_ARGS, MODE_GARBLED, str(src), str(dst)]
    assert not set(args) & (set(FORBIDDEN) - {MODE_GARBLED})
    r = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT)
    if r.returncode != 0:
        raise RuntimeError(f"ocrmypdf exit {r.returncode}: {(r.stderr or '').strip()[-300:]}")


def pages_kept(before: list[dict], after: list[dict]) -> list[str]:
    """For a forced OCR, whose images change by design: the same pages, sizes and annotations."""
    return only_added([{**p, "images": []} for p in before], [{**p, "images": []} for p in after])


def available() -> bool:
    return shutil.which("ocrmypdf") is not None


def _record_fp(att_key: str) -> Path:
    return RECORDS / f"{att_key}.json"


def load_record(att_key: str) -> dict:
    try:
        return json.loads(_record_fp(att_key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_record(att_key: str, rec: dict) -> None:
    RECORDS.mkdir(parents=True, exist_ok=True)
    _record_fp(att_key).write_text(json.dumps(rec, indent=1), encoding="utf-8")


def process(zc, att: dict, *, ocr=run_ocrmypdf, force=run_ocrmypdf_force, label: str = "") -> str:
    """Check one Zotero PDF attachment and, if it is a scan, replace it with the OCR'd file.

    Returns what happened: known (this md5 was seen before), text (has a text layer), garbled
    (a text layer of symbols whose forced OCR still read as no words: not uploaded),
    forced (a garbled text layer replaced by a forced OCR), already (ocrmypdf made it), replaced, thin (OCR found little text: not uploaded),
    refused (the OCR changed more than text: not uploaded), failed (download, OCR or upload)."""
    key, cur = att["key"], att.get("md5") or ""
    rec = load_record(key)
    v, verdict = rec.get("v") or 1, rec.get("verdict")
    current = (v == CHECK_VERSION or verdict in ("replaced", "forced", "already")
               or (verdict == "text" and v >= TEXT_SINCE))
    if cur and cur in (rec.get("seen") or []) and current:
        return "known"
    data = zc.fetch_attachment(key)
    if not data or len(data) <= 2048:
        return "failed"
    seen = sorted(set(rec.get("seen") or []) | {cur or md5(data)})

    def done(verdict: str, **kw) -> str:
        old = {k: x for k, x in rec.items() if k != "why"}       # a past failure's reason is not this one's
        save_record(key, {**old, "v": CHECK_VERSION, "seen": sorted(set(seen) | set(kw.pop("also", []))),
                          "verdict": verdict,
                          "when": time.strftime("%Y-%m-%d %H:%M"), **kw})
        return verdict

    with tempfile.TemporaryDirectory(prefix="rh_ocr_") as td:
        src, dst = Path(td) / "in.pdf", Path(td) / "out.pdf"
        src.write_bytes(data)
        try:
            if "ocrmypdf" in producer(src).lower():
                return done("already")
            forced = False
            if not needs_ocr(page_text_lengths(src)):
                share = word_share(src)
                if share >= WORD_SHARE_MIN:
                    return done("text")
                forced = True                       # garbage as a whole: THE ONE EXCEPTION
            before = fingerprint(src)
            (force if forced else ocr)(src, dst)
            problems = (pages_kept if forced else only_added)(before, fingerprint(dst))
        except Exception as e:  # noqa: BLE001
            return done("failed", why=f"{type(e).__name__}: {e}"[:300])
        if problems:
            return done("refused", why="; ".join(problems[:5]))
        if needs_ocr(page_text_lengths(dst)):
            return done("thin", why="OCR found little text")
        if forced and (after := word_share(dst)) < WORD_SHARE_MIN:
            return done("garbled", why=f"text layer is {share:.0%} words and a forced OCR read "
                                       f"{after:.0%}: fetch another copy")
        new = dst.read_bytes()
        BACKUPS.mkdir(parents=True, exist_ok=True)
        (BACKUPS / f"{key}_{cur or md5(data)}.pdf").write_bytes(data)
        try:
            zc.replace_attachment_file(key, new, filename=att.get("filename") or f"{key}.pdf", old_md5=cur)
        except Exception as e:  # noqa: BLE001
            # not marked seen: a failed upload is tried again at the next collect
            save_record(key, {**rec, "verdict": "failed", "why": f"upload: {type(e).__name__}: {e}"[:300],
                              "when": time.strftime("%Y-%m-%d %H:%M")})
            return "failed"
        if forced:
            return done("forced", why=f"text layer was {share:.0%} words; every page re-rendered and OCR'd",
                        produced=md5(new), also=[md5(new)], original_backup=str(BACKUPS))
        return done("replaced", produced=md5(new), also=[md5(new)], original_backup=str(BACKUPS))


def sweep(zc, item_keys: list[str], *, ocr=run_ocrmypdf, force=run_ocrmypdf_force, say=print) -> dict:
    """Every item's PDF, checked once per Zotero md5; scans OCR'd and replaced in Zotero."""
    counts: dict[str, int] = {}
    for ik in item_keys:
        try:
            att = zc.pdf_attachment(ik)
        except Exception:  # noqa: BLE001
            att = None
        if not att:
            continue
        t0 = time.monotonic()
        v = process(zc, att, ocr=ocr, force=force)
        counts[v] = counts.get(v, 0) + 1
        if v not in ("known", "text", "already"):           # forced and garbled are named
            why = load_record(att["key"]).get("why")
            say(f"    [ocr] {ik}: {v}{f' ({why})' if why else ''}, {time.monotonic() - t0:.0f}s")
    return counts

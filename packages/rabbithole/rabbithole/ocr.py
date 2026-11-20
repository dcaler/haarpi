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
    and none of --deskew / --clean / --rotate-pages / --force-ocr / --redo-ocr (the last two
    would stack a second text layer over the first);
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
OCR_ARGS = ("--output-type", "pdf", "--optimize", "0", "--skip-text", "-l", "eng", "--quiet")
FORBIDDEN = ("--force-ocr", "--redo-ocr", "--deskew", "--clean", "--clean-final", "--rotate-pages")
TIMEOUT = 1800
RECORDS = pdfs.CACHE_ROOT / "ocr"
BACKUPS = pdfs.CACHE_ROOT / "ocr_originals"


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


# ── what a file holds ───────────────────────────────────────────────────────────

def page_text_lengths(path: Path) -> list[int]:
    import fitz
    with fitz.open(path) as doc:
        return [len("".join((p.get_text() or "").split())) for p in doc]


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

def run_ocrmypdf(src: Path, dst: Path) -> None:
    args = ["ocrmypdf", *OCR_ARGS, str(src), str(dst)]
    assert not set(args) & set(FORBIDDEN)
    r = subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT)
    if r.returncode != 0:
        raise RuntimeError(f"ocrmypdf exit {r.returncode}: {(r.stderr or '').strip()[-300:]}")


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


def process(zc, att: dict, *, ocr=run_ocrmypdf, label: str = "") -> str:
    """Check one Zotero PDF attachment and, if it is a scan, replace it with the OCR'd file.

    Returns what happened: known (this md5 was seen before), text (has a text layer),
    already (ocrmypdf made it), replaced, thin (OCR found little text: not uploaded),
    refused (the OCR changed more than text: not uploaded), failed (download, OCR or upload)."""
    key, cur = att["key"], att.get("md5") or ""
    rec = load_record(key)
    if cur and cur in (rec.get("seen") or []):
        return "known"
    data = zc.fetch_attachment(key)
    if not data or len(data) <= 2048:
        return "failed"
    seen = sorted(set(rec.get("seen") or []) | {cur or md5(data)})

    def done(verdict: str, **kw) -> str:
        save_record(key, {**rec, "seen": sorted(set(seen) | set(kw.pop("also", []))), "verdict": verdict,
                          "when": time.strftime("%Y-%m-%d %H:%M"), **kw})
        return verdict

    with tempfile.TemporaryDirectory(prefix="rh_ocr_") as td:
        src, dst = Path(td) / "in.pdf", Path(td) / "out.pdf"
        src.write_bytes(data)
        try:
            if "ocrmypdf" in producer(src).lower():
                return done("already")
            if not needs_ocr(page_text_lengths(src)):
                return done("text")
            before = fingerprint(src)
            ocr(src, dst)
            problems = only_added(before, fingerprint(dst))
        except Exception as e:  # noqa: BLE001
            return done("failed", why=f"{type(e).__name__}: {e}"[:300])
        if problems:
            return done("refused", why="; ".join(problems[:5]))
        if needs_ocr(page_text_lengths(dst)):
            return done("thin", why="OCR found little text")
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
        return done("replaced", produced=md5(new), also=[md5(new)], original_backup=str(BACKUPS))


def sweep(zc, item_keys: list[str], *, ocr=run_ocrmypdf, say=print) -> dict:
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
        v = process(zc, att, ocr=ocr)
        counts[v] = counts.get(v, 0) + 1
        if v not in ("known", "text", "already"):
            why = load_record(att["key"]).get("why")
            say(f"    [ocr] {ik}: {v}{f' ({why})' if why else ''}, {time.monotonic() - t0:.0f}s")
    return counts

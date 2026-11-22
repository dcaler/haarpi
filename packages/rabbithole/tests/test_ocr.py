"""OCR for scans, written back into Zotero, adding a text layer and nothing else (2026-11-20).

Scans are made here from rendered pages, so every test has a PDF with images and no text layer.
The real ocrmypdf is run once (when it is installed) to show its settings only add text.
"""
from __future__ import annotations

import hashlib

import fitz
import pytest

from rabbithole import ocr as O

WORDS = ("Resampling blocks of consecutive observations keeps the dependence within each block "
         "and so gives valid variance estimates for stationary series of moderate length. ")


@pytest.fixture(autouse=True)
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(O, "RECORDS", tmp_path / "rec")
    monkeypatch.setattr(O, "BACKUPS", tmp_path / "bak")


def make_scan(path, pages=3, cover_text=False):
    """A PDF whose pages are pictures of text: what a JSTOR scan is."""
    doc = fitz.open()
    for i in range(pages):
        pg = doc.new_page()
        if cover_text and i == 0:
            pg.insert_text((72, 72), "Institute of Mathematical Statistics is collaborating with JSTOR " * 3, fontsize=9)
        else:
            src = fitz.open()
            p = src.new_page()
            p.insert_textbox(fitz.Rect(50, 50, 545, 790), f"Section {i + 1}. " + _page_words(i + 1), fontsize=13)
            pg.insert_image(pg.rect, stream=p.get_pixmap(dpi=150).tobytes("png"))
    doc.save(path)
    return path


def add_text_layer(src, dst):
    """What a well-behaved OCR does: an invisible text layer over each image page."""
    doc = fitz.open(src)
    for i, pg in enumerate(doc):
        if len((pg.get_text() or "").strip()) < 100:
            pg.insert_textbox(pg.rect, f"Page {i} of the paper. " + _page_words(i), fontsize=11, render_mode=3)
    doc.save(dst)


def _page_words(i):
    """Each page its own text, as a real paper's is (text on every page is read as a stamp)."""
    w = WORDS.split()
    return " ".join(f"{x}{i}" if k % 3 == 0 else x for k, x in enumerate(w * 6))


def recompress(src, dst):
    """A bad OCR: the text is added but the page image is re-encoded."""
    doc = fitz.open(src)
    for i, pg in enumerate(doc):
        for img in pg.get_images(full=True):
            pix = fitz.Pixmap(doc, img[0])
            doc.update_stream(img[0], pix.tobytes("jpeg"))
        pg.insert_textbox(pg.rect, _page_words(i), fontsize=11, render_mode=3)
    doc.save(dst)


class FakeZotero:
    def __init__(self, data: bytes, fail_upload=False):
        self.data, self.uploads, self.fail = data, [], fail_upload

    def pdf_attachment(self, item_key):
        return {"key": f"A{item_key}", "md5": hashlib.md5(self.data).hexdigest(), "filename": "paper.pdf"}

    def fetch_attachment(self, key):
        return self.data

    def replace_attachment_file(self, key, data, *, filename, old_md5):
        if self.fail:
            raise RuntimeError("network")
        self.uploads.append((key, filename, old_md5))
        self.data = data


def test_a_scan_is_told_from_a_text_pdf_page_by_page(tmp_path):
    assert O.needs_ocr(O.page_text_lengths(make_scan(tmp_path / "s.pdf")))
    assert O.needs_ocr(O.page_text_lengths(make_scan(tmp_path / "c.pdf", pages=4, cover_text=True)))
    t = tmp_path / "t.pdf"
    add_text_layer(make_scan(tmp_path / "s2.pdf"), t)
    assert not O.needs_ocr(O.page_text_lengths(t))
    assert not O.needs_ocr([])


def test_the_comparison_catches_anything_but_added_text(tmp_path):
    s = make_scan(tmp_path / "s.pdf")
    good, bad = tmp_path / "g.pdf", tmp_path / "b.pdf"
    add_text_layer(s, good)
    recompress(s, bad)
    assert O.only_added(O.fingerprint(s), O.fingerprint(good)) == []
    assert any("image changed" in p for p in O.only_added(O.fingerprint(s), O.fingerprint(bad)))
    fewer = tmp_path / "f.pdf"
    d = fitz.open(s)
    d.delete_page(0)
    d.save(fewer)
    assert O.only_added(O.fingerprint(s), O.fingerprint(fewer)) == ["3 pages became 2"]


def test_a_scan_is_replaced_in_zotero_once_with_a_backup(tmp_path):
    z = FakeZotero(make_scan(tmp_path / "s.pdf").read_bytes())
    orig = z.data
    assert O.sweep(z, ["K1"], ocr=add_text_layer, say=lambda *_: None) == {"replaced": 1}
    assert z.uploads == [("AK1", "paper.pdf", hashlib.md5(orig).hexdigest())]
    assert (O.BACKUPS / f"AK1_{hashlib.md5(orig).hexdigest()}.pdf").read_bytes() == orig
    assert not O.needs_ocr(O.page_text_lengths(_write(tmp_path / "n.pdf", z.data)))
    # the file it produced is never looked at again, let alone OCR'd
    assert O.sweep(z, ["K1"], ocr=_never, say=lambda *_: None) == {"known": 1}
    assert len(z.uploads) == 1


def test_an_ocr_that_changes_more_than_text_is_refused_and_nothing_is_uploaded(tmp_path):
    z = FakeZotero(make_scan(tmp_path / "s.pdf").read_bytes())
    assert O.sweep(z, ["K1"], ocr=recompress, say=lambda *_: None) == {"refused": 1}
    assert z.uploads == [] and "image changed" in O.load_record("AK1")["why"]
    assert O.sweep(z, ["K1"], ocr=_never, say=lambda *_: None) == {"known": 1}      # logged once


def test_text_pdfs_ocrmypdf_files_and_thin_results_are_left_alone(tmp_path):
    t = tmp_path / "t.pdf"
    add_text_layer(make_scan(tmp_path / "s.pdf"), t)
    assert O.sweep(FakeZotero(t.read_bytes()), ["K1"], ocr=_never, say=lambda *_: None) == {"text": 1}
    d = fitz.open(make_scan(tmp_path / "s3.pdf"))
    d.set_metadata({"producer": "ocrmypdf 16.13.0"})
    d.save(tmp_path / "o.pdf")
    assert O.sweep(FakeZotero((tmp_path / "o.pdf").read_bytes()), ["K2"], ocr=_never,
                   say=lambda *_: None) == {"already": 1}
    z = FakeZotero(make_scan(tmp_path / "s4.pdf").read_bytes())
    assert O.sweep(z, ["K3"], ocr=lambda a, b: _write(b, a.read_bytes()), say=lambda *_: None) == {"thin": 1}
    assert z.uploads == []


def test_a_failed_upload_is_tried_again_next_time(tmp_path):
    z = FakeZotero(make_scan(tmp_path / "s.pdf").read_bytes(), fail_upload=True)
    assert O.sweep(z, ["K1"], ocr=add_text_layer, say=lambda *_: None) == {"failed": 1}
    z.fail = False
    assert O.sweep(z, ["K1"], ocr=add_text_layer, say=lambda *_: None) == {"replaced": 1}


def test_the_ocr_never_forces_and_never_cleans():
    assert not set(O.OCR_ARGS) & set(O.FORBIDDEN)
    assert O.MODE_EMPTY not in O.FORBIDDEN and O.MODE_STAMPED not in O.FORBIDDEN
    assert "pdf" in O.OCR_ARGS and "0" in O.OCR_ARGS


def test_a_scan_stamped_on_every_page_still_reads_as_a_scan(tmp_path):
    s = make_scan(tmp_path / "s.pdf", pages=4)
    d = fitz.open(s)
    for pg in d:
        pg.insert_text((20, 20), "Authorized licensed use limited to: CAMBRIDGE UNIV. Downloaded on November "
                                 "18,2026 at 08:44:46 UTC from IEEE Xplore. Restrictions apply.", fontsize=5)
    d.save(tmp_path / "st.pdf")
    assert O.needs_ocr(O.page_text_lengths(tmp_path / "st.pdf")) and O.has_any_text(tmp_path / "st.pdf")


def test_a_text_verdict_from_an_older_check_is_checked_again(tmp_path):
    z = FakeZotero(make_scan(tmp_path / "s.pdf").read_bytes())
    att = z.pdf_attachment("K1")
    O.save_record(att["key"], {"seen": [att["md5"]], "verdict": "text"})          # version 1, wrong
    assert O.sweep(z, ["K1"], ocr=add_text_layer, say=lambda *_: None) == {"replaced": 1}


@pytest.mark.skipif(not O.available(), reason="ocrmypdf not installed")
def test_the_real_ocrmypdf_with_these_settings_only_adds_text(tmp_path):
    s = make_scan(tmp_path / "s.pdf", pages=2, cover_text=False)
    out = tmp_path / "o.pdf"
    O.run_ocrmypdf(s, out)
    assert O.only_added(O.fingerprint(s), O.fingerprint(out)) == []
    assert not O.needs_ocr(O.page_text_lengths(out))
    assert "resampling" in fitz.open(out)[0].get_text().lower()


def test_zotero_replace_sends_the_old_md5_and_never_the_api_key_to_storage(monkeypatch):
    from rabbithole import zotero as Z
    sent = []

    class R:
        def __init__(self, code, js=None):
            self.status_code, self._js = code, js

        def json(self):
            return self._js

        def raise_for_status(self):
            pass

    class Client:
        def post(self, url, headers=None, data=None, **kw):
            sent.append(("api", url, dict(headers or {}), dict(data or {})))
            if "upload" in (data or {}):
                return R(204)
            return R(200, {"url": "https://storage.example/up", "contentType": "multipart/form-data; b=x",
                           "prefix": "P", "suffix": "S", "uploadKey": "UK"})

    def storage(url, content=None, headers=None, timeout=None):
        sent.append(("storage", url, dict(headers or {}), content))
        return R(201)

    monkeypatch.setattr(Z.httpx, "post", storage)
    zc = Z.ZoteroClient.__new__(Z.ZoteroClient)
    zc.prefix, zc._client = "https://api.zotero.org/users/1", Client()
    zc.replace_attachment_file("ATT", b"%PDF-new", filename="p.pdf", old_md5="OLD")
    auth, up, reg = sent
    assert auth[2]["If-Match"] == "OLD" and auth[3]["md5"] == hashlib.md5(b"%PDF-new").hexdigest()
    assert up[0] == "storage" and up[3] == b"P%PDF-newS" and "Zotero-API-Key" not in up[2]
    assert reg[3] == {"upload": "UK"} and reg[2]["If-Match"] == "OLD"


def _never(a, b):
    raise AssertionError("OCR'd a file it should have left alone")


def _write(path, data):
    path.write_bytes(data)
    return path


@pytest.mark.skipif(not O.available(), reason="ocrmypdf not installed")
def test_the_real_ocrmypdf_reads_a_stamped_scan_and_only_adds(tmp_path):
    s = make_scan(tmp_path / "s.pdf", pages=3)
    d = fitz.open(s)
    for pg in d:
        pg.insert_text((20, 20), "Authorized licensed use limited to: SOME UNIV. Restrictions apply.", fontsize=5)
    d.save(tmp_path / "st.pdf")
    out = tmp_path / "o.pdf"
    O.run_ocrmypdf(tmp_path / "st.pdf", out)
    assert O.only_added(O.fingerprint(tmp_path / "st.pdf"), O.fingerprint(out)) == []
    assert not O.needs_ocr(O.page_text_lengths(out))


def test_only_the_pages_without_text_are_offered_to_the_ocr(tmp_path, monkeypatch):
    s = make_scan(tmp_path / "s.pdf", pages=4, cover_text=True)
    ran = []

    class Done:
        returncode, stderr = 0, ""
    monkeypatch.setattr(O.subprocess, "run", lambda args, **k: ran.append(args) or Done())
    O.run_ocrmypdf(s, tmp_path / "o.pdf")
    args = ran[0]
    assert args[args.index("--pages") + 1] == "2,3,4"
    ran.clear()
    O.run_ocrmypdf(make_scan(tmp_path / "all.pdf", pages=3), tmp_path / "o2.pdf")
    assert "--pages" not in ran[0]                       # every page is a scan: no list needed


@pytest.mark.skipif(not O.available(), reason="ocrmypdf not installed")
def test_the_real_ocrmypdf_leaves_a_text_cover_page_alone(tmp_path):
    s = make_scan(tmp_path / "s.pdf", pages=3, cover_text=True)
    d = fitz.open(s)
    d[0].insert_image(fitz.Rect(500, 700, 505, 705), stream=fitz.open(make_scan(tmp_path / "x.pdf", pages=1))[0]
                      .get_pixmap(dpi=72).tobytes("png"))           # a logo at a huge effective dpi
    d.save(tmp_path / "c.pdf")
    out = tmp_path / "o.pdf"
    O.run_ocrmypdf(tmp_path / "c.pdf", out)
    assert O.only_added(O.fingerprint(tmp_path / "c.pdf"), O.fingerprint(out)) == []
    assert fitz.open(out)[0].get_text() == fitz.open(tmp_path / "c.pdf")[0].get_text()
    assert not O.needs_ocr(O.page_text_lengths(out))


def test_a_failure_from_an_older_check_is_tried_again_but_text_is_not(tmp_path):
    z = FakeZotero(make_scan(tmp_path / "s.pdf").read_bytes())
    att = z.pdf_attachment("K1")
    O.save_record(att["key"], {"v": O.CHECK_VERSION - 1, "seen": [att["md5"]], "verdict": "failed"})
    assert O.sweep(z, ["K1"], ocr=add_text_layer, say=lambda *_: None) == {"replaced": 1}
    t = FakeZotero(make_scan(tmp_path / "t.pdf").read_bytes())
    a2 = t.pdf_attachment("K2")
    O.save_record(a2["key"], {"v": O.TEXT_SINCE, "seen": [a2["md5"]], "verdict": "text"})
    assert O.sweep(t, ["K2"], ocr=_never, say=lambda *_: None) == {"known": 1}


def make_garbled(path, pages=3):
    """Pages that look like words (an image) over a text layer of symbols: a font with no
    glyph-to-letter map, as in Tibshirani, Walther & Hastie 2001."""
    sym = "#$%&'()*+,-./:;<=>?@[]^_{|}~"
    d = fitz.open(make_scan(path.with_suffix(".scan.pdf"), pages=pages))
    for i, pg in enumerate(d):
        junk = " ".join(sym[(k * 7 + i * 3) % len(sym)] + sym[(k * 5 + i) % len(sym)] + str(k % 10) for k in range(400))
        pg.insert_textbox(fitz.Rect(50, 50, 545, 790), junk, fontsize=10, render_mode=3)
    d.save(path)
    return path


def reocr(src, dst):
    """What a forced OCR does: every page re-rendered as an image, with a new text layer."""
    doc, out = fitz.open(src), fitz.open()
    for i, pg in enumerate(doc):
        np_ = out.new_page(width=pg.rect.width, height=pg.rect.height)
        np_.insert_image(np_.rect, stream=pg.get_pixmap(dpi=100).tobytes("png"))
        np_.insert_textbox(np_.rect, f"Page {i} of the paper. " + _page_words(i), fontsize=11, render_mode=3)
    out.save(dst)


def test_a_garbled_text_layer_is_force_ocred_and_replaced_with_a_backup(tmp_path):
    g = make_garbled(tmp_path / "g.pdf")
    assert O.word_share(g) < O.WORD_SHARE_MIN and not O.needs_ocr(O.page_text_lengths(g))
    z = FakeZotero(g.read_bytes())
    said = []
    assert O.sweep(z, ["K1"], ocr=_never, force=reocr, say=said.append) == {"forced": 1}
    assert len(z.uploads) == 1 and "re-rendered" in said[0]
    assert list((tmp_path / "bak").glob("*.pdf"))
    (tmp_path / "n.pdf").write_bytes(z.data)
    assert O.word_share(tmp_path / "n.pdf") > 0.5
    assert O.sweep(z, ["K1"], ocr=_never, force=_never, say=said.append) == {"known": 1}   # never twice


def test_a_forced_ocr_that_still_reads_as_symbols_is_not_uploaded(tmp_path):
    z = FakeZotero(make_garbled(tmp_path / "g.pdf").read_bytes())
    said = []
    copy = lambda src, dst: dst.write_bytes(src.read_bytes())               # noqa: E731
    assert O.sweep(z, ["K1"], ocr=_never, force=copy, say=said.append) == {"garbled": 1}
    assert z.uploads == [] and "fetch another copy" in said[0]


def test_a_forced_ocr_that_drops_a_page_is_refused(tmp_path):
    z = FakeZotero(make_garbled(tmp_path / "g.pdf").read_bytes())
    def short(src, dst):
        reocr(src, dst)
        d = fitz.open(dst); d.delete_page(0); d.saveIncr()
    assert O.sweep(z, ["K1"], ocr=_never, force=short, say=lambda *_: None) == {"refused": 1}
    assert z.uploads == []


def test_force_is_used_only_for_a_garbled_layer():
    assert O.MODE_GARBLED == "--force-ocr" and O.MODE_GARBLED in O.FORBIDDEN
    assert O.MODE_EMPTY != O.MODE_GARBLED and O.MODE_STAMPED != O.MODE_GARBLED


@pytest.mark.skipif(not O.available(), reason="ocrmypdf not installed")
def test_the_real_forced_ocr_turns_a_garbled_layer_into_words(tmp_path):
    g = make_garbled(tmp_path / "g.pdf", pages=1)
    out = tmp_path / "o.pdf"
    O.run_ocrmypdf_force(g, out)
    assert O.pages_kept(O.fingerprint(g), O.fingerprint(out)) == []
    assert O.word_share(out) >= O.WORD_SHARE_MIN
    assert "resampling" in fitz.open(out)[0].get_text().lower()

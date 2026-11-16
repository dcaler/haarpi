"""gather files library papers into the collection only if they made the curated list.

Pins the 2026-11-16 DigiPros methods gather (trundlr 1676, run 3): the Zotero reconcile ran
over the whole ranked pool (~4,400 papers) before the floor and target cut, so any library
item matching any pool paper was filed into the project collection, however low it ranked.
Seven marketing and propensity-score papers from other projects landed in DigiPros' methods
corpus. The same order had been in place since the initial release, for topic reviews too.
"""

from types import SimpleNamespace

from rabbithole import discover, zotero
from rabbithole.models import Author, Candidate


def _cand(title: str, relevance: float) -> Candidate:
    c = Candidate(title=title, authors=[Author(family="Smith", given="A.")], year=2000)
    c.relevance = relevance
    return c


def _item(key: str, title: str) -> dict:
    return {"key": key, "data": {"key": key, "title": title, "DOI": "",
                                 "creators": [{"lastName": "Smith"}], "date": "2000"}}


class _FakeZotero:
    def __init__(self, collection: list[dict], library: list[dict]):
        self._collection, self._library, self.filed = collection, library, []

    def collection_items(self, coll):
        return list(self._collection)

    def library_items(self):
        return list(self._library)

    def add_item_to_collection(self, item, coll):
        self.filed.append(item["key"])
        return True


def _run(monkeypatch, ranked, collection, library, target=2):
    fake = _FakeZotero(collection, library)
    monkeypatch.setattr(zotero, "ZoteroClient", lambda gc: fake)
    monkeypatch.setattr(zotero, "resolve_collection", lambda zc, cfg, create=False: "COLL")
    monkeypatch.setattr(zotero, "warn_similar", lambda zc, cfg, coll: None)
    monkeypatch.setattr(discover, "_pin_collection", lambda key: None)
    cfg = SimpleNamespace(ranking={"method": "llm"}, target_max=target)
    out = discover._curate(cfg, SimpleNamespace(), ranked, lambda m: None, use_zotero=True)
    return fake, out


def test_a_low_ranked_library_match_is_not_filed(monkeypatch):
    ranked = [_cand("Block bootstrap for dependent data", 9),
              _cand("The service revolution in marketing science", 2)]
    library = [_item("MKT", "The service revolution in marketing science")]
    fake, (shortlist, coll, already, filed, own) = _run(monkeypatch, ranked, [], library)
    assert fake.filed == []
    assert filed == 0 and "MKT" not in own
    assert [c.title for c in shortlist] == ["Block bootstrap for dependent data"]


def test_a_library_match_beyond_the_target_is_not_filed(monkeypatch):
    ranked = [_cand("Paper one", 9), _cand("Paper two", 8), _cand("Paper three", 7)]
    library = [_item("P3", "Paper three")]
    fake, (shortlist, _, _, filed, _) = _run(monkeypatch, ranked, [], library, target=2)
    assert fake.filed == [] and filed == 0
    assert [c.title for c in shortlist] == ["Paper one", "Paper two"]


def test_a_shortlisted_library_match_is_filed_and_not_listed(monkeypatch):
    ranked = [_cand("Paper one", 9), _cand("Paper two", 8)]
    library = [_item("P2", "Paper two")]
    fake, (shortlist, coll, _, filed, own) = _run(monkeypatch, ranked, [], library)
    assert fake.filed == ["P2"] and filed == 1 and own == {"P2"}
    assert coll == "COLL"
    assert [c.title for c in shortlist] == ["Paper one"]


def test_only_shortlisted_papers_count_as_already_held(monkeypatch):
    ranked = [_cand("Paper one", 9), _cand("Held but weak", 1)]
    collection = [_item("H", "Held but weak"), _item("P1", "Paper one")]
    fake, (shortlist, _, already, _, own) = _run(monkeypatch, ranked, collection, [])
    assert already == 1 and own == {"P1"}
    assert shortlist == []

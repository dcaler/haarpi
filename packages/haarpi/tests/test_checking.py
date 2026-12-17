"""The shared checker plumbing reads, caches and scores exactly as rabbitHole's proven copies do."""
from haarpi import checking as K
from rabbithole import canaries as RC
from rabbithole import ground as RG

REPLIES = [
    '{"a": 1, "b": [1, 2,],}',                                   # trailing commas
    '{"quote": "he said "no" to it", "ok": true}',               # a quotation mark inside
    '```json\n{"x": "y"}\n```',                                   # a fence
    'prose first {"k": "v"} then more',
    '{"broken": ',
    '',
]


def test_the_reader_matches_rabbitholes():
    for raw in REPLIES:
        assert K.first_object(raw) == RG._obj(raw)
        assert K.repair_json(raw) == RG._repair_json(raw)
    assert K.first_object(REPLIES[1])["quote"] == 'he said "no" to it'


def test_an_answer_is_asked_again_only_if_unread_by_an_older_reader():
    assert K.unread({}, "supported", 2)
    assert K.unread({"supported": "", "v": 1}, "supported", 2)
    assert not K.unread({"supported": "", "v": 2}, "supported", 2)      # read now: its own
    assert not K.unread({"supported": "no"}, "supported", 2)
    assert K.stamp({"a": 1}, 3) == {"a": 1, "v": 3}


def test_the_canary_maths_matches_rabbitholes():
    for k, n in [(0, 10), (2, 18), (6, 10), (0, 0)]:
        assert K.wilson(k, n) == RC.wilson(k, n)
    kinds = {f"c{i}": "number" for i in range(10)} | {f"d{i}": "direction" for i in range(18)}
    slipped = {f"c{i}" for i in range(6)} | {"d0", "d1"}
    assert K.slips(kinds, slipped) == RC.slips(kinds, slipped)

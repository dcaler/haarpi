"""The model table: catalog, ladders per role, windows per lane, and what is wrong with it."""
from haarpi import models as M

CFG = {
    "catalog": {"qwen3.6:27b": {"family": "qwen", "max_ctx": {"card": 32768, "cards": 65536}},
                "qwen3.8:27b": {"family": "qwen"},
                "gemma4:31b-it-q4_K_M": {"family": "gemma"}},
    "ladders": {"authoring": [{"model": "qwen3.6:27b", "lane": "cards", "think": True},
                              {"model": "gemma4:31b-it-q4_K_M", "lane": "cards", "think": True}],
                "samey": [{"model": "qwen3.6:27b"}, {"model": "qwen3.8:27b"}],
                "broken": [{"model": "nope:1b", "lane": "gpu0"}]},
}


def test_rungs_come_in_order_with_their_lane_and_reasoning():
    r = M.ladder("authoring", CFG)
    assert [(x.model, x.lane, x.think) for x in r] == [
        ("qwen3.6:27b", "cards", True), ("gemma4:31b-it-q4_K_M", "cards", True)]
    assert M.ladder("missing", CFG) == []
    assert M.ladder("samey", CFG)[0].lane == "card" and not M.ladder("samey", CFG)[0].think


def test_a_window_is_per_lane_and_absent_when_not_measured():
    assert M.max_ctx("qwen3.6:27b", "cards", CFG) == 65536
    assert M.max_ctx("qwen3.8:27b", "card", CFG) is None
    assert M.max_ctx("unknown", "card", CFG) is None


def test_problems_name_a_missing_model_a_bad_lane_and_a_ladder_that_never_changes_family():
    p = M.problems(CFG)
    assert any("nope:1b" in x and "not in [catalog]" in x for x in p)
    assert any("unknown lane 'gpu0'" in x for x in p)
    assert any("ladder samey" in x and "never changes family" in x for x in p)
    assert not any("authoring" in x for x in p)

"""A reply that runs out of window is caught, retried with more room, and never returned as
the answer; a reasoning call is sized for its reasoning (raster P0.T0, DigiPros, 2026-12-17:
two of three attempts were cut off mid-file in a window sized for prompt + 4k of output)."""
import pytest

from haarpi import brain


def test_a_reasoning_call_gets_room_for_its_reasoning():
    assert brain.reply_room(False) == brain.reply_room(None) == brain.OUTPUT_HEADROOM_TOKENS
    assert brain.reply_room(True) == brain.OUTPUT_HEADROOM_TOKENS + brain.REASONING_HEADROOM_TOKENS
    prompt = 5000 * brain.CHARS_PER_TOKEN                     # P0.T0's ~5k-token prompt
    assert brain.pick_num_ctx(prompt, brain.reply_room(False)) == 16384
    assert brain.pick_num_ctx(prompt, brain.reply_room(True)) == 32768


def test_a_full_window_is_an_overflow_whatever_the_server_says():
    assert brain.overflowed({"done_reason": "length"}, 16384)
    assert brain.overflowed({"done_reason": "stop", "prompt_eval_count": 4961,
                             "eval_count": 11423}, 16384)       # counts reach the window
    assert not brain.overflowed({"done_reason": "stop", "prompt_eval_count": 4949,
                                 "eval_count": 8902}, 16384)    # attempt 3: it fit


def _drive(monkeypatch, outcomes):
    sent = []

    def fake(host, model, payload, label, tool, timeout):
        sent.append(payload["options"]["num_ctx"])
        out = outcomes.pop(0)
        if out is None:
            raise brain.ContextOverflow(model, payload["options"]["num_ctx"], 5000, 11000, "half a fi")
        return out
    monkeypatch.setattr(brain, "_stream_once", fake)
    return sent


def test_a_cut_off_reply_is_retried_with_a_bigger_window_not_returned(monkeypatch):
    sent = _drive(monkeypatch, [None, "the whole answer"])
    got = brain.chat("http://x", "m", [{"role": "user", "content": "x" * 400}], num_ctx=8192)
    assert got == "the whole answer"
    assert sent == [8192, 16384]


def test_at_the_cap_the_overflow_reaches_the_caller(monkeypatch):
    sent = _drive(monkeypatch, [None, None])
    with pytest.raises(brain.ContextOverflow) as e:
        brain.chat("http://x", "m", [{"role": "user", "content": "x" * 400}],
                   num_ctx=brain.MAX_NUM_CTX // 2)
    assert sent == [brain.MAX_NUM_CTX // 2, brain.MAX_NUM_CTX]
    assert e.value.partial == "half a fi" and "context overflow" in str(e.value)


def test_retries_do_not_resend_an_overflow_at_the_same_size(monkeypatch):
    sent = _drive(monkeypatch, [None, "ok"])
    brain.chat("http://x", "m", [{"role": "user", "content": "x"}], num_ctx=4096, retries=3)
    assert sent == [4096, 8192]


def _http_400(body: bytes):
    import io
    import urllib.error
    return urllib.error.HTTPError("http://x/api/chat", 400, "Bad Request", {}, io.BytesIO(body))


def test_a_model_with_no_reasoning_is_asked_again_without_it(monkeypatch):
    """llama3.3 refused every raster Phase 0 request, which always asks for reasoning (review
    2335, 2026-12-19)."""
    sent = []

    def fake(host, model, payload, label, tool, timeout):
        sent.append("think" in payload)
        if payload.get("think"):
            raise _http_400(b'{"error":"\\"llama3.3:latest\\" does not support thinking"}')
        return "an answer"
    monkeypatch.setattr(brain, "_stream_once", fake)
    assert brain.chat("http://x", "llama3.3:latest", [{"role": "user", "content": "x"}], think=True) == "an answer"
    assert sent == [True, False]


def test_any_other_bad_request_is_not_hidden(monkeypatch):
    def fake(host, model, payload, label, tool, timeout):
        raise _http_400(b'{"error":"invalid options"}')
    monkeypatch.setattr(brain, "_stream_once", fake)
    with pytest.raises(Exception):
        brain.chat("http://x", "m", [{"role": "user", "content": "x"}], think=True)

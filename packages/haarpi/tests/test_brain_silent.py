"""A reply with reasoning but no answer is followed by a turn asking for the answer, and reasoning
past a cap is stopped (raster B3, review 2363, 2026-12-22: 5 of qwen3.8's 25 attempts came back
empty after ~13k tokens of reasoning; gemma4 reasoned until every window filled)."""
import io
import json

from haarpi import brain


def _fake(monkeypatch, replies):
    calls = []

    def fake(host, model, payload, label, tool, timeout, think_cap=None):
        calls.append({"messages": payload["messages"], "think": payload.get("think"),
                      "think_cap": think_cap, "label": label})
        return replies.pop(0)
    monkeypatch.setattr(brain, "_stream_once", fake)
    return calls


def test_an_empty_reply_after_reasoning_is_asked_for_its_answer(monkeypatch):
    calls = _fake(monkeypatch, [brain.Reply.of("", "plan: write test_a and test_b"),
                                brain.Reply.of("=== FILE: a ===")])
    got = brain.chat("http://x", "m", [{"role": "user", "content": "task"}], think=True,
                     answer_when_silent=True)
    assert got == "=== FILE: a ===" and got.answered_after == "reasoned but wrote no answer"
    assert len(calls) == 2 and calls[1]["think"] is False
    assert "plan: write test_a and test_b" in calls[1]["messages"][-1]["content"]
    assert calls[1]["messages"][0]["content"] == "task"          # the task itself is kept


def test_off_by_default_and_never_when_there_is_text(monkeypatch):
    calls = _fake(monkeypatch, [brain.Reply.of("", "thoughts")])
    assert brain.chat("http://x", "m", [{"role": "user", "content": "t"}], think=True) == ""
    calls = _fake(monkeypatch, [brain.Reply.of("answer", "thoughts")])
    assert brain.chat("http://x", "m", [{"role": "user", "content": "t"}], think=True,
                      answer_when_silent=True) == "answer"
    assert len(calls) == 1


def test_only_the_tail_of_long_reasoning_is_shown(monkeypatch):
    long = "x" * (brain.SILENT_REASONING_TAIL_CHARS + 5000) + "THE END"
    calls = _fake(monkeypatch, [brain.Reply.of("", long), brain.Reply.of("ok")])
    brain.chat("http://x", "m", [{"role": "user", "content": "t"}], think=True, answer_when_silent=True)
    shown = calls[1]["messages"][-1]["content"]
    assert "THE END" in shown and len(shown) < brain.SILENT_REASONING_TAIL_CHARS + 500


def test_reasoning_past_the_cap_is_stopped(monkeypatch):
    lines = [json.dumps({"message": {"thinking": "t" * 400, "content": ""}}) for _ in range(10)]
    lines.append(json.dumps({"message": {"content": "late"}, "done": True}))

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(brain.urllib.request, "urlopen",
                        lambda req, timeout=None: Resp("\n".join(lines).encode()))
    r = brain._stream_once("http://x", "m", {"options": {"num_ctx": 8192}}, "L", "haarpi", 10,
                           think_cap=1000)
    assert r == "" and r.capped and len(r.thinking) == 1200
    r = brain._stream_once("http://x", "m", {"options": {"num_ctx": 8192}}, "L", "haarpi", 10)
    assert r == "late" and not r.capped and len(r.thinking) == 4000

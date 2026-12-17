"""The plumbing every model checker needs, whatever it judges (user, 2026-12-17).

The JUDGING is each agent's own: rabbitHole asks whether a passage says a claim, raster will
ask whether a frozen test can be passed by a correct implementation. Prompts, planted faults
and what a failure means differ per task. What does not differ lives here:

  * reading a reply      — the first JSON object in it, after repairing the two slips that
                           make a whole reply invalid (a trailing comma, a stray quotation mark)
  * cached answers       — stamped with the reader's version, so a reader fix asks again only
                           the answers the old reader could not read
  * canary statistics    — how often a planted fault slipped past the checkers, its 95%
                           interval, and whether that holds the release

These began in rabbitHole's claim grounding (ground.py, canaries.py), where they were proved.
rabbitHole keeps its own copies for now; moving it onto these waits for a bench showing its
verdicts do not change.
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter

HOLD_RATE = 0.10          # a kind holds the release when even its interval's low end is above this


# ── reading a reply ──────────────────────────────────────────────────────────

def repair_json(text: str) -> str:
    """Repair the two slips that make a model's whole reply invalid JSON:

      a comma just before a closing ] or }
      a quotation mark inside a string (copied from a source, or a code literal)

    A quotation mark inside a string ends it only when what follows can follow a string: a
    colon, a closing bracket, the end, or a comma and then the start of another value. Any
    other is escaped. Valid JSON comes through unchanged."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                out.append(ch + text[i + 1])
                i += 2
                continue
            if ch == '"':
                if _ends_string(text, i + 1):
                    in_str = False
                    out.append(ch)
                else:
                    out.append('\\"')
            else:
                out.append(ch)
        elif ch == '"':
            in_str = True
            out.append(ch)
        elif ch == ",":
            j = _skip_space(text, i + 1)
            if j < n and text[j] not in "]}":
                out.append(ch)
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _skip_space(text: str, j: int) -> int:
    while j < len(text) and text[j] in " \t\r\n":
        j += 1
    return j


def _ends_string(text: str, j: int) -> bool:
    j = _skip_space(text, j)
    if j >= len(text) or text[j] in ":]}":
        return True
    if text[j] != ",":
        return False
    k = _skip_space(text, j + 1)
    return k >= len(text) or text[k] in '"{[]}-0123456789tfn'


def first_object(raw: str) -> dict:
    """The reply's first complete JSON object (code fences dropped, slips repaired), or {}."""
    text = repair_json(re.sub(r"```(?:json)?", "", raw or ""))
    dec, i = json.JSONDecoder(), 0
    while (i := text.find("{", i)) != -1:
        try:
            v, _ = dec.raw_decode(text, i)
            if isinstance(v, dict):
                return v
        except json.JSONDecodeError:
            pass
        i += 1
    return {}


# ── cached answers ───────────────────────────────────────────────────────────

def stamp(form: dict, version: int) -> dict:
    """An answer as cached: marked with the version of the reader that read it."""
    return {**form, "v": version}


def unread(form: dict | None, field: str, version: int) -> bool:
    """Should this cached answer be asked again? Only if the reader got nothing from it (its
    key field is empty) AND it was read by an older reader. A model's own non-answer, read by
    the current reader, is an answer, and is never asked again."""
    got = str((form or {}).get(field) or "").strip()
    return not got and (form or {}).get("v") != version


# ── canary statistics ────────────────────────────────────────────────────────

def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """The 95% interval for a rate of k in n."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def slips(kinds: dict[str, str], slipped: set[str], hold_rate: float = HOLD_RATE) -> dict[str, dict]:
    """Per kind of planted fault: how many were planted, how many got past every checker, the
    interval, and whether the kind holds the release. `kinds` maps canary id -> kind."""
    out = {}
    for kind, n in sorted(Counter(kinds.values()).items()):
        k = sum(1 for cid, kd in kinds.items() if kd == kind and cid in slipped)
        lo, hi = wilson(k, n)
        out[kind] = {"planted": n, "slipped": k, "low": round(lo, 3), "high": round(hi, 3),
                     "holds": lo > hold_rate}
    return out

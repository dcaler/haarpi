"""The offline brain: every programmatic LLM call in the pipeline goes through here.

Offline-first is a defining HAARPi goal — this module speaks only to a local
Ollama over stdlib HTTP. No cloud SDK is imported here, ever; a tool that
offers a cloud escape hatch (rabbitHole's optional Claude coordinator) keeps it
in its own binding.

Two surfaces:

  * chat()  — one streaming /api/chat call (ported from raster's generation:
    per-chunk timeout, heartbeat, first-token latency, tri-state think).
  * Brain   — the coordinator/worker roles layer (ported from the
    rabbitHole/raconteur generation) plus local embeddings.

Context policy, both lessons kept:
  * num_ctx omitted  -> pick_num_ctx() sizes the window to the prompt (the KV
    cache is LINEAR in the window, so the window — not the model size — usually
    decides whether a model fits VRAM), warning loudly at the cap.
  * num_ctx explicit -> honored exactly, with the invisible-truncation warning:
    Ollama silently discards the head of an over-length prompt, so a synthesis
    of 84 sources can silently become a synthesis of the last 45.

Retry policy, both philosophies kept: the transport default is retries=0 —
for expensive build tasks the right retry re-composes the prompt at the task
level rather than resending it blind. The Brain role methods pass retries=3,
the judgement-call default the litreview/paper loops have always used.

An outage is not a failure of the request, so it spends no retry. oddjob's GPU
watchdog stops ollama outright when a card reaches 82 °C and restarts it only
once every card is back under 70 °C — five minutes and more of refused
connections, or a stream cut off mid-answer. A call that meets one waits for
/api/version to answer and resends the same request (ride_out_outage). Only an
unreachable server counts: an HTTP error, an {"error": …} object or a read
timeout from a running ollama is an answer about the request, and keeps the
retry policy above exactly.

Startup checks (ensure_ollama) wait the same way, instead of failing a task that
the runner happened to start during a stop. When to resume is the watchdog's
call: ollama answering is the signal, and HAARPi keeps no temperature rule of
its own.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .runlog import fmt_secs, log


def _env_int(name: str, default: int) -> int:
    """HAARPI_<NAME>, falling back to RASTER_<NAME> (transition compat with the
    standalone installs on the runner box), then the default."""
    for prefix in ("HAARPI_", "RASTER_"):
        v = os.environ.get(prefix + name)
        if v:
            return int(v)
    return default


DEFAULT_OLLAMA_URL = "http://localhost:11434"


def ollama_url(ollama_cfg: dict | None = None) -> str:
    """Where this process's model calls go: `OLLAMA_URL` first, then the config's
    `ollama.url`, then localhost. A runner lane in the GPU pool sets `OLLAMA_URL` to its own
    card's server, so every agent must read it — rabbitHole, raconteur and raster always did;
    the planner and razzle read only the config, and would have sent every lane's model calls
    to one server."""
    return (os.environ.get("OLLAMA_URL")
            or (ollama_cfg or {}).get("url")
            or DEFAULT_OLLAMA_URL)


OLLAMA_TIMEOUT = _env_int("OLLAMA_TIMEOUT", 1800)   # per-chunk read gap, not total
KEEPALIVE = os.environ.get("HAARPI_KEEPALIVE") or os.environ.get("RASTER_KEEPALIVE") or "30m"
HEARTBEAT_SECS = 300

# Context-window sizing. The KV cache is LINEAR in the context window, not the
# parameter count — see pick_num_ctx.
CHARS_PER_TOKEN = _env_int("CHARS_PER_TOKEN", 4)
OUTPUT_HEADROOM_TOKENS = _env_int("OUTPUT_HEADROOM_TOKENS", 4096)
# Reasoning shares the window with the reply. raster's P0.T0 reasoned 23-31k chars (~6-8k
# tokens) before writing, in a window sized for prompt + 4k of output: two of its three
# attempts were cut off mid-file (DigiPros, 2026-12-17). A call with reasoning on gets this
# much more room.
REASONING_HEADROOM_TOKENS = _env_int("REASONING_HEADROOM_TOKENS", 12288)
MIN_NUM_CTX = _env_int("MIN_NUM_CTX", 4096)
MAX_NUM_CTX = _env_int("MAX_NUM_CTX", 32768)

_RETRY_BACKOFF_SECS = 5
_RESERVE_FRACTION = 0.35   # explicit-num_ctx budget: leave room for the answer

OUTAGE_POLL_SECS = 15
MAX_OUTAGES_PER_CALL = 6   # a server that keeps dying mid-call is not waited on forever


def outage_wait_secs() -> int:
    """How long one call waits for an unreachable ollama to come back. Read per call, so
    HAARPI_OLLAMA_OUTAGE_WAIT=0 in a runner's environment switches the wait off."""
    return _env_int("OLLAMA_OUTAGE_WAIT", 1800)


def ensure_ollama(url: str, tool: str = "haarpi") -> bool:
    """Startup check. A task the runner starts during a watchdog stop waits for ollama
    like any call would, instead of failing in its first second."""
    if wait_for_ollama(url, 0):
        return True
    wait = outage_wait_secs()
    if wait <= 0:
        return False
    log(f"  [ollama unreachable] at startup ({normalize_host(url)}) — waiting up to "
        f"{fmt_secs(wait)} for it to come back", tool)
    t0 = time.monotonic()
    if not wait_for_ollama(url, wait):
        log(f"  [ollama still unreachable] after {fmt_secs(time.monotonic() - t0)}", tool)
        return False
    log(f"  [ollama back] after {fmt_secs(time.monotonic() - t0)}", tool)
    return True


class Reply(str):
    """A reply's text, carrying the reasoning that came before it. `capped` is set when the
    reasoning was cut at the caller's cap before any output arrived; `answered_after` when the
    text came from a second turn asking for the answer (see chat's answer_when_silent)."""
    thinking: str = ""
    capped: bool = False
    answered_after: str = ""

    @classmethod
    def of(cls, text: str, thinking: str = "", capped: bool = False, answered_after: str = ""):
        r = cls(text)
        r.thinking, r.capped, r.answered_after = thinking, capped, answered_after
        return r


# The reasoning shown back when a model is asked for the answer it never wrote: its last part,
# where the plan it settled on is, sized to leave the window room for the answer.
SILENT_REASONING_TAIL_CHARS = _env_int("SILENT_REASONING_TAIL_CHARS", 24000)


class ContextOverflow(RuntimeError):
    """The reply ran out of window: Ollama stopped because prompt + reasoning + output filled
    num_ctx. What arrived is a fragment (a file cut off mid-way, a JSON object never closed),
    so it is never returned as if it were the answer. `chat` retries with a bigger window
    first; this reaches the caller only when even MAX_NUM_CTX could not hold it."""

    def __init__(self, model: str, num_ctx: int, prompt_tokens, output_tokens, partial: str):
        self.model, self.num_ctx = model, num_ctx
        self.prompt_tokens, self.output_tokens, self.partial = prompt_tokens, output_tokens, partial
        super().__init__(f"context overflow: {model} filled num_ctx={num_ctx} "
                         f"(prompt {prompt_tokens} + generated {output_tokens} tokens) "
                         f"before finishing; {len(partial)} output chars arrived")


class OllamaOutage(ConnectionError):
    """ollama stopped answering. Says nothing about the request, so the request is resent."""


def is_outage(e: BaseException) -> bool:
    """True when ollama was unreachable or dropped the connection, as opposed to answering.

    Timeouts are excluded: a read timeout is the per-chunk gap on a live server, and its
    handling stays with the retry policy."""
    if isinstance(e, urllib.error.HTTPError):
        return False                      # a running ollama answered with a status
    if isinstance(e, urllib.error.URLError):
        e = e.reason if isinstance(e.reason, BaseException) else e
        if isinstance(e, urllib.error.URLError):
            return False
    if isinstance(e, TimeoutError):
        return False
    return isinstance(e, (ConnectionError, http.client.HTTPException))


def wait_for_ollama(url: str, deadline_secs: float) -> bool:
    """Poll GET /api/version until ollama answers (True) or the deadline passes (False)."""
    probe = f"{normalize_host(url).rstrip('/')}/api/version"
    end = time.monotonic() + deadline_secs
    while True:
        try:
            with urllib.request.urlopen(probe, timeout=10) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001 — anything but an answer means still down
            pass
        left = end - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(OUTAGE_POLL_SECS, left))


def ride_out_outage(url: str, err: BaseException, outages: int, what: str,
                    tool: str = "haarpi") -> bool:
    """Wait out an ollama outage. True means ollama is back and the caller should resend
    the same request without counting it as a retry; False means fall through to the
    caller's ordinary failure handling (wait disabled, cap reached, or it never came back)."""
    wait = outage_wait_secs()
    if wait <= 0 or outages >= MAX_OUTAGES_PER_CALL:
        return False
    log(f"  [ollama unreachable] {what}: {err} — waiting up to {fmt_secs(wait)} for it "
        f"to come back (outage {outages + 1}/{MAX_OUTAGES_PER_CALL} for this call)", tool)
    t0 = time.monotonic()
    if wait_for_ollama(url, wait):
        log(f"  [ollama back] after {fmt_secs(time.monotonic() - t0)} — resending {what}", tool)
        return True
    log(f"  [ollama still unreachable] after {fmt_secs(time.monotonic() - t0)} — "
        f"giving up on {what}", tool)
    return False


def estimate_tokens(chars: int) -> int:
    """Cheap char->token estimate (ceil, ~4 chars/token). Deliberately rough — we only
    need the right power-of-two bucket for num_ctx, not an exact count."""
    return -(-max(chars, 0) // CHARS_PER_TOKEN)


def pick_num_ctx(prompt_chars: int, output_tokens: int = OUTPUT_HEADROOM_TOKENS) -> int:
    """Smallest power-of-two context window that holds the prompt PLUS room for the reply.

    The KV cache is LINEAR in this window (a key+value vector per layer per attention
    head for every token), so it can dwarf the model weights: an 8B model — ~5 GB of Q4
    weights — at a 32k default context needs ~32 GB of KV and spills layers to CPU on an
    8 GB card, collapsing generation to <1 tok/s. Size to NEED, round UP (a window
    smaller than prompt+output silently truncates), clamp to MAX_NUM_CTX. Hitting the
    clamp means the prompt itself overflows the budget — the caller logs loudly, never
    a silent truncation here."""
    need = estimate_tokens(prompt_chars) + max(output_tokens, 0)
    ctx = MIN_NUM_CTX
    while ctx < need and ctx < MAX_NUM_CTX:
        ctx *= 2
    return min(ctx, MAX_NUM_CTX)


def normalize_host(raw: str) -> str:
    """Coerce a bind-style host (e.g. '0.0.0.0:11434') into a usable client URL."""
    raw = (raw or "").strip().rstrip("/")
    if "://" not in raw:
        raw = "http://" + raw
    parts = urlsplit(raw)
    host = parts.hostname or "127.0.0.1"
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    port = parts.port or 11434
    return urlunsplit((parts.scheme or "http", f"{host}:{port}", parts.path, "", ""))


def reply_room(think) -> int:
    """Tokens a call must leave free for its reply: output, plus reasoning when it is on."""
    on = think not in (None, False) and str(think).lower() not in ("false", "0", "no", "")
    return OUTPUT_HEADROOM_TOKENS + (REASONING_HEADROOM_TOKENS if on else 0)


def overflowed(final: dict, num_ctx: int) -> bool:
    """Did generation stop because the window was full? Ollama says so in `done_reason`
    ("length"); a server that does not, or that shifts context instead, still shows it in its
    counts reaching the window."""
    if str(final.get("done_reason") or "").lower() == "length":
        return True
    used = (final.get("prompt_eval_count") or 0) + (final.get("eval_count") or 0)
    return bool(num_ctx) and used >= num_ctx - 8


def _fit_explicit_ctx(prompt_chars: int, num_ctx: int, model: str, tool: str) -> int:
    """The window an explicitly-sized call should actually use. GROWS to fit the prompt.

    Ollama's response to an over-length prompt is to silently discard the head — no
    error, no log. Evidence at the top of the prompt becomes invisible to the model.
    An explicit num_ctx is the caller's estimate of how big the prompt will be, and an
    estimate that turns out wrong is not a reason to throw away evidence: size to what
    arrived, exactly as the num_ctx=None path already does. Warning was not enough on
    its own — rabbitHole's audit warned on every one of 154 papers while judging each
    against a research question it could no longer see.

    Only when even the cap cannot hold the prompt is there nothing to do but say so."""
    est = prompt_chars // CHARS_PER_TOKEN
    budget = int(num_ctx * (1 - _RESERVE_FRACTION))
    if est <= budget:
        return num_ctx
    fitted = pick_num_ctx(prompt_chars)
    if fitted > num_ctx and est <= int(fitted * (1 - _RESERVE_FRACTION)):
        log(f"  prompt ~{est:,} tok does not fit num_ctx={num_ctx:,} — raising to "
            f"{fitted:,} so the head is not discarded", tool)
        return fitted
    num_ctx = max(num_ctx, fitted)
    budget = int(num_ctx * (1 - _RESERVE_FRACTION))
    caller = "?"
    try:  # name the call site — "which prompt is too big" is the only useful part
        import traceback
        for fr in reversed(traceback.extract_stack()[:-2]):
            if "brain.py" not in fr.filename and "site-packages" not in fr.filename:
                caller = f"{Path(fr.filename).name}:{fr.lineno} in {fr.name}()"
                break
    except Exception:  # noqa: BLE001
        pass
    print(f"  [WARN] prompt ~{est:,} tokens exceeds the {budget:,}-token budget of "
          f"num_ctx={num_ctx:,} ({model}). Ollama will DISCARD the beginning of this "
          f"prompt — evidence at the top will be invisible to the model. "
          f"Called from {caller}.", file=sys.stderr, flush=True)
    return num_ctx


def _stream_once(host: str, model: str, payload: dict, label: str, tool: str,
                 timeout: int, think_cap: int | None = None) -> str:
    req = urllib.request.Request(
        f"{host.rstrip('/')}/api/chat",
        data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json"},
    )
    chunks: list[str] = []
    thoughts: list[str] = []
    think_chars = 0
    capped = False
    start = last_beat = time.monotonic()
    first_content_at = None
    final: dict = {}
    num_ctx = (payload.get("options") or {}).get("num_ctx") or 0
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for line in resp:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            if obj.get("error"):
                raise RuntimeError(f"ollama error: {obj['error']}")
            msg = obj.get("message", {})
            piece = msg.get("content", "")
            thought = msg.get("thinking", "") or ""
            if thought:
                thoughts.append(thought)
                think_chars += len(thought)
            if piece and first_content_at is None:
                first_content_at = time.monotonic()
                log(f"  ollama {model}: first OUTPUT token after "
                    f"{fmt_secs(first_content_at - start)} "
                    f"(prompt eval + {think_chars} chars of reasoning)", tool)
            chunks.append(piece)
            now = time.monotonic()
            if now - last_beat >= HEARTBEAT_SECS:
                chars = sum(len(c) for c in chunks)
                phase = "thinking" if first_content_at is None else "writing"
                log(f"  ollama {model}: {phase}… {chars} output + {think_chars} "
                    f"reasoning chars in {fmt_secs(now - start)}", tool)
                last_beat = now
            if obj.get("done"):
                final = obj
                break
            if think_cap and first_content_at is None and think_chars > think_cap:
                # Closing the stream stops the generation; the caller asks for the answer.
                capped = True
                log(f"  ollama {model} {label}: reasoning passed the cap ({think_chars} > "
                    f"{think_cap} chars) with no output yet — stopping it", tool)
                break
    if capped:
        return Reply.of("", "".join(thoughts), capped=True)
    if not final:
        # a killed ollama can close the socket cleanly; what arrived is a fragment
        raise OllamaOutage(f"ollama stream ended before done "
                           f"({sum(len(c) for c in chunks)} chars received)")
    text = "".join(chunks)
    if overflowed(final, num_ctx):
        log(f"  ollama {model} {label}: CUT OFF — the window (num_ctx={num_ctx}) filled after "
            f"{final.get('prompt_eval_count')} prompt + {final.get('eval_count')} generated "
            f"tokens ({think_chars} reasoning chars, {len(text)} output chars)", tool)
        raise ContextOverflow(model, num_ctx, final.get("prompt_eval_count"),
                              final.get("eval_count"), text)
    dur = time.monotonic() - start
    n_tok = final.get("eval_count")
    tps = f"{n_tok / dur:.1f} tok/s" if n_tok and dur else "?"
    log(f"← ollama {model} {label}: done in {fmt_secs(dur)} — {len(text)} output chars, "
        f"{think_chars} reasoning chars, {n_tok or '?'} tokens ({tps})", tool)
    return Reply.of(text, "".join(thoughts))


def chat(host: str, model: str, messages: list, *, label: str = "",
         think: bool | None = None, num_ctx: int | None = None,
         temperature: float = 0.1, keep_alive: str | None = None,
         retries: int = 0, tool: str = "haarpi",
         timeout: int | None = None, think_cap: int | None = None,
         answer_when_silent: bool = False) -> str:
    """One streaming chat call. Streaming keeps the socket fed with tokens so the
    per-chunk timeout applies to the gap between chunks, not the whole (possibly
    long, cold) generation; a heartbeat keeps a long run visibly alive.

    think_cap stops reasoning that passes that many characters before any output.
    answer_when_silent: a reply with reasoning but no text (capped, or the model simply
    stopped) is followed by a second turn that shows the model the end of its reasoning and
    asks for the answer, with reasoning off. Starting over throws the reasoning away: raster
    B3 (review 2363, 2026-12-22) lost 5 of qwen3.8's 25 attempts to empty replies that ended
    normally after ~13k tokens of reasoning."""
    reply = _chat(host, model, messages, label=label, think=think, num_ctx=num_ctx,
                  temperature=temperature, keep_alive=keep_alive, retries=retries, tool=tool,
                  timeout=timeout, think_cap=think_cap)
    if not answer_when_silent or str(reply).strip() or not getattr(reply, "thinking", ""):
        return reply
    why = "passed the reasoning cap" if reply.capped else "reasoned but wrote no answer"
    tail = reply.thinking[-SILENT_REASONING_TAIL_CHARS:]
    log(f"  ollama {model} {label}: {why} — asking for the answer, showing it the last "
        f"{len(tail)} chars of its reasoning (reasoning off)", tool)
    follow = list(messages) + [{"role": "user", "content": (
        "You reasoned about the task above but have not written your answer yet. The last part of "
        "your reasoning was:\n<<<\n" + tail + "\n>>>\n\nWrite the answer now, in exactly the output "
        "format the task requires. Do not reason further.")}]
    answer = _chat(host, model, follow, label=f"{label} answer".strip(), think=False,
                   temperature=temperature, keep_alive=keep_alive, retries=retries, tool=tool,
                   timeout=timeout)
    return Reply.of(str(answer), reply.thinking, capped=reply.capped, answered_after=why)


def _chat(host: str, model: str, messages: list, *, label: str = "",
          think: bool | None = None, num_ctx: int | None = None,
          temperature: float = 0.1, keep_alive: str | None = None,
          retries: int = 0, tool: str = "haarpi",
          timeout: int | None = None, think_cap: int | None = None) -> str:
    host = normalize_host(host)
    timeout = timeout or OLLAMA_TIMEOUT
    prompt_chars = sum(len(m.get("content", "")) for m in messages)

    room = reply_room(think)
    if num_ctx is None:
        num_ctx = pick_num_ctx(prompt_chars, room)
        need = estimate_tokens(prompt_chars) + room
        if need > MAX_NUM_CTX:
            # the reply shares the window, so prompt+output must FIT or the context
            # silently truncates (mysterious quality drop, no error). Say so loudly.
            log(f"  WARNING: prompt+output (~{need} tok) exceeds the num_ctx cap "
                f"{MAX_NUM_CTX} — the window will TRUNCATE. Trim the prompt or raise "
                f"HAARPI_MAX_NUM_CTX if the card has the VRAM (KV cache is linear in "
                f"num_ctx).", tool)
    else:
        num_ctx = _fit_explicit_ctx(prompt_chars, num_ctx, model, tool)
        # The explicit path's reserve covers a plain reply; reasoning needs its own share.
        if (room > OUTPUT_HEADROOM_TOKENS and num_ctx < MAX_NUM_CTX
                and estimate_tokens(prompt_chars) + room > num_ctx):
            grown = pick_num_ctx(prompt_chars, room)
            if grown > num_ctx:
                log(f"  num_ctx={num_ctx} leaves too little room for the reply and its "
                    f"reasoning — raising to {grown}", tool)
                num_ctx = grown

    log(f"→ ollama {model} {label}: requesting (prompt {prompt_chars} chars "
        f"~{estimate_tokens(prompt_chars)} tok, num_ctx={num_ctx}), "
        f"per-chunk timeout {timeout}s …", tool)

    payload: dict = {
        "model": model,
        "messages": messages,
        "stream": True,
        "keep_alive": keep_alive or KEEPALIVE,
        "options": {"temperature": temperature, "num_ctx": num_ctx},
    }
    if think is not None:                 # omit -> model default; set only to force off/on
        payload["think"] = think
        log(f"  ollama {model}: think={think}", tool)

    attempt = outages = 0
    while True:
        try:
            return _stream_once(host, model, payload, label, tool, timeout,
                                **({"think_cap": think_cap} if think_cap else {}))
        except ContextOverflow:
            # A cut-off reply is retried with MORE ROOM, never resent as it was: the same
            # window fills the same way. At the cap it goes to the caller, who must ask for
            # less (split the task) — more attempts cannot fix it.
            cur = payload["options"]["num_ctx"]
            if cur >= MAX_NUM_CTX:
                raise
            payload["options"]["num_ctx"] = min(cur * 2, MAX_NUM_CTX)
            log(f"  ollama {model}: retrying with num_ctx={payload['options']['num_ctx']}", tool)
            continue
        except urllib.error.HTTPError as e:
            # A model with no reasoning refuses a request that asks for it (HTTP 400, "does not
            # support thinking"). Raster asks for reasoning on every Phase 0 task, so llama3.3's
            # bake-off runs were refused in the first second, every request (review 2335,
            # 2026-12-19). Asking without it is the same request the model can answer.
            if e.code == 400 and payload.get("think") and _refuses_thinking(e):
                payload.pop("think")
                log(f"  ollama {model}: has no reasoning — asking again without think", tool)
                continue
            if is_outage(e) and ride_out_outage(host, e, outages, f"{model} {label}".strip(),
                                                tool):
                outages += 1
                continue
            attempt += 1
            if attempt > retries:
                raise
            log(f"  [retry {attempt}/{retries}] ollama {model}: {e}", tool)
            time.sleep(_RETRY_BACKOFF_SECS * attempt)
        except Exception as e:  # noqa: BLE001
            if is_outage(e) and ride_out_outage(host, e, outages, f"{model} {label}".strip(),
                                                tool):
                outages += 1
                continue
            attempt += 1
            if attempt > retries:
                raise
            log(f"  [retry {attempt}/{retries}] ollama {model}: {e}", tool)
            time.sleep(_RETRY_BACKOFF_SECS * attempt)


def _refuses_thinking(e) -> bool:
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return False
    return "think" in body.lower()


# ── the roles layer ──────────────────────────────────────────────────────────

class Brain:
    """coordinator/worker roles over chat(), plus local embeddings.

    * coordinator() — judgement-heavy, low-volume work (synthesis, planning).
    * worker()      — small, high-volume work (per-paper annotation, scoring).
    worker_map() runs many worker() calls concurrently (the swarm); real
    parallelism requires Ollama configured with OLLAMA_NUM_PARALLEL>=N.
    """

    def __init__(self, url: str, coordinator_model: str, worker_model: str, *,
                 embed_model: str = "",
                 coordinator_temperature: float = 0.2,
                 worker_temperature: float = 0.1,
                 worker_parallel: int = 1,
                 think: bool | None = None,
                 tool: str = "haarpi"):
        self.url = url
        self.coordinator_model = coordinator_model
        self.worker_model = worker_model
        self.embed_model = embed_model
        self.coordinator_temperature = coordinator_temperature
        self.worker_temperature = worker_temperature
        self.worker_parallel = max(1, int(worker_parallel))
        self.think = think
        self.tool = tool

    def _messages(self, prompt: str, system: str) -> list[dict]:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return messages

    def coordinator(self, prompt: str, system: str = "", num_ctx: int | None = 16384,
                    think: bool | None = None, retries: int = 3) -> str:
        return chat(self.url, self.coordinator_model, self._messages(prompt, system),
                    think=self.think if think is None else think, num_ctx=num_ctx,
                    temperature=self.coordinator_temperature, retries=retries,
                    tool=self.tool)

    def worker(self, prompt: str, system: str = "", num_ctx: int | None = 8192,
               think: bool | None = None, retries: int = 3) -> str:
        return chat(self.url, self.worker_model, self._messages(prompt, system),
                    think=self.think if think is None else think, num_ctx=num_ctx,
                    temperature=self.worker_temperature, retries=retries,
                    tool=self.tool)

    def worker_map(self, jobs: list[tuple[str, str]], num_ctx: int | None = 8192,
                   desc: str = "") -> list[str]:
        """Run worker() over (system, prompt) jobs concurrently. Order preserved;
        a failed job yields "" and never tanks the batch. If `desc` is given,
        print a live `desc: done/total` counter to stderr."""
        n = self.worker_parallel
        total = len(jobs)
        results: list[str] = [""] * total
        done = 0

        def _tick() -> None:
            if desc:
                print(f"\r  {desc}: {done}/{total}", end="", file=sys.stderr, flush=True)

        if n == 1:
            for i, (sysmsg, prompt) in enumerate(jobs):
                try:
                    results[i] = self.worker(prompt, sysmsg, num_ctx=num_ctx)
                except Exception as e:  # noqa: BLE001
                    print(f"  [warn] worker job {i} failed: {e}", file=sys.stderr)
                done += 1
                _tick()
        else:
            with ThreadPoolExecutor(max_workers=n) as pool:
                futs = {pool.submit(self.worker, prompt, sysmsg, num_ctx=num_ctx): i
                        for i, (sysmsg, prompt) in enumerate(jobs)}
                for fut in as_completed(futs):
                    i = futs[fut]
                    try:
                        results[i] = fut.result()
                    except Exception as e:  # noqa: BLE001
                        print(f"  [warn] worker job {i} failed: {e}", file=sys.stderr)
                    done += 1
                    _tick()
        if desc:
            print("", file=sys.stderr)
        return results

    # ── embeddings (always local) ────────────────────────────────────────
    def embed(self, text: str, max_chars: int = 1500) -> list[float]:
        if not text or not text.strip():
            raise ValueError("embed() called with empty text")
        limit = max(1, min(max_chars, len(text)))
        transient = 0  # retries for model-loading / network blips
        outages = 0    # waited out, not retried: embed_batch would store [] for a failure
        while True:
            body = json.dumps({"model": self.embed_model,
                               "prompt": text[:limit]}).encode()
            req = urllib.request.Request(
                f"{self.url.rstrip('/')}/api/embeddings", data=body, method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    return json.loads(resp.read())["embedding"]
            except urllib.error.HTTPError as e:
                detail = (e.read() or b"").decode(errors="replace").lower()
                if e.code == 500 and "context" in detail and "length" in detail and limit > 10:
                    limit //= 2          # input too long -> shrink and retry
                    continue
                if e.code >= 500 and transient < 4:
                    transient += 1        # model loading / transient -> back off and retry
                    time.sleep(3 * transient)
                    continue
                raise RuntimeError(f"embedding failed ({e.code}): {detail[:200]}") from None
            except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
                if is_outage(e) and ride_out_outage(self.url, e, outages,
                                                    f"embed {self.embed_model}", self.tool):
                    outages += 1
                    continue
                transient += 1
                if transient <= 4:
                    time.sleep(3 * transient)
                    continue
                raise RuntimeError(f"embedding network error: {e}") from e

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = [[] for _ in texts]
        with ThreadPoolExecutor(max_workers=self.worker_parallel) as pool:
            futs = {pool.submit(self.embed, t or " "): i for i, t in enumerate(texts)}
            for fut in futs:
                i = futs[fut]
                try:
                    out[i] = fut.result()
                except Exception:  # noqa: BLE001
                    out[i] = []  # unembeddable doc -> 0 similarity, never tanks the batch
        return out

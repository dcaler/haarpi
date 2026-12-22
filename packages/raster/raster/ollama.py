"""raster's brain binding — the shared offline transport (haarpi.brain), logged
as [raster]. RASTER_* env knobs are still honored (core falls back to them)."""

from haarpi import brain as _core
from haarpi.brain import (  # noqa: F401 — the tests and build path use these
    CHARS_PER_TOKEN,
    KEEPALIVE,
    MAX_NUM_CTX,
    MIN_NUM_CTX,
    OLLAMA_TIMEOUT,
    OUTPUT_HEADROOM_TOKENS,
    estimate_tokens,
    normalize_host,
    pick_num_ctx,
)


import os

# Reasoning past this many characters, with no output yet, is stopped and the model is asked for
# its answer (raster B3, review 2363: gemma4 reasoned until every window filled; qwen3.8's
# successful replies reasoned up to ~77k chars, 37k on average). 0 switches the cap off.
REASONING_CAP = int(os.environ.get("RASTER_REASONING_CAP", 60000))


def chat(host: str, model: str, messages: list, label: str = "",
         think: bool | None = None) -> str:
    # retries stay 0: raster's task layer re-composes the prompt on failure
    # rather than resending it blind (retry-loop context economics). A reply that reasoned but
    # wrote nothing is asked for its answer in the same conversation, not restarted.
    return _core.chat(host, model, messages, label=label, think=think,
                      temperature=0.1, tool="raster", think_cap=REASONING_CAP or None,
                      answer_when_silent=True)

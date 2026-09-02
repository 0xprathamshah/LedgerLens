"""Token accounting for the chunker (PROJECT.md §5.1).

Two cost models:
  * text  — `tiktoken` on the parsed Markdown.
  * vision — rendered page images. Image token cost is model-specific and not
    knowable up front, so we start from a DPI-derived estimate and then calibrate
    against the `prompt_tokens` the API actually reports. See `VisionCalibrator`.
"""

from __future__ import annotations

import functools
import math
import threading

import tiktoken

from app.core.config import settings

# `o200k_base` is the modern tokenizer family. We are counting for non-OpenAI
# models, so this is an approximation by design — hence the safety margin below.
_ENCODING_NAME = "o200k_base"

# Non-OpenAI tokenizers typically produce 5–15% more tokens for the same text.
# Over-estimating is safe (smaller chunks); under-estimating breaks the hard cap.
TEXT_SAFETY_MARGIN = 1.15


@functools.lru_cache(maxsize=1)
def _encoding() -> tiktoken.Encoding:
    return tiktoken.get_encoding(_ENCODING_NAME)


def count_text_tokens(text: str, *, apply_margin: bool = True) -> int:
    """Token count for a piece of Markdown, with the cross-tokenizer safety margin."""
    if not text:
        return 0
    raw = len(_encoding().encode(text, disallowed_special=()))
    return math.ceil(raw * TEXT_SAFETY_MARGIN) if apply_margin else raw


def estimate_image_tokens(width_px: int, height_px: int) -> int:
    """Estimate tokens for a rendered page image.

    Uses the widely-shared 32x32-patch heuristic that Gemini-class models follow:
    an image is tiled into patches, each patch costing roughly one token, with a
    floor for small images. Deliberately conservative — `VisionCalibrator` corrects
    this from real usage data as soon as the first call returns.
    """
    patches = math.ceil(width_px / 32) * math.ceil(height_px / 32)
    return max(258, patches)


class VisionCalibrator:
    """Running per-model average of *actual* image tokens per rendered page.

    Every completed vision call reports `prompt_tokens`. Subtracting the known text
    portion yields the true image cost; we keep an exponentially-weighted average so
    the chunker's estimate converges on reality within a handful of calls.
    """

    def __init__(self, alpha: float = 0.25) -> None:
        self._alpha = alpha
        self._per_model: dict[str, float] = {}
        self._lock = threading.Lock()

    def observe(self, model: str, *, image_count: int, actual_image_tokens: int) -> None:
        if image_count <= 0 or actual_image_tokens <= 0:
            return
        per_page = actual_image_tokens / image_count
        with self._lock:
            current = self._per_model.get(model)
            self._per_model[model] = (
                per_page if current is None else (1 - self._alpha) * current + self._alpha * per_page
            )

    def tokens_per_page(self, model: str, *, fallback: int) -> int:
        with self._lock:
            observed = self._per_model.get(model)
        # Round up: the hard cap is a ceiling, not a target.
        return math.ceil(observed) if observed else fallback

    def snapshot(self) -> dict[str, float]:
        with self._lock:
            return dict(self._per_model)


vision_calibrator = VisionCalibrator()


def content_budget() -> int:
    """Usable tokens for page content in a single call.

    hard cap − system prompt/schema overhead − continuation header. Configured
    explicitly rather than derived so it can be tuned without arithmetic surprises;
    `Settings` validates that it actually fits.
    """
    return min(
        settings.llm_content_budget_tokens,
        settings.llm_max_input_tokens - settings.llm_prompt_overhead_tokens,
    )


def continuation_budget() -> int:
    """Content budget for chunks 2..N, which also carry the context header."""
    return content_budget() - settings.llm_context_header_tokens

# Workflow: Chunking policy for LLM calls

**Objective:** get a document's content to the LLM without ever exceeding the token
cap, without ever splitting a page, and without invoking chunking machinery on
documents that do not need it.

This is a **policy document**, not a procedure — it is the contract that
`backend/app/llm/chunker.py` implements and `tests/unit/test_chunker.py` enforces.
Change this file and the tests together, never one alone.

## The three hard rules

1. **Never exceed 10,000 input tokens per call.** This is a ceiling, not a target.
2. **Chunks are page-atomic.** A chunk is a set of *whole, contiguous* pages. Never
   6.5 pages, never half a page's content.
3. **Chunking is conditional.** A 1–3 page invoice fits in one call and gets exactly
   one call. Packing engages only when the budget is genuinely exceeded.

## Budget arithmetic

```
LLM_MAX_INPUT_TOKENS                        10,000   hard cap
− system prompt + JSON schema + few-shot     1,200   LLM_PROMPT_OVERHEAD_TOKENS
− continuation context header (chunks 2..N)    300   LLM_CONTEXT_HEADER_TOKENS
──────────────────────────────────────────────────
= content budget                             8,000   LLM_CONTENT_BUDGET_TOKENS
```

Chunk 1 gets the full content budget. Chunks 2..N get `content − context header`,
because they also carry the vendor, invoice number, currency and table column
headers needed to parse a continuation table correctly.

`Settings` refuses to start if `content + overhead > cap`.

### Counting tokens
- **Agentic OCR path** — `tiktoken` on the page Markdown, multiplied by a **1.15
  safety margin**. We are counting for non-OpenAI models, so the count is an
  approximation; over-estimating costs a slightly smaller chunk, under-estimating
  breaches the hard cap.
- **LLM Vision path** — rendered page images cost tokens too. Start from the
  DPI-derived patch estimate, then calibrate against the `prompt_tokens` the API
  actually reports (`VisionCalibrator`). Expect ~2–4 pages per chunk in practice.

## Two problems, deliberately kept separate

A 200-page PDF is almost never one 200-page invoice. Do not conflate:

**(a) Segmentation — split the PDF into logical invoices.**
Runs first, on parsed Markdown. Deterministic pass over page headers/footers:
invoice-number changes, vendor-block changes, `Page 1 of N` resets, terminal
`TOTAL DUE` lines. Ambiguous boundaries get one cheap LLM pass over **page headers
only** — never full page bodies. Low confidence → Human Review with a page-range
editor, reason `SEGMENTATION_UNCERTAIN`.

**(b) Chunked extraction — one logical invoice still exceeds the budget.**
Typically a single invoice with a very long line-item table. Only then do we chunk.

## Decision tree (per logical invoice)

```
measure per-page token cost
        │
        ├─ total ≤ content budget ─────────▶ SINGLE CALL           ← the common case
        │
        ├─ total > content budget ─────────▶ greedy-pack contiguous
        │                                     whole pages into chunks
        │
        └─ one page alone > budget
                 ├─ re-parse that page leaner (tables only, strip repeated
                 │  headers/footers/boilerplate) and re-measure
                 └─ still over → Human Review, reason PAGE_TOO_LARGE
```

**Never truncate a page.** Truncation drops line items, and a dropped line item is
a wrong invoice total that reconciles against nothing. Escalating is always correct;
guessing never is.

Note that the budget only *shrinks* for later chunks, so deferring an oversized page
to a fresh chunk cannot rescue it. The planner checks this and flags rather than
looping.

## Merging chunk results

- **Chunk 1** returns header fields *and* its line items (`ExtractedInvoice`).
- **Chunks 2..N** return line items only (`ExtractedLineItemsOnly`), plus the
  invoice number and vendor they believe they are inside.
- Merge deterministically: concatenate line items in page order, dedupe on
  `(page_no, line_no, description, amount)`.
- **Cross-chunk agreement check** — a later chunk reporting a different invoice
  number or vendor means segmentation split the document wrongly. Route to Human
  Review with reason `CHUNK_CONFLICT`. Never silently overwrite.
- Totals from the final chunk win (that is where `TOTAL` normally sits). Validation
  (§8) then independently checks that merged line items sum to that total — so a
  merge bug cannot reach QuickBooks.
- Chunks of one invoice may run in parallel under a bounded semaphore. The merge
  itself is ordered and deterministic.

## The GL-coding call obeys the same budget

The Chart of Accounts can run to hundreds of rows. If COA + line items exceed the
budget: pre-filter the COA by trigram relevance to the line descriptions, cap at
~80 accounts, and **always** include the vendor's historical accounts and any
account the vendor defaults to. Dropping the correct account from the candidate
list guarantees a wrong answer.

## Verification

```powershell
pytest tests/unit/test_chunker.py -v
```

The suite asserts the invariants directly: no chunk over budget, every page assigned
exactly once, pages contiguous and ascending within a chunk, oversized pages flagged
rather than split, and small documents taking exactly one call.

## Related
- `backend/app/llm/chunker.py` — implementation
- `backend/app/llm/token_budget.py` — counting and vision calibration
- [PROJECT.md](../PROJECT.md) §5

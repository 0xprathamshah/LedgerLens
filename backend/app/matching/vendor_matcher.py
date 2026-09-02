"""Vendor matching (PROJECT.md §6).

    normalise ──▶ generate candidates ──▶ rescore ──▶ threshold + guardrails

Cheap SQL narrows the field (`pg_trgm` over an indexed `normalized_name`), then
RapidFuzz rescores the shortlist precisely in Python. Doing the precise scoring
in SQL would be slow; doing the shortlisting in Python would mean pulling every
vendor row on every invoice.

**The failure this module exists to prevent** is auto-matching `"AMZN Mktp US"`
to `"Amazon Web Services"`. Three defences, because a single threshold cannot
catch it — the two strings genuinely are similar, so a higher threshold either
still matches them or blocks every legitimate match too:

1. **Ambiguity rule.** If the top two candidates are within `0.05` of each other,
   force review no matter how high the absolute score. Being 0.95 confident in
   the wrong one of two near-identical vendors is the actual danger; a high score
   only tells you the *string* matched, not that the *vendor* did.
2. **Brand-family blocklist.** Curated known-distinct pairs under one brand that
   may never auto-match to each other.
3. **Learning loop.** Every human resolution writes a `vendor_alias`, so the same
   messy descriptor is an exact hit forever after and never gets fuzzy-matched
   again. The system gets quieter the more it is used.

Vendors are **never auto-created** (§6). A vendor that does not exist in
QuickBooks is a decision for a human, not a side effect of an invoice upload.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from enum import StrEnum

from rapidfuzz import fuzz
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.enums import ReviewReason
from app.db.models import Vendor, VendorAlias, VendorBrandGuard

log = get_logger(__name__)

CANDIDATE_LIMIT = 20
SUGGESTION_LIMIT = 5

# Minimum trigram similarity for a row to be worth rescoring. Low on purpose:
# pg_trgm is the cheap sieve, RapidFuzz is the judge.
TRIGRAM_FLOOR = 0.15

# Corporate form carries no identifying information — "Acme Inc" and "Acme LLC"
# are the same vendor renamed, and treating the suffix as signal makes every
# vendor look 80% similar to every other.
_LEGAL_SUFFIXES = {
    "INC", "INCORPORATED", "LLC", "LLP", "LP", "LTD", "LIMITED", "CORP",
    "CORPORATION", "CO", "COMPANY", "GMBH", "AG", "SA", "SAS", "BV", "NV",
    "PVT", "PRIVATE", "PTY", "PLC", "SRL", "SPA", "OY", "AB", "AS", "KK",
    "SDN", "BHD", "PTE",
}

# Payment-processor and card-statement noise. These prefixes describe *how* the
# charge arrived, not who was paid, and leaving them in wrecks the comparison.
_PROCESSOR_PATTERNS = [
    re.compile(r"^(SQ|TST|SP|PY|PP)\s*\*+\s*", re.IGNORECASE),
    re.compile(r"^PAYPAL\s*\*+\s*", re.IGNORECASE),
    re.compile(r"^(POS|ACH|EFT|CHK|DEBIT|CREDIT)\s+(DEBIT|CREDIT|PAYMENT|PURCHASE)\s*", re.IGNORECASE),
    re.compile(r"^(VISA|MASTERCARD|AMEX)\s+(PURCHASE|PAYMENT)\s*", re.IGNORECASE),
    re.compile(r"^VENMO\s*\*+\s*", re.IGNORECASE),
    re.compile(r"^STRIPE\s*\*+\s*", re.IGNORECASE),
]

# Brand descriptors that are abbreviated on statements. These are *canonicalised,
# not deleted*: stripping "AMZN Mktp" from "AMZN Mktp US*2K4LM90" leaves
# "US 2K4LM90", which has thrown away the one piece of identity that mattered.
# Expanding it instead gives the brand guard two distinguishable strings —
# "AMAZON MARKETPLACE" and "AMAZON WEB SERVICES" — which is the whole point.
_BRAND_CANONICAL = [
    (re.compile(r"\bAMZN\s+MKTP\b", re.IGNORECASE), "AMAZON MARKETPLACE"),
    (re.compile(r"\bAMAZON\s+MKTPL?[A-Z]*\b", re.IGNORECASE), "AMAZON MARKETPLACE"),
    (re.compile(r"\bAMZN\s+DIGITAL\b", re.IGNORECASE), "AMAZON DIGITAL"),
    (re.compile(r"\bAWS\b", re.IGNORECASE), "AMAZON WEB SERVICES"),
    (re.compile(r"\bAMZN\b", re.IGNORECASE), "AMAZON"),
]

# A trailing star-delimited transaction reference: "AMAZON MARKETPLACE*2K4LM90".
# Unlike a store number this really is per-transaction noise — it differs on
# every charge from the same vendor, so keeping it would make no two invoices
# from one vendor look alike.
_TRAILING_REFERENCE_RE = re.compile(r"\s*\*+\s*[A-Z0-9]{4,}\s*$", re.IGNORECASE)

_PUNCT_RE = re.compile(r"[^A-Z0-9\s]")
_WHITESPACE_RE = re.compile(r"\s+")
_NUMERIC_TOKEN_RE = re.compile(r"\d+")


class MatchDecision(StrEnum):
    AUTO_MATCHED = "auto_matched"
    REVIEW = "review"
    NO_MATCH = "no_match"


@dataclass(frozen=True, slots=True)
class Candidate:
    vendor_id: uuid.UUID
    qbo_vendor_id: str
    display_name: str
    normalized_name: str
    score: float
    via_alias: bool = False
    blocked_by_guard: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "vendor_id": str(self.vendor_id),
            "qbo_vendor_id": self.qbo_vendor_id,
            "display_name": self.display_name,
            "score": round(self.score, 4),
            "via_alias": self.via_alias,
            "blocked_by_guard": self.blocked_by_guard,
        }


@dataclass(slots=True)
class VendorMatch:
    raw_name: str
    normalized_name: str
    decision: MatchDecision
    vendor_id: uuid.UUID | None = None
    score: float = 0.0
    reason: str = ""
    review_reason: ReviewReason | None = None
    candidates: list[Candidate] = field(default_factory=list)

    @property
    def is_auto(self) -> bool:
        return self.decision is MatchDecision.AUTO_MATCHED

    def candidates_json(self) -> list[dict[str, object]]:
        return [c.as_dict() for c in self.candidates[:SUGGESTION_LIMIT]]


# ══════════════════════════════════════════════════════════════════════════════
# Normalisation
# ══════════════════════════════════════════════════════════════════════════════
def normalise(name: str | None) -> str:
    """Reduce a vendor descriptor to its comparable core.

    Order matters: processor prefixes come off before punctuation, because the
    patterns key on the `*` separators that punctuation-stripping would remove.
    """
    if not name:
        return ""

    text_value = name.strip()
    for pattern in _PROCESSOR_PATTERNS:
        text_value = pattern.sub("", text_value)

    text_value = _TRAILING_REFERENCE_RE.sub("", text_value)
    for pattern, replacement in _BRAND_CANONICAL:
        text_value = pattern.sub(replacement, text_value)

    text_value = text_value.upper()
    # Store and terminal numbers are deliberately KEPT. "Store 412" and
    # "Store 981" are different locations and often different QuickBooks
    # vendors; stripping the digits here would also silently disable the
    # numeric penalty in `_numeric_penalty`, which is what catches that.
    text_value = _PUNCT_RE.sub(" ", text_value)
    text_value = _WHITESPACE_RE.sub(" ", text_value).strip()

    tokens = [t for t in text_value.split(" ") if t]
    # Strip legal suffixes only from the tail. "LTD BREWING CO" keeps its LTD:
    # a suffix in the middle of a name is part of the name.
    while tokens and tokens[-1] in _LEGAL_SUFFIXES:
        tokens.pop()

    return " ".join(tokens) if tokens else text_value


# ══════════════════════════════════════════════════════════════════════════════
# Candidate generation
# ══════════════════════════════════════════════════════════════════════════════
async def _alias_hit(
    session: AsyncSession, realm_id: str, normalized: str
) -> Candidate | None:
    """Exact alias match short-circuits to 1.0 — this is the learning loop paying off."""
    row = (
        await session.execute(
            select(VendorAlias, Vendor)
            .join(Vendor, Vendor.id == VendorAlias.vendor_id)
            .where(
                VendorAlias.realm_id == realm_id,
                VendorAlias.alias_normalized == normalized,
                Vendor.active.is_(True),
            )
        )
    ).first()
    if row is None:
        return None

    _alias, vendor = row
    return Candidate(
        vendor_id=vendor.id,
        qbo_vendor_id=vendor.qbo_vendor_id,
        display_name=vendor.display_name,
        normalized_name=vendor.normalized_name,
        score=1.0,
        via_alias=True,
    )


async def _trigram_candidates(
    session: AsyncSession, realm_id: str, normalized: str
) -> list[Candidate]:
    """Top-N by `pg_trgm` similarity. The GIN index on `normalized_name` makes
    this cheap even with tens of thousands of vendors."""
    rows = await session.execute(
        text(
            """
            SELECT id, qbo_vendor_id, display_name, normalized_name,
                   similarity(normalized_name, :query) AS sim
              FROM vendor
             WHERE realm_id = :realm_id
               AND active = true
               AND similarity(normalized_name, :query) > :floor
          ORDER BY sim DESC
             LIMIT :limit
            """
        ),
        {
            "query": normalized,
            "realm_id": realm_id,
            "floor": TRIGRAM_FLOOR,
            "limit": CANDIDATE_LIMIT,
        },
    )
    return [
        Candidate(
            vendor_id=row.id,
            qbo_vendor_id=row.qbo_vendor_id,
            display_name=row.display_name,
            normalized_name=row.normalized_name,
            score=float(row.sim),
        )
        for row in rows
    ]


# ══════════════════════════════════════════════════════════════════════════════
# Scoring
# ══════════════════════════════════════════════════════════════════════════════
def rescore(query: str, candidate_name: str, trigram: float) -> float:
    """Blend three similarity views, then penalise disagreeing numbers.

    `token_set_ratio` forgives word order and extra words; `partial_ratio` catches
    a short name embedded in a long one; trigram is the SQL score we already paid
    for. The weights favour token_set because vendor names are short bags of
    words, not sentences.
    """
    token_set = fuzz.token_set_ratio(query, candidate_name) / 100.0
    partial = fuzz.partial_ratio(query, candidate_name) / 100.0
    blended = 0.55 * token_set + 0.25 * partial + 0.20 * trigram

    return max(0.0, min(1.0, blended - _numeric_penalty(query, candidate_name)))


def _numeric_penalty(query: str, candidate: str) -> float:
    """Numbers in a vendor name are identifiers, not decoration.

    "Store 412" and "Store 981" are different locations and often different
    QuickBooks vendors. Fuzzy string metrics barely notice a digit change, so the
    penalty is applied explicitly.
    """
    query_numbers = set(_NUMERIC_TOKEN_RE.findall(query))
    candidate_numbers = set(_NUMERIC_TOKEN_RE.findall(candidate))
    if not query_numbers and not candidate_numbers:
        return 0.0
    if query_numbers == candidate_numbers:
        return 0.0
    if query_numbers and candidate_numbers and not (query_numbers & candidate_numbers):
        return 0.25
    return 0.10


# ══════════════════════════════════════════════════════════════════════════════
# Brand-family guard
# ══════════════════════════════════════════════════════════════════════════════
async def _load_guards(session: AsyncSession, realm_id: str) -> list[VendorBrandGuard]:
    return list(
        (
            await session.execute(
                select(VendorBrandGuard).where(VendorBrandGuard.realm_id == realm_id)
            )
        ).scalars()
    )


def _guard_blocks(
    guards: list[VendorBrandGuard], query: str, candidate_name: str
) -> str | None:
    """Return the brand family blocking this pairing, if any.

    A guard row says "these two patterns name different vendors". If the query
    looks like one side and the candidate like the other, the match is refused
    however similar the strings are.
    """
    for guard in guards:
        a = guard.pattern_a.upper()
        b = guard.pattern_b.upper()
        query_a, query_b = a in query, b in query
        cand_a, cand_b = a in candidate_name, b in candidate_name
        if (query_a and cand_b and not cand_a) or (query_b and cand_a and not cand_b):
            return guard.brand_family
    return None


# ══════════════════════════════════════════════════════════════════════════════
# Entry point
# ══════════════════════════════════════════════════════════════════════════════
async def match_vendor(
    session: AsyncSession, *, realm_id: str, raw_name: str | None
) -> VendorMatch:
    """Resolve an extracted vendor name to a QuickBooks vendor."""
    normalized = normalise(raw_name)

    if not normalized:
        return VendorMatch(
            raw_name=raw_name or "",
            normalized_name="",
            decision=MatchDecision.NO_MATCH,
            reason="No vendor name was extracted from the invoice.",
            review_reason=ReviewReason.VENDOR_NOT_FOUND,
        )

    # 1. Alias exact hit — a decision a human already made. Nothing overrides it,
    #    including the brand guard: the human resolved this exact string.
    alias = await _alias_hit(session, realm_id, normalized)
    if alias is not None:
        log.info("vendor.alias_hit", normalized=normalized, vendor=alias.display_name)
        return VendorMatch(
            raw_name=raw_name or "",
            normalized_name=normalized,
            decision=MatchDecision.AUTO_MATCHED,
            vendor_id=alias.vendor_id,
            score=1.0,
            reason=f"Known alias for {alias.display_name}.",
            candidates=[alias],
        )

    # 2. Shortlist, then rescore precisely.
    raw_candidates = await _trigram_candidates(session, realm_id, normalized)
    if not raw_candidates:
        return VendorMatch(
            raw_name=raw_name or "",
            normalized_name=normalized,
            decision=MatchDecision.NO_MATCH,
            reason=f"No QuickBooks vendor resembles {raw_name!r}.",
            review_reason=ReviewReason.VENDOR_NOT_FOUND,
        )

    guards = await _load_guards(session, realm_id)
    scored = sorted(
        (
            Candidate(
                vendor_id=c.vendor_id,
                qbo_vendor_id=c.qbo_vendor_id,
                display_name=c.display_name,
                normalized_name=c.normalized_name,
                score=rescore(normalized, c.normalized_name, c.score),
                blocked_by_guard=_guard_blocks(guards, normalized, c.normalized_name),
            )
            for c in raw_candidates
        ),
        key=lambda c: c.score,
        reverse=True,
    )

    return _decide(raw_name or "", normalized, scored)


def _decide(raw_name: str, normalized: str, scored: list[Candidate]) -> VendorMatch:
    """Apply thresholds and guardrails to a scored, sorted candidate list."""
    best = scored[0]

    def review(reason: str, code: ReviewReason) -> VendorMatch:
        return VendorMatch(
            raw_name=raw_name,
            normalized_name=normalized,
            decision=MatchDecision.REVIEW,
            vendor_id=None,
            score=best.score,
            reason=reason,
            review_reason=code,
            candidates=scored,
        )

    # Guardrail 2: a curated known-distinct pair can never auto-match.
    if best.blocked_by_guard:
        log.info(
            "vendor.brand_guard_blocked",
            normalized=normalized,
            candidate=best.display_name,
            family=best.blocked_by_guard,
        )
        return review(
            f"{raw_name!r} and {best.display_name!r} are both {best.blocked_by_guard} "
            "entities but are recorded as distinct vendors. A human must choose.",
            ReviewReason.VENDOR_AMBIGUOUS,
        )

    if best.score < settings.vendor_review_threshold:
        return VendorMatch(
            raw_name=raw_name,
            normalized_name=normalized,
            decision=MatchDecision.NO_MATCH,
            score=best.score,
            reason=(
                f"Closest QuickBooks vendor is {best.display_name!r} at "
                f"{best.score:.0%} — below the {settings.vendor_review_threshold:.0%} floor."
            ),
            review_reason=ReviewReason.VENDOR_NOT_FOUND,
            candidates=scored,
        )

    # Guardrail 1: the ambiguity rule. Two near-identical candidates make a high
    # score meaningless — it says the string matched, not that the vendor did.
    if len(scored) > 1:
        margin = best.score - scored[1].score
        if margin < settings.vendor_ambiguity_margin:
            log.info(
                "vendor.ambiguous",
                normalized=normalized,
                first=best.display_name,
                second=scored[1].display_name,
                margin=round(margin, 4),
            )
            return review(
                f"{best.display_name!r} ({best.score:.0%}) and "
                f"{scored[1].display_name!r} ({scored[1].score:.0%}) score within "
                f"{margin:.1%} of each other — too close to choose automatically.",
                ReviewReason.VENDOR_AMBIGUOUS,
            )

    if best.score >= settings.vendor_auto_match_threshold:
        return VendorMatch(
            raw_name=raw_name,
            normalized_name=normalized,
            decision=MatchDecision.AUTO_MATCHED,
            vendor_id=best.vendor_id,
            score=best.score,
            reason=f"Matched {best.display_name!r} at {best.score:.0%} confidence.",
            candidates=scored,
        )

    return review(
        f"Best match {best.display_name!r} at {best.score:.0%} is below the "
        f"{settings.vendor_auto_match_threshold:.0%} auto-match threshold.",
        ReviewReason.VENDOR_LOW_CONFIDENCE,
    )


# ══════════════════════════════════════════════════════════════════════════════
# Learning loop
# ══════════════════════════════════════════════════════════════════════════════
async def record_alias(
    session: AsyncSession,
    *,
    realm_id: str,
    vendor_id: uuid.UUID,
    raw_name: str,
    created_by: str | None,
    source: str = "human",
) -> VendorAlias | None:
    """Remember a human's vendor decision (PROJECT.md §6).

    Called whenever a reviewer resolves a vendor. The next invoice carrying the
    same descriptor short-circuits to an exact hit and never reaches the fuzzy
    matcher, so review volume falls as the system is used.
    """
    from app.db.enums import AliasSource

    normalized = normalise(raw_name)
    if not normalized:
        return None

    existing = (
        await session.execute(
            select(VendorAlias).where(
                VendorAlias.realm_id == realm_id,
                VendorAlias.alias_normalized == normalized,
            )
        )
    ).scalar_one_or_none()

    if existing is not None:
        # Repoint rather than duplicate: a corrected decision must win.
        if existing.vendor_id != vendor_id:
            log.info(
                "vendor.alias_repointed",
                alias=normalized,
                previous=str(existing.vendor_id),
                now=str(vendor_id),
            )
            existing.vendor_id = vendor_id
            existing.created_by = created_by
        return existing

    alias = VendorAlias(
        realm_id=realm_id,
        vendor_id=vendor_id,
        alias_raw=raw_name[:512],
        alias_normalized=normalized,
        source=AliasSource(source),
        created_by=created_by,
    )
    session.add(alias)
    log.info("vendor.alias_learned", alias=normalized, vendor_id=str(vendor_id))
    return alias

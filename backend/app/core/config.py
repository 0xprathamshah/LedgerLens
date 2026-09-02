"""Typed application settings, loaded from `.env`.

Every knob in PROJECT.md is surfaced here so nothing is hard-coded at a call site.
Import the singleton via `get_settings()` — it is cached, so it is safe to call
from anywhere including hot paths.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ── App ───────────────────────────────────────────────────────────────────
    app_env: Literal["development", "staging", "production"] = "development"
    log_level: str = "INFO"
    api_host: str = "0.0.0.0"  # noqa: S104 - containerised deploys bind all interfaces
    api_port: int = 8000
    cors_origins: str = "http://localhost:3000"

    # ── Database ──────────────────────────────────────────────────────────────
    database_url: str = ""
    db_pool_size: int = 10
    db_max_overflow: int = 10
    # Workaround for a local network with no working IPv6 path: the resolver
    # returns AAAA first and every connection hangs until timeout.
    # Diagnose with `python tools/check_net.py`.
    db_prefer_ipv4: bool = False

    # ── Neon Managed Better Auth (sign-in only) ───────────────────────────────
    # base_url looks like https://ep-xxx.neonauth.<region>.aws.neon.tech/neondb/auth
    # The JWT issuer/audience is that URL's *origin*, not the full path.
    neon_auth_base_url: str = ""
    neon_auth_jwks_url: str = ""  # derived from base_url when blank

    # ── OpenRouter ────────────────────────────────────────────────────────────
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_primary_model: str = "google/gemini-3.7-flash"
    openrouter_fallback_model: str = "google/gemini-3.1-flash-lite"
    openrouter_timeout_seconds: float = 120.0
    openrouter_max_concurrency: int = 8

    # ── LLM budget / chunking (PROJECT.md §5) ─────────────────────────────────
    llm_temperature: float = 0.0
    llm_max_input_tokens: int = 10_000
    llm_prompt_overhead_tokens: int = 1_200
    llm_context_header_tokens: int = 300
    llm_content_budget_tokens: int = 8_000
    # Output budget is separate from the 10k input cap and does not eat into it.
    # 4k truncates a ~50-line invoice mid-JSON; line-item tables are the whole
    # point of this system, so the default has headroom.
    llm_max_output_tokens: int = 12_000
    # When a call still truncates at that ceiling, the fix is to ask for less:
    # re-plan the invoice with a smaller per-chunk *input* budget, so fewer pages
    # per call means fewer line items per response. Halving twice takes an 8k
    # budget to 2k — roughly one page per call on the vision path.
    llm_truncation_replan_attempts: int = 2
    llm_truncation_replan_factor: float = 0.5
    vision_render_dpi: int = 150

    # ── Circuit breaker (PROJECT.md §4.2) ─────────────────────────────────────
    cb_consecutive_failure_threshold: int = 5
    cb_window_size: int = 20
    cb_window_min_calls: int = 10
    cb_window_failure_rate: float = 0.5
    cb_base_cooldown_seconds: int = 30
    cb_max_cooldown_seconds: int = 300
    cb_retry_attempts: int = 3

    # ── LlamaParse ────────────────────────────────────────────────────────────
    llama_cloud_api_key: str = ""
    llamaparse_tier: Literal["fast", "cost_effective", "agentic", "agentic_plus"] = "agentic"
    llamaparse_version: str = "latest"
    llamaparse_max_concurrency: int = 4
    llamaparse_poll_interval_seconds: float = 3.0
    llamaparse_timeout_seconds: float = 900.0

    # ── QuickBooks ────────────────────────────────────────────────────────────
    qbo_client_id: str = ""
    qbo_client_secret: str = ""
    qbo_redirect_uri: str = "http://localhost:8000/api/qbo/callback"
    qbo_environment: Literal["sandbox", "production"] = "sandbox"
    qbo_minor_version: int = 75
    qbo_rate_limit_per_minute: int = 450
    qbo_max_concurrency: int = 10

    # ── Encryption ────────────────────────────────────────────────────────────
    encryption_key: str = ""

    # ── Storage ───────────────────────────────────────────────────────────────
    storage_backend: Literal["local", "s3"] = "local"
    storage_local_path: str = "./storage"
    s3_bucket: str = ""
    s3_endpoint_url: str = ""
    s3_region: str = "auto"
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_presign_ttl_seconds: int = 300

    # ── Upload hardening (PROJECT.md §10) ─────────────────────────────────────
    max_file_size_mb: int = 50
    max_batch_size_mb: int = 500
    max_files_per_batch: int = 500
    max_zip_entries: int = 1_000
    max_zip_compression_ratio: int = 100

    # ── Cost estimation (upload preflight) ────────────────────────────────────
    # Fallbacks only. The estimate prefers *measured* cost per page from
    # `llm_call_log` over a rolling window, and reports which basis it used — so
    # these numbers matter on a fresh install and stop mattering after the first
    # few documents. Tune them if your model prices differ.
    #
    # `agentic_ocr` is the larger figure because it pays LlamaParse per page on
    # top of the model call. LlamaParse bills in credits, not dollars, so its
    # cost never reaches `llm_call_log` and the measured basis under-reports it —
    # see `pipeline/cost_estimate.py`.
    cost_per_page_llm_vision_usd: Decimal = Decimal("0.0045")
    cost_per_page_agentic_ocr_usd: Decimal = Decimal("0.0350")
    cost_history_window_days: int = 30

    # How long a preflight's staged bytes are expected to live. Nothing enforces
    # this in code — `staging/` is a prefix meant to carry a storage lifecycle
    # rule — but it is what the UI tells the user and what the sweep assumes.
    staging_ttl_hours: int = 6

    # ── Pipeline thresholds ───────────────────────────────────────────────────
    vendor_auto_match_threshold: float = 0.92
    vendor_review_threshold: float = 0.75
    vendor_ambiguity_margin: float = 0.05
    gl_auto_apply_threshold: float = 0.85
    validation_abs_tolerance: Decimal = Decimal("0.02")
    validation_pct_tolerance: Decimal = Decimal("0.005")
    # A document is rejected as "not an invoice" only when the classifier says so
    # at or above this confidence. Below it, "no" is treated as inconclusive and
    # the document proceeds anyway — a wrong "reject" throws away a real invoice
    # with no recovery path (no Invoice row exists yet to hang a review task off
    # of), while a wrong "proceed" just costs one wasted extraction call that the
    # normal review paths downstream will likely catch anyway.
    classify_reject_threshold: float = 0.70

    # ── Workers ───────────────────────────────────────────────────────────────
    worker_concurrency: int = 4
    worker_poll_interval_seconds: float = 2.0
    # Runs the worker loop as a background task inside the API process, so
    # `uvicorn app.main:app` alone processes the queue and nobody has to
    # remember to start `tools/run_worker.py` separately (see SUMMARY.md §12).
    # A dedicated `tools/run_worker.py` process is still the right call in
    # production, where the API and the worker pool scale independently — set
    # this to `false` there and run the worker separately.
    worker_embedded: bool = True
    # A single invoice crosses ~6 sequential stages, each its own job; at the
    # standalone 2s poll interval that is up to 12s of the worker simply not
    # having looked yet, stacked on top of the real (LLM/QBO) work. Safe to run
    # tight here because it is one process polling its own local Postgres
    # connection — a production deploy running many separate worker processes
    # should keep `worker_poll_interval_seconds` instead.
    worker_embedded_poll_interval_seconds: float = 0.5
    job_visibility_timeout_seconds: int = 900
    job_max_attempts: int = 5

    # ── Derived helpers ───────────────────────────────────────────────────────
    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def qbo_api_base(self) -> str:
        return (
            "https://quickbooks.api.intuit.com"
            if self.qbo_environment == "production"
            else "https://sandbox-quickbooks.api.intuit.com"
        )

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @property
    def max_batch_size_bytes(self) -> int:
        return self.max_batch_size_mb * 1024 * 1024

    @property
    def storage_local_dir(self) -> Path:
        path = Path(self.storage_local_path)
        return path if path.is_absolute() else (REPO_ROOT / path).resolve()

    @field_validator("llm_temperature")
    @classmethod
    def _temperature_must_be_zero(cls, v: float) -> float:
        # Determinism is a correctness requirement here, not a preference:
        # financial extraction must be reproducible. Fail loudly on drift.
        if v != 0.0:
            raise ValueError("LLM_TEMPERATURE must be 0 — LedgerLens requires deterministic output")
        return v

    @field_validator("llm_content_budget_tokens")
    @classmethod
    def _budget_must_fit(cls, v: int, info) -> int:
        cap = info.data.get("llm_max_input_tokens", 10_000)
        overhead = info.data.get("llm_prompt_overhead_tokens", 1_200)
        if v + overhead > cap:
            raise ValueError(
                f"LLM_CONTENT_BUDGET_TOKENS ({v}) + overhead ({overhead}) exceeds "
                f"LLM_MAX_INPUT_TOKENS ({cap})"
            )
        return v

    @field_validator("llm_truncation_replan_factor")
    @classmethod
    def _replan_factor_must_shrink(cls, v: float) -> float:
        # A factor >= 1 would re-plan the identical chunk layout and loop until the
        # attempt budget ran out, burning real money on the same truncated reply.
        if not 0.0 < v < 1.0:
            raise ValueError(
                f"LLM_TRUNCATION_REPLAN_FACTOR must be between 0 and 1 (exclusive), got {v}"
            )
        return v

    def require(self, *names: str) -> None:
        """Assert that the named settings are non-empty. Call at feature entry points
        so a missing key fails at startup with a clear message, not mid-pipeline."""
        missing = [n for n in names if not getattr(self, n, None)]
        if missing:
            raise RuntimeError(
                "Missing required configuration: "
                + ", ".join(n.upper() for n in missing)
                + " — set them in .env (see .env.example)"
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()

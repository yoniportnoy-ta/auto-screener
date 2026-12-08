"""Configuration via Pydantic settings — loaded from env vars + .env."""
from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings. All values come from environment variables.

    On Render the values come from the service's env-var dashboard. Locally
    they come from `.env` (see `.env.example` for the full list).
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ─── App ─────────────────────────────────────────────────────────────────
    app_env: Literal["development", "production"] = "development"
    log_level: str = "INFO"
    port: int = 8000
    screener_api_token: str = Field(default="changeme", description="Shared secret for write endpoints")
    prime_api_token: str = Field(default="", description="Shared secret for the /position/prime teaching-prep trigger (Comeet Helper)")
    # Per-recruiter tokens for write paths that must be ATTRIBUTED to a person
    # (e.g. posting a Comeet note). JSON: {"<token>": {"first_name","last_name","email"}}
    # Separate from screener_api_token, which the Chrome extension shares across
    # everyone and therefore cannot identify an individual.
    screener_recruiter_tokens: str = Field(default="", description="JSON map: token -> recruiter identity")
    # The sourcing gateway authenticates each recruiter with their own access code and
    # calls /api/screening/* on their behalf with this token (Riverside Screening plugin).
    screener_gateway_token: str = Field(default="", description="Shared secret for the sourcing gateway")

    # ─── Database ────────────────────────────────────────────────────────────
    database_url: str = Field(default="postgresql://localhost/auto_screener_dev")

    # ─── Comeet — public API ─────────────────────────────────────────────────
    comeet_api_key: str = ""
    comeet_api_secret: str = ""
    comeet_base_url: str = "https://api.comeet.co"

    # ─── Comeet — internal API ───────────────────────────────────────────────
    comeet_app_email: str = ""
    comeet_app_password: str = ""
    # Scheduling account (tlv-interviews@riverside.fm, its own Comeet user with a Google
    # connection): reads interviewers' calendars. Empty = availability uses the bot.
    comeet_scheduler_email: str = ""
    comeet_scheduler_password: str = ""
    comeet_app_base_url: str = "https://app.comeet.co"
    captcha_api_key: str = ""
    recaptcha_site_key: str = "6LezYW4sAAAAAFyQqneztlSf4Fj_pxDeJDDYxYP7"
    recaptcha_action: str = "login"
    recaptcha_min_score: float = 0.3

    # ─── Anthropic ───────────────────────────────────────────────────────────
    anthropic_api_key: str = ""
    # Primary model used for per-candidate scoring + enrichment. Haiku 4.5
    # is ~10x cheaper than Sonnet and faster; the 5-axis judgement task
    # doesn't need Sonnet's headroom for normal candidates.
    #
    # Using the alias form (no date suffix) so the framework picks up the
    # latest Haiku 4.5 snapshot Anthropic publishes — survives dated-
    # snapshot deprecation. If you need to pin to a specific date for
    # reproducibility, override CLAUDE_MODEL in Render env vars.
    claude_model: str = "claude-haiku-4-5"
    # Optional override for rubric synthesis (which benefits from stronger
    # reasoning since it's analysing patterns across 20+ feedback rows).
    # When empty, rubric synth uses `claude_model` (Haiku). Set to a Sonnet
    # variant via env var to upgrade just the rubric path.
    claude_rubric_model: str = ""
    # The hiring managers' position-request portal on the RiverTalent gateway asks Claude through
    # POST /api/screening/llm (gateway token only), so the key stays here. Sonnet: it interviews
    # a manager and writes a JD, where wording matters more than cost.
    intake_model: str = "claude-sonnet-5"

    # ─── Scoring tuning ──────────────────────────────────────────────────────
    scoring_use_v2: bool = True
    note_rating_threshold: int = 3
    auto_tag_enabled: bool = False
    tag_rating_threshold: int = 3
    # Master kill-switch for all automatic scoring paths. When True:
    #   - hourly prewarm cron exits immediately
    #   - hourly scan-all cron exits immediately
    #   - position-pick prewarm endpoint returns a no-op
    #   - calibration queue's lazy-fill is skipped
    # Manual paths still work: `python -m app.cli rescore-all`, individual
    # rescore buttons in the dashboard, and the extension's score endpoint.
    # Toggle via SCORING_PAUSE_AUTO env var in the Render dashboard — no
    # deploy needed. Used when running benchmark / A-B tests where you
    # don't want background scoring to muddy the results.
    scoring_pause_auto: bool = False
    # Candidates rated >= flag_rating_threshold also get is_favorite=true in Comeet.
    # 6 disables flagging entirely; 4 is the default — only "Great" and "Superstar".
    flag_rating_threshold: int = 4
    auto_flag_enabled: bool = True
    screener_max_per_run: int = 20
    screener_step_substrings: str = "cv screen / recruiter"
    excluded_recruiting_statuses: str = "Rejected,Withdrawn,Hired"

    # Calibration
    calibration_min_samples: int = 5
    calibration_max_delta: float = 1.0
    calibration_min_abs_delta: float = 0.3
    learned_rubric_min_samples: int = 5

    # ─── Helpers ─────────────────────────────────────────────────────────────
    @property
    def step_substrings_list(self) -> list[str]:
        return [s.strip().lower() for s in self.screener_step_substrings.split(",") if s.strip()]

    @property
    def excluded_statuses_list(self) -> list[str]:
        raw = self.excluded_recruiting_statuses.strip()
        if raw == "-":
            return []
        return [s.strip().lower() for s in raw.split(",") if s.strip()]

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached settings singleton. Use `from app.config import get_settings` everywhere."""
    return Settings()


# Convenience export so callers can `from app.config import settings` if they prefer.
settings = get_settings()

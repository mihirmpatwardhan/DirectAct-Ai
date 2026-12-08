import logging
import secrets
from pydantic_settings import BaseSettings
from pydantic import Field, field_validator
from typing import List, Any
import os
from pathlib import Path

logger = logging.getLogger(__name__)

BACKEND_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"

# A weak sentinel so we can warn at startup without breaking dev
_WEAK_JWT_SECRET = "directact-jwt-super-secret-key-change-in-production-2026"


class Settings(BaseSettings):
    # App
    app_name: str = Field(default="DirectAct-AI")
    app_version: str = Field(default="0.1.0")
    # FIX: debug defaults to False — never expose debug mode unless explicitly set
    debug: bool = Field(default=False)
    log_level: str = Field(default="info")

    # Server
    host: str = Field(default="127.0.0.1")  # local app: never listen on all interfaces by default
    port: int = Field(default=8000)

    # CORS — stored as str in .env, parsed via validator
    cors_origins_raw: str = Field(
        default="http://localhost:5173,http://127.0.0.1:5173",
        alias="CORS_ORIGINS",
        validation_alias="CORS_ORIGINS",
    )

    @property
    def cors_origins(self) -> List[str]:
        raw = self.cors_origins_raw or ""
        return [o.strip() for o in raw.split(",") if o.strip()]

    # Database
    database_url: str = Field(default="sqlite+aiosqlite:///./directact.db")

    # LLM
    llm_provider: str = Field(default="gemini")   # gemini | anthropic (claude) | openai
    gemini_api_key: str = Field(default="")
    gemini_api_keys: str = Field(default="")
    # Gemini model (GEMINI_MODEL in backend/.env). gemini-2.5-flash is retired for new keys.
    gemini_model: str = Field(default="gemini-3.5-flash-lite")
    # AI voice (Gemini API speech generation, same GEMINI_API_KEY). Audio is made on the server only.
    # The 3.8 TTS models are listed on the Gemini API free tier; with billing enabled they are paid per use.
    tts_enabled: bool = Field(default=True)
    tts_model: str = Field(default="gemini-3.8-flash-tts")
    tts_fallback_model: str = Field(default="gemini-3.8-flash-lite-tts")
    tts_voice: str = Field(default="Erinome")
    tts_segment_chars: int = Field(default=900, ge=200, le=3000)
    tts_first_segment_chars: int = Field(default=320, ge=100, le=3000)
    openai_api_key: str = Field(default="")
    openai_api_keys: str = Field(default="")
    # Anthropic Claude (ANTHROPIC_API_KEY in backend/.env). Set LLM_PROVIDER=anthropic to use Claude first;
    # otherwise it is the automatic fallback when the preferred provider fails or runs out of quota.
    anthropic_api_key: str = Field(default="")
    anthropic_model: str = Field(default="claude-opus-5-5")
    anthropic_effort: str = Field(default="medium")   # low | medium | high | xhigh | max

    # Security
    max_session_duration_minutes: int = Field(default=480)

    # JWT Authentication
    # Empty → a random secret is generated once and kept in <browser_data_dir>/jwt_secret.key
    jwt_secret_key: str = Field(default="")
    jwt_algorithm: str = Field(default="HS256")
    jwt_expire_minutes: int = Field(default=1440)  # legacy setting (JWTs are no longer issued)
    session_idle_minutes: int = Field(default=24 * 60)        # sign out after a day without activity
    session_absolute_hours: int = Field(default=7 * 24)       # and after a week at the latest
    allow_registration: bool = Field(default=True)

    # Audit
    audit_log_path: str = Field(default="./logs/audit.log")
    screenshot_path: str = Field(default="./logs/screenshots")

    # Execution mode — default is Human-in-the-Loop for safety
    # Can be overridden per-session in the UI
    default_execution_mode: str = Field(default="hitl")

    # Browser automation (browser-only architecture)
    chrome_user_data_dir: str = Field(
        default="",
        description="Override path to Chrome's own User Data directory (read for profile metadata only).",
    )
    chrome_executable_path: str = Field(
        default="",
        description="Override path to chrome.exe / google-chrome. Auto-detected if empty.",
    )
    browser_data_dir: str = Field(
        default="~/.directact-ai",
        description="Where DirectAct keeps its managed Chrome profiles and profile authorizations.",
    )
    browser_launch_timeout_s: float = Field(default=20.0)
    # Browser connection mode (see app/services/browser_session.py):
    #   "existing" — connect to the user's own running Chrome (real profile + sign-ins) through
    #                Chrome's consent-based remote debugging (chrome://inspect/#remote-debugging).
    #   "managed"  — Direct Act launches Chrome with its own separate profile folder (explicit opt-in).
    # Users can switch per account in the Browser page. Nothing ever falls back silently.
    browser_default_mode: str = Field(default="existing")
    browser_existing_connect_timeout_s: float = Field(default=90.0)   # time to click Allow in Chrome's dialog
    browser_allow_test_isolated: bool = Field(default=False)          # throw-away test profile: tests only
    # "pipe": Direct Act launches its own Chrome and drives it over --remote-debugging-pipe (no TCP
    # debugging endpoint exists; Chrome closes when the backend stops). "tcp": loopback CDP port
    # (Chrome survives backend restarts, but any local process could attach). Pipe is the secure default.
    browser_cdp_transport: str = Field(default="pipe")
    browser_egress_proxy: bool = Field(default=True)      # DNS-pinning egress proxy for the automation Chrome
    browser_headless: bool = Field(default=False)
    browser_extra_args: str = Field(default="")           # e.g. CI only; never used to weaken the sandbox in production
    max_chrome_instances: int = Field(default=4)
    serve_frontend: bool = Field(default=True)
    frontend_dist_dir: str = Field(default="")   # empty → <repo>/frontend/dist
    max_artifact_bytes_per_user: int = Field(default=2 * 1024 ** 3)
    max_conversations_per_user: int = Field(default=500)
    max_chrome_per_user: int = Field(default=2)
    browser_screenshot_quality: int = Field(default=55)

    model_config = {
        # Resolve relative to the backend package so startup works from either
        # the repository root or the backend directory.
        "env_file": str(BACKEND_ENV_FILE),
        "env_file_encoding": "utf-8",
        "extra": "ignore",
        "populate_by_name": True,
    }

    def ensure_jwt_secret(self) -> None:
        """Never sign tokens with a public default: generate + persist a local secret when unset."""
        if self.jwt_secret_key and self.jwt_secret_key != _WEAK_JWT_SECRET and len(self.jwt_secret_key) >= 32:
            return
        if self.jwt_secret_key:
            logger.warning("JWT_SECRET_KEY is weak (default or < 32 chars); using a generated local secret instead.")
        path = Path(os.path.expanduser(self.browser_data_dir or "~/.directact-ai")) / "jwt_secret.key"
        try:
            secret = path.read_text(encoding="utf-8").strip()
        except OSError:
            secret = ""
        if len(secret) < 32:
            path.parent.mkdir(parents=True, exist_ok=True)
            secret = secrets.token_urlsafe(48)
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(secret)
        self.jwt_secret_key = secret

    def warn_weak_secrets(self) -> None:
        """Startup report on secrets (kept for the existing startup hook)."""
        logger.info("JWT signing secret: %s", "configured" if self.jwt_secret_key else "MISSING")


settings = Settings()
settings.ensure_jwt_secret()

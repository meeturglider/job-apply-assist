from __future__ import annotations

import contextlib
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_host: str = "127.0.0.1"
    app_port: int = 8765
    log_level: str = "INFO"
    shared_password: str = ""
    rate_limit_per_minute: int = Field(default=30, ge=0, le=600)
    trust_proxy_headers: bool = False
    portal_mode: bool = False
    allow_registration: bool = True
    # Comma-separated emails. When set, only these addresses can create new accounts.
    invite_emails: str = ""
    session_ttl_minutes: int = Field(default=480, ge=5, le=10080)
    session_cookie_secure: bool = False

    github_client_id: str = ""
    github_client_secret: str = ""
    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    microsoft_client_id: str = ""
    microsoft_client_secret: str = ""

    jobs_provider: str = "adzuna"
    jobs_api_url: str = "https://pipefetch.com/v1/linkedin/jobs"
    jobs_app_id: str = ""
    jobs_api_key: str = ""
    jobs_country: str = "us"
    jobs_cache_minutes: int = Field(default=15, ge=0, le=240)
    jobs_max_results: int = Field(default=12, ge=1, le=25)

    llm_provider: str = "ollama"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen3:8b"
    ollama_timeout_seconds: int = 600
    ollama_max_retries: int = Field(default=1, ge=0, le=3)
    ollama_retry_backoff_seconds: float = Field(default=1.0, ge=0, le=10)
    ollama_num_ctx: int = Field(default=32768, ge=4096, le=131072)
    ollama_max_predict: int = Field(default=8192, ge=512, le=32768)

    # Claude (LLM_PROVIDER=anthropic, or a portal user's own key).
    anthropic_api_key: str = ""
    claude_model: str = "claude-sonnet-5-5"
    claude_effort: str = Field(default="medium", pattern="^(low|medium|high|xhigh|max)$")
    claude_timeout_seconds: int = Field(default=300, ge=30, le=900)
    # Portal mode: a Fernet key that encrypts users' own model API keys at rest. Without it,
    # users cannot save a key. Generate one with:
    # python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    model_key_encryption_key: str = ""

    nlp_provider: str = "none"
    nlp_model: str = "gliner-community/gliner_small-v2.5"
    nlp_model_path: str = ""
    nlp_max_chars: int = Field(default=24000, ge=1000, le=100000)
    nlp_chunk_chars: int = Field(default=4000, ge=1000, le=12000)
    nlp_candidate_limit: int = Field(default=80, ge=10, le=300)
    nlp_threshold: float = Field(default=0.4, ge=0, le=1)

    master_resume_path: Path = Path("MASTER_RESUME.md")
    # Portal mode only: comma-separated account emails that may use MASTER_RESUME_PATH as their
    # default resume (one person signing in with different providers). Empty means none.
    master_resume_owner: str = ""
    # Email shown under Contact on the sign-in page. Empty uses the email in MASTER_RESUME_PATH
    # (or its private MASTER_RESUME.contact.md); "none" shows no address.
    contact_email: str = ""
    portfolio_enabled: bool = True
    portfolio_base_url: str = "https://hari.is-a.dev"
    portfolio_cache_seconds: int = 3600

    data_dir: Path = Path("data")

    user_agent: str = Field(
        default=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
        )
    )

    @property
    def applications_dir(self) -> Path:
        return self.data_dir / "applications"

    @property
    def profile_dir(self) -> Path:
        return self.data_dir / "profile"

    @property
    def database_path(self) -> Path:
        return self.data_dir / "applications.db"

    @property
    def accounts_path(self) -> Path:
        return self.data_dir / "accounts.db"

    def oauth_credentials(self, provider: str) -> tuple[str, str]:
        if provider == "github":
            return self.github_client_id.strip(), self.github_client_secret.strip()
        if provider == "linkedin":
            return self.linkedin_client_id.strip(), self.linkedin_client_secret.strip()
        if provider == "google":
            return self.google_client_id.strip(), self.google_client_secret.strip()
        if provider == "microsoft":
            return self.microsoft_client_id.strip(), self.microsoft_client_secret.strip()
        return "", ""

    @property
    def enabled_oauth_providers(self) -> list[str]:
        return [
            provider
            for provider in ("github", "linkedin", "google", "microsoft")
            if all(self.oauth_credentials(provider))
        ]

    @property
    def invited_emails(self) -> frozenset[str]:
        return frozenset(
            entry.strip().casefold() for entry in self.invite_emails.split(",") if entry.strip()
        )

    def owns_master_resume(self, email: str) -> bool:
        owners = {
            entry.strip().casefold()
            for entry in self.master_resume_owner.split(",")
            if entry.strip()
        }
        return email.strip().casefold() in owners

    def can_register(self, email: str) -> bool:
        if not self.allow_registration:
            return False
        invited = self.invited_emails
        return not invited or email.strip().casefold() in invited

    def portal_config_problems(self) -> list[str]:
        """Settings that are unsafe once portal mode is reachable through a proxy or tunnel."""
        if not self.portal_mode or not self.trust_proxy_headers:
            return []
        problems: list[str] = []
        if not self.session_cookie_secure:
            problems.append("SESSION_COOKIE_SECURE must be true behind an HTTPS tunnel.")
        if self.allow_registration and not self.invited_emails:
            problems.append(
                "Set INVITE_EMAILS or ALLOW_REGISTRATION=false so strangers cannot sign up."
            )
        return problems

    @property
    def jobs_ready(self) -> bool:
        provider = self.jobs_provider.strip().casefold()
        if provider == "adzuna":
            return bool(self.jobs_app_id.strip() and self.jobs_api_key.strip())
        if provider == "pipefetch":
            return bool(self.jobs_api_key.strip())
        return False

    @staticmethod
    def _secure_directory(path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            path.chmod(0o700)

    def ensure_dirs(self) -> None:
        self._secure_directory(self.data_dir)
        self._secure_directory(self.applications_dir)
        self._secure_directory(self.profile_dir)


settings = Settings()

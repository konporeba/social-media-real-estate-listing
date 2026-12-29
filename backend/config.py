from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_APPROVAL_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Anthropic
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-4-6"

    # Langfuse (optional — disabled when keys are blank)
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = ""

    # Supabase
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_storage_bucket: str = "property-images"

    # Cloudflare Access
    cloudflare_access_team_domain: str = ""
    cloudflare_access_aud: str = ""

    # Schedule (Wednesday 9AM → content; Thursday 9AM → reminder; Thursday 5PM → publish)
    schedule_timezone: str = "Europe/Madrid"
    digest_hour: int = 8  # UTC hour for the daily digest email

    # Email approval token secret — HMAC-SHA256 key for one-click email approval links.
    # Generate with: python -c "import secrets; print(secrets.token_hex(32))"
    # Leave blank to disable email approval buttons. Values shorter than
    # MIN_APPROVAL_SECRET_LENGTH are treated as blank — read approval_secret, not this.
    email_approval_secret: str = ""

    # Meta (Facebook + Instagram) — use System User long-lived token
    meta_access_token: str = ""
    meta_facebook_page_id: str = ""
    meta_instagram_account_id: str = ""

    # LinkedIn
    linkedin_access_token: str = ""
    linkedin_organization_id: str = ""
    linkedin_token_expiry: str = ""  # ISO date e.g. "2026-12-31"; blank = no check
    # Automatic refresh (Community Management API apps get 365-day refresh tokens).
    # When all three are set, access tokens are refreshed automatically and
    # LINKEDIN_ACCESS_TOKEN becomes an optional fallback.
    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""
    linkedin_refresh_token: str = ""
    linkedin_refresh_token_expiry: str = ""  # ISO date; drives the reminder email when set
    # LinkedIn-Version header (YYYYMM) for the versioned REST API.  LinkedIn supports
    # each version for ~12 months; bump this when LinkedIn reports it as sunset.
    linkedin_api_version: str = "202610"

    # Gmail (error alerts — Gate 13)
    gmail_address: str = ""
    gmail_app_password: str = ""

    # Review notification recipient
    recipient_name: str = ""
    recipient_email: str = ""

    # Budget
    daily_cost_cap_usd: float = 5.00

    # Browser worker (internal Docker service)
    browser_worker_url: str = "http://browser-worker:8001"

    # App
    frontend_url: str = ""
    cors_origins: str = "http://localhost:5173"
    log_level: str = "INFO"
    publish_mode: str = "shadow"  # shadow | live

    # Set AUTH_DISABLED=true to skip PIN JWT verification in local dev
    auth_disabled: bool = False

    # PIN-based session auth
    # Generate session_secret: python -c "import secrets; print(secrets.token_hex(32))"
    # Generate pin hashes:      python -c "import bcrypt; print(bcrypt.hashpw(b'123456', bcrypt.gensalt()).decode())"
    session_secret: str = ""
    admin_pin_hash: str = ""
    reviewer_pin_hash: str = ""

    @property
    def approval_secret(self) -> str:
        """Key for email approval links, or "" when unset or too short to be safe.

        GET /approve has no other authentication, so a guessable key would let
        anyone who knows a run id approve it.
        """
        secret = self.email_approval_secret
        return secret if len(secret) >= MIN_APPROVAL_SECRET_LENGTH else ""

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",")]

    @property
    def langfuse_enabled(self) -> bool:
        return bool(self.langfuse_public_key and self.langfuse_secret_key)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

"""Process configuration (environment). Business settings live in the `setting` table (F11)."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class AppConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TICKETING_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://postgres@localhost:55432/ticketing"
    secret_key: str = "change-me-in-production"  # signs CSRF tokens; set TICKETING_SECRET_KEY
    base_url: str = "http://localhost:8000"
    cookie_secure: bool = False
    worker_id: str = "worker-1"
    # First platform admin created by the seed (password must be changed at first sign-in).
    bootstrap_admin_email: str = "admin@example.com"
    bootstrap_admin_password: str = "ChangeMe!12345"
    # Auto-ticket intake (Module A / B). Empty IMAP host disables the mailbox sweep.
    imap_host: str = ""
    imap_port: int = 993
    imap_username: str = ""
    imap_password: str = ""
    imap_folder: str = "INBOX"
    imap_use_ssl: bool = True
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_decision_model: str = "gemini-decision-1"
    intake_prompt_version: str = "v1"
    intake_system_prompt: str = (
        "You are a service-desk intake assistant. Extract ticket routing and fields as structured JSON."
    )


@lru_cache
def get_config() -> AppConfig:
    return AppConfig()

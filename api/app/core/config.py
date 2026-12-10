from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import SecretStr, field_validator

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    hardt_store_admin_url: str = ""
    hardt_store_admin_read_token: SecretStr | None = None

    asaas_environment: str = "sandbox"
    asaas_base_url: str = "https://api-sandbox.asaas.com/v3"
    asaas_api_key: str = ""
    asaas_webhook_token: str = ""

    # Hardt SMM — Asaas isolado
    asaas_smm_environment: str = "production"
    asaas_smm_base_url: str = "https://api.asaas.com/v3"
    asaas_smm_api_key: str = ""

    frontend_url: str = "http://localhost:3000"
    cors_allowed_origins: list[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3001",
        "http://localhost:3002",
        "https://hardt-admin.vercel.app",
        "https://portal.hardtsystems.com",
    ]

    # Argos local worker
    argos_worker_token: str = ""
    argos_cloudflare_api_token: SecretStr | None = None

    # Hardt SMM / JustAnotherPanel
    jap_api_url: str = "https://justanotherpanel.com/api/v2"
    jap_api_key: str = ""

    # Regra comercial:
    # preço Hardt = custo JAP * multiplicador.
    jap_markup_multiplier: float = 2.5
    smm_usd_brl_rate: float = 0.0

    # HardtSMS / SMS24h
    sms24h_api_url: str = "https://api.sms24h.org/stubs/handler_api"
    sms24h_api_key: str = ""
    sms24h_markup_multiplier: float = 2.0

    r2_account_id: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket_name: str = ""
    r2_endpoint_url: str = ""
    r2_presigned_expire_seconds: int = 300

    # Argos Sites — R2 dedicado ao hosting
    argos_sites_r2_endpoint_url: str = ""
    argos_sites_r2_access_key_id: str = ""
    argos_sites_r2_secret_access_key: str = ""
    argos_sites_r2_bucket: str = ""
    argos_sites_r2_presigned_expire_seconds: int = 300

    app_name: str = "Hardt Systems API"
    app_version: str = "1.0.0"
    debug: bool = True

    database_url: str

    secret_key: str
    license_encryption_key: str
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 30

    @field_validator("cors_allowed_origins")
    @classmethod
    def validate_cors_origins(cls, origins: list[str]) -> list[str]:
        for origin in origins:
            parts = urlsplit(origin)
            valid_scheme = parts.scheme == "https" or (
                parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}
            )
            if (not valid_scheme or not parts.hostname or parts.path or parts.query or parts.fragment
                    or parts.username is not None or "*" in origin):
                raise ValueError("CORS origins must be exact HTTPS origins or local HTTP origins.")
        return origins

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()

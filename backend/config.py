from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from urllib.parse import urlsplit


_LOCAL_ENVIRONMENTS = {"local", "development", "dev", "test"}
_VALID_FISCAL_ENVIRONMENTS = {"beta", "production"}
_DEFAULT_LOCAL_CORS_ORIGINS = [
    "http://localhost:5173",
    "http://localhost:5174",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:5174",
]
_DEFAULT_REMOTE_CORS_ORIGINS = [
    "https://inkora-pse.vercel.app",
]


class Settings(BaseSettings):
    ENVIRONMENT: str = Field(
        default="development",
        validation_alias=AliasChoices("ENVIRONMENT", "APP_ENV"),
    )

    # Base de datos
    DATABASE_URL: str = ""
    DB_POOL_SIZE: int = 3
    DB_MAX_OVERFLOW: int = 2
    DB_POOL_TIMEOUT_SECONDS: int = 30
    DB_POOL_RECYCLE_SECONDS: int = 1800
    DB_POOL_PING: bool = True

    # Seguridad
    SECRET_KEY: str = ""
    FIELD_ENCRYPTION_KEY: str = ""
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 720  # 12 horas
    LOG_LEVEL: str = "INFO"
    INTERNAL_REGISTRATION_TOKEN: str = ""
    INTERNAL_PROVISIONING_TOKEN: str = ""
    INIT_DB_ON_STARTUP: bool = False

    # Facturación y APIs externas
    API_URL: str = "https://facturacion.apisperu.com/api/v1"
    API_TOKEN: str = ""
    SMARTPSE_BASE_URL: str = "https://panel.smartpse.pe"
    SMARTPSE_API_TOKEN: str = ""
    SMARTPSE_TIMEOUT_SECONDS: int = 30
    SMARTPSE_SERIES_FLOORS: str = ""
    SMARTPSE_PANEL_RECOVERY_TENANT_IDS: str = ""
    SMARTPSE_PANEL_RETRY_TENANT_IDS: str = ""
    SMARTPSE_PANEL_EMAIL: SecretStr = SecretStr("")
    SMARTPSE_PANEL_PASSWORD: SecretStr = SecretStr("")
    SMARTPSE_PANEL_TIMEOUT_SECONDS: int = Field(default=25, ge=1, le=60)
    SMARTPSE_PANEL_RECOVERY_BUDGET_SECONDS: int = Field(default=60, ge=10, le=120)
    SMARTPSE_PANEL_SESSION_TTL_SECONDS: int = Field(default=900, ge=60, le=3600)
    SMARTPSE_PANEL_AUTH_COOLDOWN_SECONDS: int = Field(default=300, ge=60, le=3600)
    DNIRUC_API_URL: str = "https://dniruc.apisperu.com/api/v1"
    DNIRUC_TOKEN: str = ""
    FACTILIZA_API_URL: str = "https://api.factiliza.com/v1"
    FACTILIZA_API_TOKEN: str = ""
    FACTILIZA_TIMEOUT_SECONDS: int = 10
    GEMINI_API_KEY: str = ""
    EMISSION_MODE_DEFAULT: str = "async"
    EMISSION_WORKER_POLL_SECONDS: int = 3
    EMISSION_STALE_RECOVERY_INTERVAL_SECONDS: int = 60
    EMISSION_MAX_ATTEMPTS: int = 5
    EMISSION_RETRY_BASE_SECONDS: int = 15
    # Internal tenant rollout; automatic once enabled, no operator outage toggle.
    FISCAL_CONTINGENCY_TENANT_IDS: str = ""
    FISCAL_RECOVERY_FIRST_SECONDS: int = Field(default=900, ge=60)
    FISCAL_RECOVERY_MAX_SECONDS: int = Field(default=1800, ge=60)
    EMISSION_PROCESSING_TIMEOUT_SECONDS: int = 300
    EMISSION_WORKER_CONCURRENCY: int = 1
    EMISSION_WORKER_WAKE_MODE: str = "poll"
    EMISSION_LISTEN_DATABASE_URL: str = ""
    EMISSION_EVENT_TENANT_IDS: str = ""
    EMISSION_WORKER_FALLBACK_SECONDS: int = Field(default=60, ge=1)
    EMISSION_GLOBAL_CONCURRENCY: int = Field(default=1, ge=1)
    EMISSION_TENANT_CONCURRENCY: int = Field(default=1, ge=1)
    EMISSION_LEASE_SECONDS: int = Field(default=300, ge=60)
    EMISSION_HEARTBEAT_SECONDS: int = Field(default=30, ge=1)
    FISCAL_ENV: str = Field(
        default="",
        validation_alias=AliasChoices("FISCAL_ENV", "FISCAL_ENVIRONMENT"),
    )

    # Storage / assets
    STORAGE_PROVIDER: str = "supabase"
    R2_ACCOUNT_ID: str = ""
    R2_ACCESS_KEY_ID: str = ""
    R2_SECRET_ACCESS_KEY: str = ""
    R2_DOCUMENTS_BUCKET: str = "inkora-documents"
    R2_ASSETS_BUCKET: str = "inkora-assets"
    PUBLIC_ASSETS_BASE_URL: str = ""
    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = ""
    SUPABASE_SERVICE_ROLE_KEY: str = ""
    SUPABASE_STORAGE_BUCKET: str = "printflow-archivos"
    SUPABASE_PUBLIC_ASSETS_BUCKET: str = "inkora-public-assets"
    # Bucket público ya separado de los comprobantes y documentos privados.
    CATALOG_PUBLIC_STORAGE_BUCKET: str = "inkora-public-assets"
    MAX_CATALOG_UPLOAD_BYTES: int = 5 * 1024 * 1024

    # App / runtime
    BACKEND_URL: str = "http://localhost:8000"
    CORS_ALLOW_ORIGINS_RAW: str = Field(
        default="",
        validation_alias=AliasChoices("CORS_ALLOW_ORIGINS", "CORS_ALLOW_ORIGINS_RAW"),
    )
    MAX_LOGO_UPLOAD_BYTES: int = 25 * 1024 * 1024
    MAX_AI_UPLOAD_BYTES: int = 10 * 1024 * 1024

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    @field_validator("ENVIRONMENT")
    @classmethod
    def normalize_environment(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("STORAGE_PROVIDER")
    @classmethod
    def normalize_storage_provider(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"supabase", "r2"}:
            raise ValueError("STORAGE_PROVIDER debe ser 'supabase' o 'r2'.")
        return normalized

    @field_validator("PUBLIC_ASSETS_BASE_URL")
    @classmethod
    def validate_public_assets_base_url(cls, value: str) -> str:
        normalized = value.strip().rstrip("/")
        if normalized:
            parsed = urlsplit(normalized)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.query or parsed.fragment:
                raise ValueError("PUBLIC_ASSETS_BASE_URL debe ser una URL HTTP(S) sin query ni fragmento.")
        return normalized

    @field_validator("LOG_LEVEL")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("EMISSION_MODE_DEFAULT")
    @classmethod
    def normalize_emission_mode(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"sync", "async"}:
            raise ValueError("EMISSION_MODE_DEFAULT debe ser 'sync' o 'async'.")
        return normalized

    @field_validator("FISCAL_ENV")
    @classmethod
    def normalize_fiscal_env(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not normalized:
            return ""
        if normalized not in _VALID_FISCAL_ENVIRONMENTS:
            raise ValueError("FISCAL_ENV debe ser 'beta' o 'production'.")
        return normalized

    @field_validator("EMISSION_WORKER_WAKE_MODE")
    @classmethod
    def validate_worker_wake_mode(cls, value: str) -> str:
        if value not in {"poll", "notify"}:
            raise ValueError("EMISSION_WORKER_WAKE_MODE debe ser poll o notify")
        return value

    @field_validator("EMISSION_EVENT_TENANT_IDS")
    @classmethod
    def validate_event_tenants(cls, value: str) -> str:
        value = value.strip()
        if value and value != "*":
            if any(not part.strip().isdigit() or int(part) < 1 for part in value.split(",")):
                raise ValueError("EMISSION_EVENT_TENANT_IDS requiere IDs positivos separados por coma o *")
        return value

    def model_post_init(self, __context) -> None:
        if self.EMISSION_HEARTBEAT_SECONDS * 3 >= self.EMISSION_LEASE_SECONDS:
            raise ValueError("El lease debe superar tres intervalos de heartbeat")
        if not self.DATABASE_URL.strip():
            raise ValueError("DATABASE_URL es obligatoria.")

        if not self.SECRET_KEY.strip():
            raise ValueError("SECRET_KEY es obligatoria.")

        if not self.INTERNAL_PROVISIONING_TOKEN and self.INTERNAL_REGISTRATION_TOKEN:
            object.__setattr__(
                self,
                "INTERNAL_PROVISIONING_TOKEN",
                self.INTERNAL_REGISTRATION_TOKEN,
            )

        if not self.FISCAL_ENV:
            object.__setattr__(
                self,
                "FISCAL_ENV",
                "production" if self.is_production else "beta",
            )

        if self.is_production and self.INIT_DB_ON_STARTUP:
            raise ValueError("INIT_DB_ON_STARTUP no está permitido en producción.")

        if self.is_production and self.FISCAL_ENV != "production":
            raise ValueError(
                "FISCAL_ENV debe ser 'production' cuando ENVIRONMENT es production."
            )

        if not self.is_production and self.FISCAL_ENV == "production":
            raise ValueError(
                "FISCAL_ENV='production' solo está permitido cuando ENVIRONMENT es production."
            )

        if self.is_non_local and self.BACKEND_URL.startswith(
            ("http://localhost", "http://127.0.0.1")
        ):
            raise ValueError(
                "BACKEND_URL debe apuntar a una URL real en staging/producción."
            )

        if self.is_non_local and self.STORAGE_PROVIDER == "r2" and not self.has_r2_storage:
            raise ValueError(
                "R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_DOCUMENTS_BUCKET, "
                "R2_ASSETS_BUCKET y PUBLIC_ASSETS_BASE_URL son obligatorias en staging/produccion con R2."
            )

        if self.STORAGE_PROVIDER == "r2" and self.R2_DOCUMENTS_BUCKET.strip() == self.R2_ASSETS_BUCKET.strip():
            raise ValueError("R2_DOCUMENTS_BUCKET y R2_ASSETS_BUCKET deben ser buckets distintos.")

        if self.is_non_local and self.STORAGE_PROVIDER == "supabase" and not self.has_supabase_storage:
            raise ValueError(
                "SUPABASE_URL y SUPABASE_SERVICE_ROLE_KEY son obligatorias en staging/produccion."
            )

    @property
    def APP_ENV(self) -> str:
        return self.ENVIRONMENT

    @property
    def is_local(self) -> bool:
        return self.ENVIRONMENT in _LOCAL_ENVIRONMENTS

    @property
    def is_staging(self) -> bool:
        return self.ENVIRONMENT == "staging"

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT in {"production", "prod"}

    @property
    def is_non_local(self) -> bool:
        return self.is_staging or self.is_production

    @property
    def has_supabase_storage(self) -> bool:
        if not self.SUPABASE_URL.strip():
            return False
        if self.is_non_local:
            return bool(self.SUPABASE_SERVICE_ROLE_KEY.strip())
        return bool(self.SUPABASE_SERVICE_ROLE_KEY.strip() or self.SUPABASE_KEY.strip())

    @property
    def has_r2_storage(self) -> bool:
        return all(value.strip() for value in (
            self.R2_ACCOUNT_ID, self.R2_ACCESS_KEY_ID, self.R2_SECRET_ACCESS_KEY,
            self.R2_DOCUMENTS_BUCKET, self.R2_ASSETS_BUCKET, self.PUBLIC_ASSETS_BASE_URL,
        ))

    @property
    def has_storage(self) -> bool:
        return self.has_r2_storage if self.STORAGE_PROVIDER == "r2" else self.has_supabase_storage

    @property
    def is_fiscal_beta(self) -> bool:
        return self.FISCAL_ENV == "beta"

    @property
    def is_fiscal_production(self) -> bool:
        return self.FISCAL_ENV == "production"

    @property
    def cors_allow_origins(self) -> list[str]:
        if self.CORS_ALLOW_ORIGINS_RAW.strip():
            return [
                origin.strip()
                for origin in self.CORS_ALLOW_ORIGINS_RAW.split(",")
                if origin.strip()
            ]

        if self.is_non_local:
            return list(_DEFAULT_REMOTE_CORS_ORIGINS)

        return list(_DEFAULT_LOCAL_CORS_ORIGINS)


settings = Settings()


"""Application Configuration and Environment Settings."""

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL

BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent
DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)


class Settings(BaseSettings):
    """System settings loaded from environment or .env file."""

    # MySQL Database Settings
    MYSQL_HOST: str = Field(default="127.0.0.1", description="MySQL Host")
    MYSQL_PORT: int = Field(default=3306, description="MySQL Port")
    MYSQL_USER: str = Field(default="root", description="MySQL Username")
    MYSQL_PASSWORD: str = Field(default="", description="MySQL Password")
    MYSQL_DATABASE: str = Field(default="xm_trading_v2", description="MySQL Database")

    # Security
    MASTER_ENCRYPTION_KEY: str = Field(
        default="", description="Fernet 32-byte urlsafe base64 key"
    )
    API_AUTH_TOKEN: str = Field(
        default="", description="Required Bearer token for /api/* and /ws/live authentication"
    )
    CORS_ORIGINS: str = Field(
        default="http://localhost:3000,http://127.0.0.1:3000,http://localhost:3033,http://127.0.0.1:3033",
        description="Comma-separated list of allowed CORS origins (never wildcard with credentials)",
    )

    @property
    def cors_origins_list(self) -> list[str]:
        origins = [o.strip() for o in (self.CORS_ORIGINS or "").split(",") if o.strip() and o.strip() != "*"]
        return origins or ["http://localhost:3000", "http://127.0.0.1:3000", "http://localhost:3033", "http://127.0.0.1:3033"]

    # Server Settings
    APP_HOST: str = Field(default="127.0.0.1", description="FastAPI Host")
    APP_PORT: int = Field(default=8000, description="FastAPI Port")
    DEBUG: bool = Field(default=False, description="Debug mode")

    # Timezones & Broker Clock Sync
    DISPLAY_TIMEZONE: str = Field(
        default="Asia/Kolkata", description="UI display timezone"
    )
    BROKER_TZ_OFFSET_SEC: int = Field(
        default=7200,
        description="Broker server offset vs UTC (e.g., 7200 for GMT+2, 10800 for GMT+3)",
    )

    # MT5 Terminal
    XM_MT5_TERMINAL_PATH: str = Field(
        default=r"C:\Program Files\XM Global MT5\terminal64.exe",
        description="Default MT5 executable path",
    )
    MT5_FILES_DIR: str = Field(
        default="",
        description="Shared MQL5/Files directory for Python<->EA heartbeat files (defaults to backend/app/data/mt5_files)",
    )

    @property
    def mt5_files_path(self) -> Path:
        p = Path(self.MT5_FILES_DIR) if (self.MT5_FILES_DIR or "").strip() else (DATA_DIR / "mt5_files")
        p.mkdir(parents=True, exist_ok=True)
        return p

    # Telegram Alerting Fallbacks
    TELEGRAM_BOT_TOKEN: str = Field(
        default="", description="Optional Telegram bot token fallback"
    )
    TELEGRAM_CHAT_ID: str = Field(
        default="", description="Optional Telegram chat ID fallback"
    )
    TELEGRAM_API_BASE_URL: str = Field(
        default="https://api.telegram.org",
        description="Telegram Bot API base URL (override for self-hosted Bot API server)",
    )
    TELEGRAM_PROXY_URL: str = Field(
        default="",
        description="Optional HTTP/HTTPS proxy URL for Telegram Bot API requests",
    )

    # LLM Model Routing & Robustness
    LLM_FAST_MODEL: str = Field(
        default="gemini-3.5-flash-lite",
        description="Fast low-latency model for trade autopsies, summaries, and lightweight reviews",
    )
    LLM_REASONING_MODEL: str = Field(
        default="gemini-3.6-flash",
        description="Reasoning model for AI Strategy Lab strategy generation and next-test selection",
    )
    LLM_REQUEST_TIMEOUT_SEC: float = Field(
        default=60.0,
        description="Hard timeout in seconds per LLM API call before backing off",
    )

    # Recovery Spool & Off-VPS Backup Replication
    MYSQL_SPOOL_PATH: Path = Field(
        default_factory=lambda: DATA_DIR / "mysql_recovery_spool.jsonl"
    )
    BACKUP_OFFSITE_TARGET: str = Field(
        default="",
        description=(
            "Off-VPS backup replication target: 'rclone:<remote>:<bucket/path>' (Backblaze B2 / R2 / S3 / GDrive), "
            "'s3://<bucket>/<prefix>', or UNC/external synced directory path (e.g. \\\\NAS\\AIBrainBackups)."
        ),
    )

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def mysql_base_uri(self) -> str:
        """Database server URI without specific database name."""
        return URL.create(
            drivername="mysql+pymysql",
            username=self.MYSQL_USER,
            password=self.MYSQL_PASSWORD or None,
            host=self.MYSQL_HOST,
            port=self.MYSQL_PORT,
        ).render_as_string(hide_password=False)

    @property
    def mysql_database_uri(self) -> str:
        """Full database connection URI."""
        return URL.create(
            drivername="mysql+pymysql",
            username=self.MYSQL_USER,
            password=self.MYSQL_PASSWORD or None,
            host=self.MYSQL_HOST,
            port=self.MYSQL_PORT,
            database=self.MYSQL_DATABASE,
            query={"charset": "utf8mb4"},
        ).render_as_string(hide_password=False)


settings = Settings()

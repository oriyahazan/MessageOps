from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    postgres_db: str = "messageops"
    postgres_user: str = "messageops"
    postgres_password: SecretStr = Field(min_length=1)
    postgres_host: str = "127.0.0.1"
    postgres_port: int = Field(default=5432, ge=1, le=65535)

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
            query={"connect_timeout": "3"},
        )


class AuthSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    jwt_secret_key: SecretStr = Field(min_length=32)
    jwt_access_token_expire_minutes: int = Field(default=30, ge=1, le=1440)


class WebSocketSettings(BaseSettings):
    model_config = AuthSettings.model_config

    ws_allowed_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:8000", "http://127.0.0.1:8000"]
    )
    ws_auth_timeout_seconds: float = Field(default=5, gt=0, le=60)
    ws_max_frame_bytes: int = Field(default=4096, ge=512, le=65536)
    ws_outbound_queue_size: int = Field(default=16, ge=1, le=256)
    ws_send_timeout_seconds: float = Field(default=2, gt=0, le=30)
    ws_max_connections: int = Field(default=256, ge=1, le=10000)
    ws_poll_interval_seconds: float = Field(default=2, gt=0, le=60)
    ws_replay_batch_size: int = Field(default=32, ge=1, le=256)
    ws_max_subscriptions: int = Field(default=16, ge=1, le=256)


class RedisSettings(BaseSettings):
    model_config = AuthSettings.model_config

    redis_enabled: bool = False
    redis_url: SecretStr = SecretStr("redis://redis:6379/0")

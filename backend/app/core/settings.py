"""Application settings.

Sources, in precedence order (highest last):
1. Defaults defined on :class:`Settings`
2. An HA add-on-style ``options.json`` file (``FF_OPTIONS_FILE`` or
   ``<data_dir>/options.json``)
3. Environment variables prefixed ``FF_``

Environment separation is via ``env`` ∈ {dev, ci, prod}; nothing reads
real financial data in non-prod environments.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url

Environment = Literal["dev", "ci", "prod"]
UPLOAD_FORM_OVERHEAD_BYTES = 64 * 1024


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FF_", extra="ignore")

    _isolated: ClassVar[bool] = False  # tests only: ignore real env sources

    env: Environment = "prod"
    data_dir: Path = Path("/data")
    database_url: str | None = None  # default derived from data_dir below
    log_level: str = "INFO"
    local_category_suggestions: bool = False
    local_category_auto_apply_accounts: str = ""
    ha_url: str = "http://supervisor/core"
    supervisor_token: SecretStr | None = None
    options_file: Path | None = None
    backup_dir: Path | None = None
    backup_keep: int = 7
    restore_upload_max_bytes: int = Field(default=512 * 1024 * 1024, gt=0)
    backup_interval_hours: float = 24.0  # 0 disables the scheduler
    # issue #70 job runner — scheduled feed sync cadence (Starling
    # allows ~1000 req/day; 4h is comfortably inside) and the tick
    # period the runner wakes on. 0 disables each.
    sync_interval_minutes: float = 240.0
    scheduler_tick_seconds: float = 60.0
    # issue #422: opt-in Starling V2 webhook receiver. Setting the
    # webhook's public key registers POST
    # /api/v1/integrations/starling/webhook; unset = no route.
    starling_webhook_public_key: str | None = None
    # issue #23: SPA root. FF_WEB_DIR overrides; container ships the
    # bundle at /app/web; dev falls back to repo frontend/dist.
    web_dir: Path | None = None
    admin_token: SecretStr | None = None
    vault_key: SecretStr | None = None  # FF_VAULT_KEY; file fallback
    ingress: bool = False               # FF_INGRESS: addon mode

    @property
    def auto_apply_account_ids(self) -> frozenset[int]:
        values = [v.strip() for v in self.local_category_auto_apply_accounts.split(",")]
        if not all(v.isascii() and v.isdecimal() and 0 < len(v) <= 18 for v in values):
            return frozenset()
        return frozenset(map(int, values))

    @property
    def resolved_web_dir(self) -> Path | None:
        if self.web_dir is not None:
            return self.web_dir if self.web_dir.is_dir() else None
        for cand in (Path("/app/web"),
                     Path(__file__).resolve().parents[3]
                     / "frontend" / "dist"):
            if cand.is_dir():
                return cand
        return None

    @property
    def resolved_backup_dir(self) -> Path:
        if self.backup_dir is not None and str(self.backup_dir).strip():
            return self.backup_dir
        return self.data_dir / "backups"

    @property
    def restore_marker(self) -> Path:
        return self.data_dir / "restore.pending"

    @property
    def database_path(self) -> Path | None:
        """SQLite file behind ``resolved_database_url``, if file-based."""
        url = self.resolved_database_url
        if not url.startswith("sqlite:///"):
            return None
        database = make_url(url).database
        return Path(database) if database and database != ":memory:" else None

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        db = self.data_dir / "family_finance.db"
        return URL.create("sqlite", database=db.as_posix()).render_as_string()

    @classmethod
    def load(cls, environ: dict[str, str] | None = None) -> Settings:
        """Build settings, folding in options.json when present.

        ``environ`` overrides the real environment (tests); when given,
        real env vars are NOT consulted — the dict is the whole world.
        """
        raw = dict(os.environ) if environ is None else dict(environ)
        env_kwargs = {
            f: raw[f"FF_{f.upper()}"]
            for f in cls.model_fields
            if f"FF_{f.upper()}" in raw
        }
        opts_path = Path(
            env_kwargs.get("options_file")
            or Path(str(env_kwargs.get("data_dir", "/data"))) / "options.json"
        )
        # The Supervisor serialises unset options as "" — normalise
        # those to absent so "" never reaches fields where it would
        # parse as Path("") (truthy!) or SecretStr("").
        options: dict[str, Any] = (
            {k: v for k, v in json.loads(opts_path.read_text()).items()
             if v != ""}
            if opts_path.is_file() else {}
        )
        merged = {**options, **env_kwargs}
        if environ is None:
            return cls(**merged)
        # Dict-mode is the test path — the job runner must never tick
        # inside a test (it would race assertions and hit the real
        # notifier). Tests opt back in with FF_SCHEDULER_TICK_SECONDS.
        merged.setdefault("scheduler_tick_seconds", "0")
        prev = cls._isolated
        cls._isolated = True
        try:
            return cls(**merged)
        finally:
            cls._isolated = prev

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> tuple[Any, ...]:
        if cls._isolated:
            return (init_settings,)
        return (init_settings, env_settings, dotenv_settings,
                file_secret_settings)


@lru_cache
def get_settings() -> Settings:
    return Settings.load()

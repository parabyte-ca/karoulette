"""Runtime configuration, read from environment variables."""
from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path


def _read_version() -> str:
    for candidate in (Path(__file__).resolve().parents[2] / "VERSION", Path("/app/VERSION")):
        if candidate.exists():
            return candidate.read_text().strip()
    return "0.0.0"


def normalise_base_url(value: str) -> str:
    """Keep only the site root: people often paste the join or host page URL here."""
    value = (value or "").strip().rstrip("/")
    while True:
        trimmed = re.sub(r"/(join|host)(/[A-Za-z0-9]*)?$", "", value, flags=re.IGNORECASE).rstrip("/")
        if trimmed == value:
            return value
        value = trimmed


LEGACY_DB_NAME = "karaokequeue.db"  # before the rename to Karoulette (v0.5.0)


def migrate_legacy_db(data_path: Path) -> bool:
    """Rename the pre-0.5.0 database (and its WAL files) to the new name, once."""
    old, new = data_path / LEGACY_DB_NAME, data_path / "karoulette.db"
    if not old.exists() or new.exists():
        return False
    for suffix in ("-wal", "-shm", ""):  # main file last, so a crash part-way is retried next start
        src = old.with_name(old.name + suffix)
        if src.exists():
            src.rename(new.with_name(new.name + suffix))
    return True


@dataclass
class Settings:
    data_path: Path = field(default_factory=lambda: Path(os.getenv("DATA_PATH", "/data")))
    youtube_api_key: str = field(default_factory=lambda: os.getenv("YOUTUBE_API_KEY", "").strip())
    youtube_daily_quota: int = field(default_factory=lambda: int(os.getenv("YOUTUBE_DAILY_QUOTA", "10000")))
    host_pin: str = field(default_factory=lambda: os.getenv("HOST_PIN", "").strip())
    public_base_url: str = field(default_factory=lambda: normalise_base_url(os.getenv("PUBLIC_BASE_URL", "")))
    secret_key: str = field(default_factory=lambda: os.getenv("SECRET_KEY", "").strip())
    static_dir: Path = field(default_factory=lambda: Path(os.getenv("STATIC_DIR", "/app/static")))
    source_repo: str = field(default_factory=lambda: os.getenv("SOURCE_REPO", "parabyte-ca/karoulette").strip())
    update_check: bool = field(default_factory=lambda: os.getenv("UPDATE_CHECK", "true").lower() != "false")
    upgrade_dir: str = field(default_factory=lambda: os.getenv("UPGRADE_DIR", "").strip())
    enable_ytdlp: bool = field(default_factory=lambda: os.getenv("ENABLE_YTDLP", "true").lower() != "false")
    vapid_subject: str = field(default_factory=lambda: os.getenv("VAPID_SUBJECT", "").strip())
    spotify_client_id: str = field(default_factory=lambda: os.getenv("SPOTIFY_CLIENT_ID", "").strip())
    state_coalesce_s: float = field(default_factory=lambda: float(os.getenv("STATE_COALESCE_MS", "60")) / 1000)
    version: str = field(default_factory=_read_version)

    # Backup server (see README "Backup server"): two copies of Karoulette, one serving and one standing by.
    ha_node: str = field(default_factory=lambda: os.getenv("HA_NODE_NAME", "").strip())
    ha_priority: int = field(default_factory=lambda: int(os.getenv("HA_PRIORITY", "1") or 1))
    ha_initial_role: str = field(default_factory=lambda: os.getenv("HA_INITIAL_ROLE", "primary").strip().lower())
    ha_peer_url: str = field(default_factory=lambda: os.getenv("HA_PEER_URL", "").strip().rstrip("/"))
    ha_secret: str = field(default_factory=lambda: os.getenv("HA_SECRET", "").strip())
    ha_replica_url: str = field(default_factory=lambda: os.getenv("HA_REPLICA_URL", "").strip())
    ha_auto_failover_s: int = field(default_factory=lambda: int(os.getenv("HA_AUTO_FAILOVER_SECONDS", "60") or 0))
    ha_check_s: float = field(default_factory=lambda: float(os.getenv("HA_CHECK_SECONDS", "10") or 10))
    litestream_bin: str = field(default_factory=lambda: os.getenv("LITESTREAM_BIN", "/usr/local/bin/litestream"))
    cf_api_token: str = field(default_factory=lambda: os.getenv("CF_API_TOKEN", "").strip())
    cf_account_id: str = field(default_factory=lambda: os.getenv("CF_ACCOUNT_ID", "").strip())
    cf_api_base: str = field(default_factory=lambda: os.getenv("CF_API_BASE", "https://api.cloudflare.com/client/v4"))
    ha_pool_id: str = field(default_factory=lambda: os.getenv("HA_POOL_ID", "").strip())
    ha_peer_pool_id: str = field(default_factory=lambda: os.getenv("HA_PEER_POOL_ID", "").strip())

    @property
    def ha_enabled(self) -> bool:
        return bool(self.ha_peer_url and self.ha_secret and self.ha_replica_url)

    @property
    def db_path(self) -> Path:
        return self.data_path / "karoulette.db"

    def ensure(self) -> None:
        self.data_path.mkdir(parents=True, exist_ok=True)
        migrate_legacy_db(self.data_path)
        if not self.secret_key:
            key_file = self.data_path / "secret.key"
            if not key_file.exists():
                key_file.write_text(secrets.token_urlsafe(48))
                key_file.chmod(0o600)
            self.secret_key = key_file.read_text().strip()

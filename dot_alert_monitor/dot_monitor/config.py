"""Configuration loader combining config.yaml and .env."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

try:
    from dotenv import load_dotenv as _py_load_dotenv
except ImportError:
    _py_load_dotenv = None

ROOT_DIR = Path(__file__).resolve().parent.parent


def load_dotenv(env_path: Path | None = None) -> None:
    """Load environment variables from .env via python-dotenv (with stdlib fallback)."""
    path = env_path or (ROOT_DIR / ".env")
    if not path.is_file():
        return
    if _py_load_dotenv is not None:
        _py_load_dotenv(dotenv_path=path, override=False)
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass
class InstrumentConfig:
    key: str
    name: str
    fov_arcmin: float
    kind: str


@dataclass
class TelescopeConfig:
    key: str
    display_name: str
    min_alt_deg: float
    marginal_alt_deg: float
    max_alt_deg: float | None = None
    max_dec_deg: float | None = None
    max_ha_hours: float | None = None
    instruments: list[InstrumentConfig] = field(default_factory=list)


@dataclass
class AppConfig:
    base_dir: Path
    observatory: dict[str, Any]
    observability_defaults: dict[str, Any]
    telescopes: dict[str, TelescopeConfig]
    gcn: dict[str, Any]
    filters: dict[str, Any]
    alerts: dict[str, Any]
    web: dict[str, Any]
    storage: dict[str, Any]
    telegram: dict[str, Any] = field(default_factory=dict)

    @property
    def enabled_categories(self) -> set[str]:
        raw = self.filters.get("enabled_categories")
        if isinstance(raw, dict):
            return {k for k, v in raw.items() if v}
        return set(self.filter_patterns.keys())

    @property
    def filter_patterns(self) -> dict[str, list[str]]:
        if "patterns" in self.filters and isinstance(self.filters["patterns"], dict):
            return self.filters["patterns"]
        return {k: v for k, v in self.filters.items() if isinstance(v, list)}

    @property
    def max_error_arcmin(self) -> float | None:
        val = self.filters.get("max_error_arcmin")
        return float(val) if val is not None else None

    @property
    def max_alert_age_hours(self) -> float | None:
        val = self.filters.get("max_alert_age_hours")
        return float(val) if val is not None else None

    @property
    def gcn_group_id(self) -> str:
        return (
            os.environ.get("GCN_GROUP_ID")
            or str(self.gcn.get("consumer_group") or "dot-transient-monitor-prod")
        ).strip()

    @property
    def startup_catchup_hours(self) -> float:
        return float(self.gcn.get("startup_catchup_hours", 24.0))

    @property
    def heartbeat_timeout_sec(self) -> float:
        return float(self.gcn.get("heartbeat_timeout_sec", 300.0))

    @property
    def telegram_max_alert_age_hours(self) -> float | None:
        if "max_alert_age_hours" in self.telegram:
            val = self.telegram.get("max_alert_age_hours")
            return float(val) if val is not None else None
        return 6.0

    @property
    def reports_dir(self) -> Path:
        p = Path(self.web.get("reports_dir", "reports"))
        return p if p.is_absolute() else self.base_dir / p

    @property
    def db_path(self) -> Path:
        p = Path(self.storage.get("db_path", "state.db"))
        return p if p.is_absolute() else self.base_dir / p

    @property
    def public_base_url(self) -> str:
        url = (
            os.environ.get("PUBLIC_BASE_URL")
            or os.environ.get("DOT_PUBLIC_BASE_URL")
            or self.web.get("public_base_url")
            or ""
        )
        return url.strip().rstrip("/")

    @property
    def gcn_client_id(self) -> str:
        return os.environ.get("GCN_CLIENT_ID", "").strip()

    @property
    def gcn_client_secret(self) -> str:
        return os.environ.get("GCN_CLIENT_SECRET", "").strip()

    @property
    def telegram_bot_token(self) -> str:
        return os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()

    @property
    def telegram_chat_id(self) -> str:
        return os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    @property
    def telegram_chat_ids(self) -> list[str]:
        """Parse comma-separated Telegram targets (numeric IDs or @channel handles)."""
        raw = self.telegram_chat_id
        return [c.strip() for c in raw.split(",") if c.strip()]

    @property
    def admin_chat_ids(self) -> list[str]:
        """Personal/admin Telegram chat IDs only (excludes public @channel handles)."""
        return [c for c in self.telegram_chat_ids if not c.startswith("@")]


def load_config(config_path: str | Path | None = None) -> AppConfig:
    load_dotenv()
    cfg_path = Path(config_path) if config_path else (ROOT_DIR / "config.yaml")
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    base_dir = cfg_path.resolve().parent

    defaults = raw.get("observability_defaults", {})
    telescopes: dict[str, TelescopeConfig] = {}
    for t_key, t_raw in raw.get("telescopes", {}).items():
        instruments = [
            InstrumentConfig(
                key=i_key,
                name=i_raw["name"],
                fov_arcmin=float(i_raw["fov_arcmin"]),
                kind=i_raw.get("kind", "optical_imaging"),
            )
            for i_key, i_raw in t_raw.get("instruments", {}).items()
        ]
        telescopes[t_key] = TelescopeConfig(
            key=t_key,
            display_name=t_raw.get("display_name", t_key),
            min_alt_deg=float(t_raw.get("min_alt_deg", defaults.get("min_alt_deg", 30.0))),
            marginal_alt_deg=float(
                t_raw.get("marginal_alt_deg", defaults.get("marginal_alt_deg", 20.0))
            ),
            max_alt_deg=(
                float(t_raw["max_alt_deg"]) if t_raw.get("max_alt_deg") is not None else None
            ),
            max_dec_deg=(
                float(t_raw["max_dec_deg"]) if t_raw.get("max_dec_deg") is not None else None
            ),
            max_ha_hours=(
                float(t_raw["max_ha_hours"]) if t_raw.get("max_ha_hours") is not None else None
            ),
            instruments=instruments,
        )

    return AppConfig(
        base_dir=base_dir,
        observatory=raw["observatory"],
        observability_defaults=defaults,
        telescopes=telescopes,
        gcn=raw.get("gcn", {}),
        filters=raw.get("filters", {}),
        alerts=raw.get("alerts", {}),
        web=raw.get("web", {}),
        storage=raw.get("storage", {}),
        telegram=raw.get("telegram", {}),
    )

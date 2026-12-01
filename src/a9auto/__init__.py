"""a9auto-open: Open-source Windows PC Asphalt 9 / ALU automation engine."""

from a9auto.config import AppConfig, load_config, migrate_legacy_toml, save_config

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "AppConfig",
    "load_config",
    "migrate_legacy_toml",
    "save_config",
]

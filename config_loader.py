"""
Config loader for CRM Log Exception Extractor.

Uses Python 3.11+ stdlib `tomllib` — zero external dependencies.
Requires config.toml to exist — no built-in defaults.
"""

import tomllib
from pathlib import Path
from typing import Any

# Default config file path (same directory as this script)
DEFAULT_CONFIG_PATH = Path(__file__).parent / "config.toml"


class ConfigError(Exception):
    """Raised when config.toml is missing or invalid."""
    pass


def load_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """
    Load configuration from a TOML file.

    - If config_path is None, uses config.toml in the script directory.
    - Raises ConfigError if file doesn't exist or is invalid.
    """
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH

    if not path.exists():
        raise ConfigError(
            f"Config file not found: {path}\n"
            f"The app requires config.toml to run. "
            f"Create it in: {DEFAULT_CONFIG_PATH}"
        )

    try:
        with open(path, "rb") as f:
            config = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"Error parsing config file: {e}")

    return config


# ─── Convenience accessors ────────────────────────────────────────────────────

def get_scoring(cfg: dict) -> dict:
    """Get the scoring sub-config."""
    return cfg["scoring"]


def get_weights(cfg: dict) -> dict:
    """Get the scoring.weights sub-config."""
    return cfg["scoring"]["weights"]


def get_level_scores(cfg: dict) -> dict:
    """Get the scoring.level_scores sub-config."""
    return cfg["scoring"]["level_scores"]


def get_frequency(cfg: dict) -> dict:
    """Get the frequency sub-config."""
    return cfg["frequency"]


def get_display(cfg: dict) -> dict:
    """Get the display sub-config."""
    return cfg["display"]


def get_cliq(cfg: dict) -> dict:
    """Get the cliq sub-config."""
    return cfg["cliq"]


def get_watcher(cfg: dict) -> dict:
    """Get the watcher sub-config."""
    return cfg["watcher"]


def get_ai(cfg: dict) -> dict:
    """Get the ai sub-config."""
    return cfg["ai"]


if __name__ == "__main__":
    import json
    cfg = load_config()
    print(json.dumps(cfg, indent=2, default=str))
